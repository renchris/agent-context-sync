"""Arm B (local / sync-client folder) and arm C (manual inbox): T3 metadata walk, zero file opens (owner:
local).

The walk is ``os.scandir`` + ``lstat`` + one ``getattrlist`` per file (GEN_COUNT and creation time): no file
is ever opened, so an online-only (dataless) File Provider placeholder is recorded, never downloaded.  A
directory that is itself dataless (its child list not yet fetched) is listed under THREAD-scope
materialisation ON, which fetches the listing (metadata) only.  Bytes are read solely by ``fetch`` through
``materialise.materialise``.
"""

from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import errno as errno_mod
import functools
import hashlib
import logging
import os
import plistlib
import pwd
import queue
import re
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import NamedTuple, Protocol, TypeVar, cast

from agentsync.config import SourceConfig, always_excluded, toml_string
from agentsync.errors import ConfigError, MaterialiseError
from agentsync.materialise import (
    file_provider_marker,
    is_dataless,
    materialise,
    materialize_allowed,
    sha256_file,
)
from agentsync.model import (
    PRESENT_STATES,
    SYNC_OUTPUT_END,
    ByteBudget,
    ExtraValue,
    FetchResult,
    PassKind,
    RemoteHashes,
    ScanResult,
    SourceItem,
    SourceKind,
)
from agentsync.ops import deadline
from agentsync.paths import _glob_regex, cloud_storage_roots, expand, glob_match, glob_strip, is_under
from agentsync.skill import AGENTSYNC_BIN
from agentsync.text import plural

log = logging.getLogger(__name__)

ECHOED_ALARM = "agentsync_echoed_alarm"
"""The ``extra`` key on the WARNING an incomplete walk logs with its alarm: the sync's own report prints that
alarm under its source, so a run that prints the report drops the record from its stderr, and the
LaunchAgent's job keeps it in its err.log, where the setup report's Recent errors reads it (B13 round 15 S2,
S13: an interactive sync printed it twice, the WARNING above the run line)."""

PROGRESS = "agentsync_progress"
"""The ``extra`` key on a WARNING that is a live progress notice (the inbox's settle wait): the CLI's stderr
handler prints it as a plain indented line, with no time, level or logger name, the moment it happens, never
held back to the report, which prints only after the cycle (B13 round 17 U18). Only an interactive run
settles its inbox, so the LaunchAgent's err.log never gets one."""

_T = TypeVar("_T")

# How long one directory listing may take before agentsync stops waiting for it. A listing that never returns
# is macOS holding the read until someone clicks Allow on a privacy (TCC) prompt (field report 2026-10-05).
# A slow but working OneDrive listing of a large online-only folder (its children fetched in pages) should
# stay far below two minutes, so expiry means an unanswered prompt or a stalled provider.
LISTING_TIMEOUT_S = 120.0

# The most one interactive sync waits for settling inbox files, summed over every inbox it lists (field N4).
# An agent runs `agentsync sync` at the start of a session, and its tools stop a command at about two minutes.
INBOX_SETTLE_MAX_S = 60.0

# sys/attr.h (macOS 15 SDK)
_ATTR_BIT_MAP_COUNT = 5
_ATTR_CMN_CRTIME = 0x00000200
_ATTR_CMN_GEN_COUNT = 0x00080000
_ATTR_CMN_RETURNED_ATTRS = 0x80000000
_ATTR_VOL_UUID = 0x00040000
_ATTR_VOL_INFO = 0x80000000
_FSOPT_NOFOLLOW = 0x00000001
_FSOPT_PACK_INVAL_ATTRS = 0x00000008
_FSOPT_ATTR_CMN_EXTENDED = 0x00000020  # required for ATTR_CMN_GEN_COUNT via getattrlist (else EINVAL)

# Buffer layouts (attributes packed in bit order, 4-byte aligned; FSOPT_PACK_INVAL_ATTRS keeps offsets fixed):
#   file: u32 length | attribute_set_t (5 x u32) | CRTIME struct timespec (2 x i64) | GEN_COUNT u32
#   vol:  u32 length | attribute_set_t (5 x u32) | VOL_UUID uuid_t (16 bytes)
_HDR = 4 + 4 * _ATTR_BIT_MAP_COUNT
_FILE_BUF = _HDR + 16 + 4
_VOL_BUF = _HDR + 16

_WINDOWS_DEFAULT_HOST_RE = re.compile(r"-(?:DESKTOP|LAPTOP)-[A-Z0-9]{7}$", re.IGNORECASE)
_COPY_SUFFIX_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r" \(\d+\)$"),  # "Report (1)"
    re.compile(r" - Copy(?: \(\d+\))?$", re.IGNORECASE),  # Windows "Report - Copy", "Report - Copy (2)"
    re.compile(r" copy(?: \d+)?$", re.IGNORECASE),  # Finder "Report copy", "Report copy 2"
)

_S_IFMT = stat.S_IFMT(0o177777)
_S_IFLNK = stat.S_IFLNK
_S_IFDIR = stat.S_IFDIR
_S_IFREG = stat.S_IFREG
_NO_HASHES = RemoteHashes()  # frozen: shared by every local item (a local file has no provider hash)
_NO_EXTRA: Mapping[str, ExtraValue] = MappingProxyType({})
# the row states of a file the mirror holds, as strings: an observation row may carry a str or a RowState
_PRESENT_STATES = frozenset(s.value for s in PRESENT_STATES)


class _KnownStat(Protocol):
    """The stored H0 of a file row (``Manifest.observation_index`` values; ``ItemRow`` fits too)."""

    @property
    def size(self) -> int | None: ...
    @property
    def mtime_ns(self) -> int | None: ...
    @property
    def ctime_ns(self) -> int | None: ...
    @property
    def ino(self) -> int | None: ...
    @property
    def mode(self) -> int | None: ...
    @property
    def gen_count(self) -> int | None: ...
    @property
    def created_ns(self) -> int | None: ...


ESCAPED_KEPT_MARK = "[name holds a hidden or control character]"
"""install.sh's ``$ESCAPED_KEPT_MARK``: step 1's mark for a kept row ([synced] or [inside a synced folder])
whose name it prints escaped (B13 round 37 ruling 121). Every folder a walk names lies inside a synced source,
so it is the mark that folder's row would carry (C1244). "hidden or control" since B13 round 38 C1447: the
escaped form also covers the line separators and, since 8528ea2a4, bidi and zero-width characters, none of
them a control character."""

_LIST_ESCAPES = {"\n": "\\n", "\x1e": "\\n", "\t": "\\t", "\r": "\\r"}
_LIST_ESCAPED_ANY = "[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060\u2066-\u2069\ufeff\u061c]"
_LIST_BLANK = "[ \xa0\u1680\u2000-\u200a\u202f\u205f\u3000]"
_LIST_ESCAPED_RE = re.compile(f"{_LIST_ESCAPED_ANY}|(?<![^/]){_LIST_BLANK}+|{_LIST_BLANK}+(?![^/])")
"""What install.sh's ``LIST_ESC_AWK`` escapes (its ``escd``): anywhere, a control character (``[[:cntrl:]]``
under LC_ALL=C), a C1 control, U+2028 and U+2029, and the bidi and zero-width ones U+200B-U+200F,
U+202A-U+202E, U+2060, U+2066-U+2069, U+FEFF and U+061C (U-B11); and a blank ``str.strip`` trims (U+0020,
U+00A0, U+1680, U+2000-U+200A, U+202F, U+205F and U+3000) only at a path part's start or end, next to ``/`` or
either end of the text, every blank of that run, so a folder ending in one never shows as the folder without
it (B13 round 47 C3333) and a blank inside a name shows plain (B13 round 48 ruling 220, C3419 and C3527: one
rule, the awk's twin). Match it over a whole name or path, never one character: :data:`LIST_ESCAPED_CHAR_RE`
is the per-character class. A change to that awk changes this with it:
``test_list_shown_name_spells_a_folder_as_install_shs_list_does_c1244`` and
``test_the_list_escapes_every_non_ascii_blank_as_its_python_twin_does_c3333`` run the awk too, so a
commit that changes one and not the other is red."""
LIST_ESCAPED_CHAR_RE = re.compile(
    "[\x00-\x1f\x7f-\xa0\u1680\u2000-\u200f\u2028-\u202f\u205f\u2060\u2066-\u2069\u3000\ufeff\u061c]"
)
"""One character a ``$'...'`` word writes in octal (doctor's ``ansi_c_word``, the setup report's ``%q``
bodies): every character :data:`_LIST_ESCAPED_RE` can escape but the ASCII space, wherever it stands, since a
word, unlike step 1's list, escapes by character (ruling 220 left these words as they were)."""


def list_escaped_char(m: re.Match[str]) -> str:
    """One character :data:`_LIST_ESCAPED_RE` matched, as step 1's list spells it (install.sh's
    ``LIST_ESC_AWK``): a newline or RS ``\\n``, a tab ``\\t``, a CR ``\\r``, and any other one a backslash and
    three octal digits per UTF-8 byte (DEL ``\\177``, U+200B ``\\342\\200\\213``), so two folders that differ
    by which hidden character they hold print as two rows, never as one ``?`` (B13 round 40 C1802)."""
    ch = m.group()
    return _LIST_ESCAPES.get(ch) or "".join(f"\\{b:03o}" for b in ch.encode("utf-8"))


def list_shown_name(name: str) -> str:
    """``name`` as step 1's list shows a kept folder's row (install.sh's ``LIST_ESC_AWK``, byte for byte): a
    newline, or the RS it travels as, becomes ``\\n``, a tab ``\\t``, a CR ``\\r``, and any other character
    :data:`_LIST_ESCAPED_RE` matches its octal bytes (:func:`list_escaped_char`), behind
    :data:`ESCAPED_KEPT_MARK` and a space; a backslash and a ``?`` stay as they are, and a name with none of
    them is unchanged. The alarm and ``sync -v`` spell a folder so, so its name matches its step 1 row, never
    a look-alike twin's (B13 round 37 C1244: they
    printed ``repr``, whose ``'Line one\\nNEXT'`` was the list's text of the other folder of a twin pair)."""
    if not _LIST_ESCAPED_RE.search(name):
        return name
    return f"{ESCAPED_KEPT_MARK} " + _LIST_ESCAPED_RE.sub(list_escaped_char, name)


def quoted_shown_name(name: str) -> str:
    """:func:`list_shown_name` between quotes, for a line that lists folders: ``'...'``, or ``"..."`` when it
    holds a ``'``, so ``, `` stays a boundary and the setup report's ``%r`` cut (``setup_report._QUOTED_RE``)
    still reads each as one quoted name and cuts it; ``repr(name)`` for the rare name that holds both quotes
    or ends in an odd run of backslashes, which would escape a closing quote there and leave the name in a
    report (C1244 review: a bare ``'...'`` leaked a name with an apostrophe)."""
    shown = list_shown_name(name)
    if (len(shown) - len(shown.rstrip("\\"))) % 2 == 0:
        for quote in ("'", '"'):
            if quote not in shown:
                return f"{quote}{shown}{quote}"
    return repr(name)


UNKNOWN_EMPTY = "empty"  # zero children in a cloud tree
UNKNOWN_PRIVACY = "privacy"  # EPERM: macOS privacy access (TCC) or the sandbox refused the listing
UNKNOWN_MODE = (
    "mode"  # EACCES: the folder's own owner, mode or ACL keep this account out; no grant overrides it
)
UNKNOWN_OTHER = "other"  # a provider error, a folder that vanished, anything else
# the root itself does not exist (ENOENT): renamed, moved or deleted, or its sync app or volume is not there;
# stored for "." only, so a wait names that cause, not access (B13 round 14 Q6, Q11, Q34)
UNKNOWN_MISSING = "missing"
# the root is there but is not a folder (a file, or a link the walk refuses): stored for "." only, so an
# inbox's note names that cause, which no later sync clears, never "a later sync lists" (B13 round 45 C2814)
UNKNOWN_NOTDIR = "not-a-folder"


def withheld_alarm(paths: Sequence[str], quiescence_s: int | float) -> str | None:
    """The alarm for inbox files a walk withheld as still settling (``ScanResult.withheld_paths``), the first
    five by name; None for none. Built by the cycle, which leaves out the paths a ``materialise PATH`` run
    names: it reads such a file, or says it is still being written (B13 round 45 C2813)."""
    if not paths:
        return None
    shown = ", ".join(repr(p) for p in paths[:5])
    more = f" (+{len(paths) - 5} more)" if len(paths) > 5 else ""
    return (
        f"{plural(len(paths), 'inbox item')} withheld: changed within the last {quiescence_s}s "
        f"(still being written?): {shown}{more}"
    )


def _unread_root_alarm(typed: str, strerror: str | None) -> str:
    """C3211's alarm: the kept inbox's own entry, named as typed, cannot be read (round 47 C3211; the walk's
    twin since round 49 C3692)."""
    return (
        f"source root is not read: {typed}: {strerror} (walk skipped; nothing is deleted; "
        f"`{AGENTSYNC_BIN} status` says what to do)"
    )


class UnknownDir(NamedTuple):
    """One folder a walk could not take as listed (``WalkStats.unknown_why``)."""

    name: str  # relative POSIX path, "." for the root
    kind: str  # UNKNOWN_EMPTY, UNKNOWN_PRIVACY, UNKNOWN_MODE or UNKNOWN_OTHER
    reason: str  # as the walk logged it, e.g. "EACCES: Permission denied"


def _errno_kind(code: int | None) -> str:
    """The kind of a failed listing or lstat by its errno: TCC refuses with EPERM, a folder's own permissions
    with EACCES (B13 round 11 M42)."""
    if code == errno_mod.EPERM:
        return UNKNOWN_PRIVACY
    return UNKNOWN_MODE if code == errno_mod.EACCES else UNKNOWN_OTHER


def _read_advice(counts: Mapping[str, int], *, root: bool, excludable: bool, named: bool = False) -> str:
    """The fix for folders a walk could not read, by their kinds and how many folders have each (``counts``;
    B13 round 11 M42): a privacy refusal
    (EPERM) takes the Files and Folders grant; a folder's own permissions (EACCES) take no grant, which cannot
    override them, and never a chmod, since the folder may belong to another account; anything else (a
    provider error, a folder that vanished) is the sync app's, as doctor's fix for a listing error says.
    ``root``: the source folder alone. ``excludable``: no mirrored file is known below the folders and the
    root is not among them, so an exclude retires nothing and is offered; otherwise never (an exclude retires
    the pages under a folder at once, the loop's could-not-be-listed wait warns, and a root cannot be
    excluded). No promise of a retry: the loop's wait says another sync does not clear it. Each fix is
    singular or plural by the folders of its kind, and names its kind ("for the one refused with EACCES",
    "for those ...") only beside another kind (B13 round 12 N36, N37: the number followed how many kinds,
    so two EACCES folders read "a folder's own permissions ... it"). ``named``: the caller has already named
    the folders ("for the folder it could not read, ..."), so a single one is "its", and alone "the
    folder's", never "a folder's" (B13 round 13 O35, O37: "for the folder it could not read, a folder's own
    permissions")."""
    mixed = len(counts) > 1

    def which(kind: str, errno_name: str) -> str:
        return f"for {'the one' if counts[kind] == 1 else 'those'} refused with {errno_name}"

    parts: list[str] = []
    if counts.get(UNKNOWN_PRIVACY):
        parts.append(
            "grant the agent Files and Folders access"
            + (f" {which(UNKNOWN_PRIVACY, 'EPERM')}" if mixed else "")
        )
    if n := counts.get(UNKNOWN_MODE, 0):
        # no nested parentheses: the alarm's advice is itself in parentheses
        if root:
            parts.append(
                "the source folder's own permissions do not let this account read it: check its owner and "
                "mode with `ls -ld`"
            )
        elif n == 1:
            parts.append(
                (f"{which(UNKNOWN_MODE, 'EACCES')}, its" if mixed else "its" if named else "the folder's")
                + " own permissions do not let this account read it: check its owner and mode with `ls -ld`"
                + (", or exclude it" if excludable else "")
            )
        else:
            parts.append(
                (f"{which(UNKNOWN_MODE, 'EACCES')}, " if mixed else "")
                + "their own permissions do not let this account read them: check their owner and mode with "
                "`ls -ld`" + (", or exclude them" if excludable else "")
            )
    if counts.get(UNKNOWN_OTHER) or not parts:
        one = counts.get(UNKNOWN_OTHER) == 1
        if root:
            parts.append("check that the source folder opens in Finder and that its sync app is running")
        elif mixed:
            parts.append(
                "check that the other one opens in Finder and that its sync app is running"
                if one
                else "check that the others open in Finder and that their sync app is running"
            )
        else:
            parts.append(
                f"check that {'it' if one else 'each one'} opens in Finder and that its sync app is running"
            )
    return "; ".join(parts)


@dataclass(frozen=True, slots=True)
class WalkStats:
    """Counters from one walk (reported in STATE.md and the CycleReport)."""

    files: int
    dirs: int
    dataless: int
    excluded: int
    symlinks_skipped: int
    unknown_dirs: tuple[str, ...]  # zero-child dirs in a File Provider domain, and EPERM/EACCES dirs (TCC)
    sentinel_present: bool | None  # None when no sentinel is configured
    empty_cloud_dirs: tuple[str, ...] = ()  # the zero-child cloud dirs below the root (part of unknown_dirs)
    empty_cloud_root: bool = False  # the root itself has zero children in a cloud tree ("." in unknown_dirs)
    # every folder of unknown_dirs with its kind and the reason the walk recorded (B13 round 11 M42, M47)
    unknown_why: tuple[UnknownDir, ...] = ()


# ---------------------------------------------------------------------------------------------------------
# getattrlist
# ---------------------------------------------------------------------------------------------------------


class _AttrList(ctypes.Structure):
    _fields_ = (
        ("bitmapcount", ctypes.c_ushort),
        ("reserved", ctypes.c_uint16),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    )


@dataclass(frozen=True, slots=True)
class _FileAttrs:
    gen_count: int | None
    created_ns: int | None


@functools.cache
def _getattrlist_fn() -> Callable[[bytes, object, object, int, int], int]:
    """Bind libSystem getattrlist (raises OSError(ENOSYS) off macOS)."""
    if sys.platform != "darwin":
        raise OSError(errno_mod.ENOSYS, f"getattrlist is macOS-only (platform {sys.platform})")
    libc = ctypes.CDLL(None, use_errno=True)
    fn = libc.getattrlist
    fn.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32]
    fn.restype = ctypes.c_int
    return fn


def _getattrlist(path: Path, al: _AttrList, size: int, options: int) -> bytes:
    """Call getattrlist and return the raw buffer; raises OSError with the path on failure."""
    fn = _getattrlist_fn()
    buf = ctypes.create_string_buffer(size)
    ctypes.set_errno(0)
    if fn(os.fsencode(path), ctypes.byref(al), buf, size, options) != 0:
        err = ctypes.get_errno() or errno_mod.EINVAL
        raise OSError(err, os.strerror(err), str(path))
    return buf.raw


def _file_attrs(path: Path) -> _FileAttrs:
    """Return (GEN_COUNT or None, creation time ns or None) for ``path`` without following or opening it."""
    al = _AttrList(
        _ATTR_BIT_MAP_COUNT, 0, _ATTR_CMN_RETURNED_ATTRS | _ATTR_CMN_CRTIME | _ATTR_CMN_GEN_COUNT, 0, 0, 0, 0
    )
    raw = _getattrlist(
        path, al, _FILE_BUF, _FSOPT_NOFOLLOW | _FSOPT_PACK_INVAL_ATTRS | _FSOPT_ATTR_CMN_EXTENDED
    )
    returned = int.from_bytes(raw[4:8], sys.byteorder)
    sec = int.from_bytes(raw[_HDR : _HDR + 8], sys.byteorder, signed=True)
    nsec = int.from_bytes(raw[_HDR + 8 : _HDR + 16], sys.byteorder, signed=True)
    gen = int.from_bytes(raw[_HDR + 16 : _HDR + 20], sys.byteorder)
    return _FileAttrs(
        gen_count=gen if returned & _ATTR_CMN_GEN_COUNT and gen != 0 else None,
        created_ns=sec * 1_000_000_000 + nsec if returned & _ATTR_CMN_CRTIME else None,
    )


def _getattrlist_volume_uuid(path: Path) -> str:
    """ATTR_VOL_UUID of the volume holding ``path``; raises OSError if not returned."""
    al = _AttrList(_ATTR_BIT_MAP_COUNT, 0, _ATTR_CMN_RETURNED_ATTRS, _ATTR_VOL_INFO | _ATTR_VOL_UUID, 0, 0, 0)
    raw = _getattrlist(path, al, _VOL_BUF, _FSOPT_PACK_INVAL_ATTRS)
    returned_vol = int.from_bytes(raw[8:12], sys.byteorder)
    value = raw[_HDR : _HDR + 16]
    if not returned_vol & _ATTR_VOL_UUID or value == bytes(16):
        raise OSError(errno_mod.ENOTSUP, "volume UUID not returned by getattrlist", str(path))
    return str(uuid.UUID(bytes=value)).upper()


def _mount_point(path: Path) -> str:
    """Return the mount point of the volume holding ``path`` (``df -P``), through
    :func:`agentsync.ops.deadline.run`, so a report's cut starts none and ends one running (B13 round 36
    C1049)."""
    out: str = deadline.run(
        ["/bin/df", "-P", os.fspath(path)], capture_output=True, text=True, check=True, timeout=30
    ).stdout
    lines = out.strip().splitlines()
    if len(lines) < 2:
        raise OSError(errno_mod.ENOENT, "df printed no mount", str(path))
    cols = lines[-1].split(maxsplit=5)
    if len(cols) < 6:
        raise OSError(errno_mod.ENOENT, f"cannot parse df output {lines[-1]!r}", str(path))
    return cols[5]


def _diskutil_volume_uuid(path: Path) -> str:
    """VolumeUUID from ``diskutil info -plist <mount point>``; raises OSError when absent."""
    try:
        mount = _mount_point(path)
        proc = deadline.run(  # under a report's deadline, as _mount_point (B13 round 36 C1049)
            ["/usr/sbin/diskutil", "info", "-plist", mount], capture_output=True, check=True, timeout=30
        )
        info = plistlib.loads(proc.stdout)
    except (subprocess.SubprocessError, plistlib.InvalidFileException, ValueError) as exc:
        raise OSError(errno_mod.ENOTSUP, f"diskutil fallback failed: {exc}", str(path)) from exc
    value = info.get("VolumeUUID") if isinstance(info, dict) else None
    if not isinstance(value, str) or not value:
        raise OSError(errno_mod.ENOTSUP, "diskutil reported no VolumeUUID", str(path))
    return str(uuid.UUID(value)).upper()


def volume_uuid(path: Path) -> str:
    """Return the UUID of the volume holding ``path`` (getattrlist ATTR_VOL_UUID on its mount point).

    Falls back to ``diskutil info -plist <mount>`` VolumeUUID; raises OSError if neither yields one. Stable
    across reboots, unlike st_dev.
    """
    try:
        return _getattrlist_volume_uuid(path)
    except OSError as exc:
        if exc.errno == errno_mod.ENOENT:
            raise
        log.info("getattrlist(ATTR_VOL_UUID) failed for %s (%s); trying diskutil", path, exc)
    return _diskutil_volume_uuid(path)


def gen_count(path: Path) -> int | None:
    """Return ATTR_CMN_GEN_COUNT via getattrlist (no open, no hydration); None when not returned or 0."""
    return _file_attrs(path).gen_count


def stable_id_for(volume: str, ino: int) -> str:
    """Return the local identity string ``f"{volume}:{ino}"`` (never the path)."""
    return f"{volume}:{ino}"


# ---------------------------------------------------------------------------------------------------------
# walk
# ---------------------------------------------------------------------------------------------------------


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


@functools.cache
def _account_cloud_root() -> Path | None:
    """``<account home>/Library/CloudStorage`` from the password database (independent of $HOME)."""
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir) / "Library" / "CloudStorage"
    except KeyError:
        return None


def _cloud_roots() -> tuple[Path, ...]:
    """``~/Library/CloudStorage`` for $HOME and for the account's real home (launchd/tests may differ), each
    also by the path it resolves to: a source path is stored resolved, so with a home reached through a
    symlink (``/tmp`` is ``/private/tmp``) only that form holds it."""
    roots = set(cloud_storage_roots())
    account = _account_cloud_root()
    if account is not None:
        roots.add(account)
        with contextlib.suppress(OSError, RuntimeError):  # 3.11 raises RuntimeError on a symlink loop
            roots.add(account.resolve())
    return tuple(sorted(roots))


def _is_cloud_tree(path: Path, roots: Sequence[Path]) -> bool:
    """True when ``path`` lies in a File Provider tree (``~/Library/CloudStorage/...``)."""
    return any(is_under(path, r) for r in roots)


def _provider_folder(path: Path, roots: Sequence[Path]) -> Path | None:
    """The provider folder holding ``path`` (``~/Library/CloudStorage/<provider>``, the first component
    below a cloud root); None outside one and for a cloud root itself."""
    p = expand(path)
    for root in roots:
        if root in p.parents:
            return root / p.relative_to(root).parts[0]
    return None


def cloud_provider_root(path: Path) -> Path | None:
    """The File Provider folder holding ``path`` (``~/Library/CloudStorage/<provider>``); None outside one."""
    return _provider_folder(path, _cloud_roots())


def _is_domain(provider: Path) -> bool:
    """Whether a provider folder is a File Provider domain, from its own extended attributes: True when one
    is a File Provider attribute (a real domain root carries ``com.apple.file-provider-domain-id``), when the
    entry is neither a real folder nor a link (:func:`_linked_is_domain`), and when a read fails for any
    reason (EPERM, ENOSYS off macOS, anything: the zero-children rule stands). False only for a clean read
    of a real folder with none, such as a sandbox's ``mkdir`` makes, or of a link to one."""
    try:
        mode = os.lstat(provider).st_mode
        if stat.S_ISLNK(mode):
            return _linked_is_domain(provider)
        if not stat.S_ISDIR(mode):
            return True
        return file_provider_marker(provider) is not None
    except OSError:
        return True


def _linked_is_domain(provider: Path) -> bool:
    """A provider entry that is a symlink, judged by the provider folder its target sits in (B13 round 6
    G40), never by the target's own attributes: only a domain root carries the marker, so a link to a
    subfolder of a domain would read as a plain folder. True when the target cannot be resolved (a link
    loop too), lies outside every cloud root or is a cloud root; else :func:`_is_domain` of that real
    provider folder. The target is resolved in full, so a chain of links ends at a real folder."""
    try:
        target = provider.resolve(strict=True)
    except (OSError, RuntimeError):  # 3.11 raises RuntimeError on a symlink loop
        return True
    real = _provider_folder(target, _cloud_roots())
    return True if real is None else _is_domain(real)


def _zero_children_unknown(path: Path, roots: Sequence[Path], domains: dict[Path, bool]) -> bool:
    """:func:`zero_children_unknown` over the cloud roots ``roots``, each provider folder's
    :func:`_is_domain` read once into ``domains`` (the walk keeps one such cache a walk)."""
    if not _is_cloud_tree(path, roots):
        return False
    provider = _provider_folder(path, roots)
    if provider is None or ".." in expand(path).parts:
        return True
    if (known := domains.get(provider)) is None:
        known = domains[provider] = _is_domain(provider)
    return known


def zero_children_unknown(path: Path) -> bool:
    """Whether a folder at ``path`` that lists zero children is unknown rather than empty: it lies in a
    File Provider domain, where its children may simply not be listed yet. False outside every cloud root;
    True under a cloud root with no provider folder above it, or with a ``..`` in the path (the provider
    folder it names may not be the one it is in); else :func:`_is_domain` of its provider folder. The one
    test the walk and doctor's lines share, so a folder the walk reads as complete is never told it may not
    be enumerated (B13 round 37 C1205)."""
    return _zero_children_unknown(path, _cloud_roots(), {})


def _dir_excluded(rel: str, exclude: Sequence[str]) -> bool:
    """True when a directory matches an exclude glob; ``name/`` (directory-only) patterns match the dir."""
    for pattern in exclude:
        p = glob_strip(pattern)  # as glob_match does: a bare strip() turns "Icon\r" into "Icon"
        if p.endswith("/"):
            p = p.rstrip("/")
            if not p:
                continue
        if glob_match(rel, p):
            return True
    return False


def _birthtime_ns(st: os.stat_result) -> int | None:
    ns = getattr(st, "st_birthtime_ns", None)
    if isinstance(ns, int):
        return ns
    bt = getattr(st, "st_birthtime", None)
    return round(bt * 1_000_000_000) if isinstance(bt, float | int) else None


@dataclass(slots=True)
class _WalkState:
    """Mutable accumulator private to one walk() call."""

    items: list[SourceItem] = dataclasses.field(default_factory=list)
    dirs: int = 0
    excluded: int = 0
    symlinks: int = 0
    unknown: dict[str, str] = dataclasses.field(default_factory=dict)  # rel dir -> reason
    kinds: dict[str, str] = dataclasses.field(default_factory=dict)  # rel dir -> UNKNOWN_* kind
    empty: list[str] = dataclasses.field(default_factory=list)  # zero-child cloud dirs below the root
    unlisted: list[str] = dataclasses.field(default_factory=list)  # dirs whose listing raised OSError
    empty_root: bool = False  # the root itself has zero children in a cloud tree


class CallTimedOutError(TimeoutError):
    """:func:`call_with_timeout` gave up waiting. A subclass, because Python also raises an OS ETIMEDOUT (a
    File Provider warming up) as TimeoutError, and only an abandoned call means a prompt may be waiting."""


def call_with_timeout(fn: Callable[[], _T], timeout_s: float, *, name: str = "agentsync-timed") -> _T:
    """``fn()`` in a daemon thread, bounded by ``timeout_s``: CallTimedOutError past it, ``fn``'s own
    exception re-raised. The thread is abandoned on expiry, so a read that waits on a privacy prompt never
    holds the caller (and never holds the interpreter's exit)."""
    box: queue.Queue[tuple[bool, object]] = queue.Queue(maxsize=1)

    def target() -> None:
        try:
            box.put((True, fn()))
        except BaseException as exc:
            box.put((False, exc))

    threading.Thread(target=target, name=name, daemon=True).start()
    try:
        ok, value = box.get(timeout=timeout_s)
    except queue.Empty:
        raise CallTimedOutError(f"did not finish within {timeout_s:.1f}s") from None
    if not ok:
        assert isinstance(value, BaseException)
        raise value
    return cast(_T, value)


@contextlib.contextmanager
def _listing_policy(dir_dataless: bool) -> Iterator[None]:
    """Allow the provider to fetch a dataless directory's child list (metadata only); else no change."""
    if dir_dataless:
        with materialize_allowed():
            yield
    else:
        yield


def _list_dir(path: Path, *, dir_dataless: bool) -> list[os.DirEntry[str]]:
    with _listing_policy(dir_dataless), os.scandir(path) as it:
        return list(it)


def _file_matcher(include: Sequence[str], exclude: Sequence[str]) -> Callable[[str], bool]:
    """``paths.is_included`` with each glob compiled once per walk (it recompiles and re-parses per call).

    Same regexes as ``paths.glob_match``; walk-built rel paths are already POSIX (no empty or dot parts), so
    ``PurePosixPath(rel).as_posix() == rel`` and the result is identical.
    """
    inc = _any_of(include)
    exc = _any_of(exclude)

    def included(rel: str) -> bool:
        if inc is not None and inc.match(rel) is None:
            return False
        return exc is None or exc.match(rel) is None

    return included


def _any_of(patterns: Sequence[str]) -> re.Pattern[str] | None:
    """One alternation of the globs' anchored, case-insensitive regexes (one match call per path)."""
    if not patterns:
        return None
    # The flags are _glob_regex's own: re-joining .pattern drops them, and without DOTALL a name holding a
    # newline slips past an exclude (exhaust 2026-12-10 F6).
    return re.compile("|".join(f"(?:{_glob_regex(p).pattern})" for p in patterns), re.IGNORECASE | re.DOTALL)


def _effective_exclude(cfg: SourceConfig) -> tuple[str, ...]:
    """``cfg.exclude`` plus the globs its kind always drops: the exclude list every walk of ``cfg`` uses."""
    extra = tuple(p for p in always_excluded(cfg.kind) if p not in cfg.exclude)
    return (*cfg.exclude, *extra)


def _scope_matcher(cfg: SourceConfig) -> Callable[[str], bool]:
    """:func:`in_scope` for one source with the globs compiled once and each directory tested once, however
    many files under it are asked about."""
    exclude = _effective_exclude(cfg)
    included = _file_matcher(cfg.include, exclude)
    pruned: dict[str, bool] = {"": False}  # rel dir -> it, or a directory above it, matches an exclude glob

    def dir_pruned(rel_dir: str) -> bool:
        todo: list[str] = []
        while (known := pruned.get(rel_dir)) is None:
            todo.append(rel_dir)
            rel_dir = rel_dir.rpartition("/")[0]
        for d in reversed(todo):
            known = pruned[d] = known or _dir_excluded(d, exclude)
        return known

    def matches(rel_path: str) -> bool:
        return not dir_pruned(rel_path.rpartition("/")[0]) and included(rel_path)

    return matches


def in_scope(cfg: SourceConfig, rel_path: str) -> bool:
    """True when a walk of ``cfg`` lists a file at ``rel_path`` (POSIX, relative to the root, as ``walk``
    builds it).

    The walk's two rules as one predicate: no directory above the file matches an exclude glob
    (``_dir_excluded``: the walk never descends into it, with or without a trailing ``/`` on the glob), and
    the file passes include/exclude (``_file_matcher``).  The exclude list is the effective one:
    ``cfg.exclude`` plus ``config.always_excluded(cfg.kind)``.  ``paths.is_included`` alone is not this rule:
    with ``exclude = ["Archive"]`` it keeps ``a/Archive/x.pdf``, a file the walk never reaches.  This form
    parses the globs on every call; ``LocalArm.in_scope`` keeps them for the arm's life.
    """
    return _scope_matcher(cfg)(rel_path)


def _warn_unlisted(state: _WalkState, source_id: str, *, echoed: bool) -> None:
    """One warning a walk for the folders whose listing failed, each with its reason (N28). The per-folder
    line is info, and the scan's alarm is not logged, so in a background job (which logs at warning) this is
    the line that brings the reason (privacy grant, file provider, gone) to its log and the setup report.
    ``echoed``: at the end of a walk the scan's unknown-folder alarm names every one of them with its reason,
    so a run that prints its report holds this back (:data:`ECHOED_ALARM`) while the job's err.log keeps it
    (B13 round 16 T37); a walk stopped by a listing time-out holds an alarm that names only the folder that
    stalled, so there it is not."""
    if not state.unlisted:
        return
    unlisted = sorted(state.unlisted, key=natural_key)
    log.warning(
        "%s: %d %s could not be listed: %s%s",
        source_id,
        len(unlisted),
        "folder" if len(unlisted) == 1 else "folders",  # B13 round 13 O35: "1 folder(s)"
        ", ".join(f"{quoted_shown_name(d)} ({state.unknown[d]})" for d in unlisted[:5]),
        f" (+{len(unlisted) - 5} more)" if len(unlisted) > 5 else "",
        extra={ECHOED_ALARM: True} if echoed else None,
    )


def _log_unknown(state: _WalkState, source_id: str) -> None:
    """The walk's info line for each folder it could not read or found with zero children in a cloud tree,
    once the walk ends (a listing time-out included), the root first and the rest in :func:`natural_key`
    order: logged as each was popped, they came in the walk's own order, unlike the alarm that sends the
    person to ``sync -v`` for them (B13 round 28 I48).  A folder unknown because a child's lstat failed is
    neither: its own warning was logged when it failed."""
    unlisted = set(state.unlisted)
    found = unlisted | set(state.empty) | ({"."} if state.empty_root else set())
    rest = sorted((d for d in found if d != "."), key=natural_key)
    for shown in (["."] if "." in found else []) + rest:
        quoted = quoted_shown_name(shown)  # as step 1 lists it, as the alarm that points here does (C1244)
        if shown in unlisted:
            log.info("%s: directory %s is unknown (%s)", source_id, quoted, state.unknown[shown])
        else:
            log.info(
                "%s: directory %s has zero children in a cloud tree; treated as unknown", source_id, quoted
            )


def walk(
    root: Path,
    *,
    source_id: str,
    volume: str,
    include: Sequence[str],
    exclude: Sequence[str],
    with_gen_count: bool = True,
    known: Mapping[str, _KnownStat] | None = None,
    listing_timeout_s: float = LISTING_TIMEOUT_S,
) -> tuple[list[SourceItem], WalkStats]:
    """Walk ``root`` with os.scandir + lstat: never follows symlinks, never opens or reads a file.

    Emits files only (is_dir=False), sorted by rel_path; rel_path is POSIX, NFC-normalised, relative to
    ``root``.  Directories are pruned only by ``exclude`` (``include`` applies to files).  Each item carries
    size, mtime_ns, ctime_ns, created_ns (st_birthtime), ino, mode, dataless (SF_DATALESS), gen_count.
    A directory with zero children in a File Provider domain (a provider folder under ~/Library/CloudStorage
    that ``_is_domain`` does not rule out, read once a walk; in a plain provider folder it is just empty), or
    one raising EPERM/EACCES, is recorded in ``unknown_dirs`` and never read as empty; the folders whose
    listing failed are logged once a walk, at warning, with their reasons (``_warn_unlisted``).  Raises
    FileNotFoundError if ``root`` does not exist, and CallTimedOutError when one directory listing does not
    return within ``listing_timeout_s`` (macOS holds a read until someone clicks Allow on a privacy prompt;
    every later listing would wait on the same prompt, so the walk stops rather than reading anything as
    empty).

    ``known`` (stable_id -> stored H0, from ``Manifest.observation_index``) makes getattrlist conditional:
    a file whose lstat tuple ``(size, mtime_ns, ctime_ns, ino, mode)`` equals its stored row, and whose row
    holds a gen_count and creation time, reuses them instead of a per-file getattrlist.  Any write, chmod,
    rename or link change moves ctime, which APFS (and File Provider) cannot preserve, so an equal tuple
    means the inode was not modified since the row was stamped; gen_count is re-read for every file whose
    tuple moved and for every new file, where it is the change token the next pass compares.
    """
    root_st = os.lstat(root)  # FileNotFoundError propagates
    if stat.S_ISLNK(root_st.st_mode):
        raise NotADirectoryError(
            errno_mod.ENOTDIR, "source root is a symlink; configure the canonical path", str(root)
        )
    if not stat.S_ISDIR(root_st.st_mode):
        raise NotADirectoryError(errno_mod.ENOTDIR, "source root is not a directory", str(root))

    state = _WalkState()
    cloud_roots = _cloud_roots()
    domains: dict[Path, bool] = {}  # provider folder -> _is_domain, read once a walk

    def in_domain(dir_path: Path) -> bool:
        """:func:`zero_children_unknown` with this walk's cloud roots and provider cache."""
        return _zero_children_unknown(dir_path, cloud_roots, domains)

    included = _file_matcher(include, exclude)
    root_dev = root_st.st_dev
    known_get = known.get if known else None
    append = state.items.append
    # (absolute dir, rel prefix, lstat of the dir)
    stack: list[tuple[Path, str, os.stat_result]] = [(root, "", root_st)]
    while stack:
        dir_path, rel_dir, dir_st = stack.pop()
        shown = rel_dir or "."
        try:
            entries = call_with_timeout(
                functools.partial(_list_dir, dir_path, dir_dataless=is_dataless(dir_st)),
                listing_timeout_s,
                name="agentsync-listing",
            )
        except CallTimedOutError:
            _log_unknown(state, source_id)
            _warn_unlisted(state, source_id, echoed=False)
            raise CallTimedOutError(
                f"listing {shown!r} did not return within {listing_timeout_s:.0f}s"
            ) from None
        except OSError as exc:
            # EPERM/EACCES (TCC), EDEADLK/ETIMEDOUT (provider), ENOENT (vanished mid-walk), anything else:
            # the directory's contents are unknown this pass, never empty.
            code = errno_mod.errorcode.get(exc.errno or 0, "E?")
            reason = f"{code}: {exc.strerror or exc}"
            state.unknown[shown] = reason
            state.kinds[shown] = _errno_kind(exc.errno)
            state.unlisted.append(shown)
            # info, logged by ``_log_unknown`` once the walk ends; ``_warn_unlisted`` names it with its reason
            continue
        state.dirs += 1
        if not entries and in_domain(dir_path):
            state.unknown[shown] = "zero children in a cloud tree" + (
                " (dataless)" if is_dataless(dir_st) else ""
            )
            state.kinds[shown] = UNKNOWN_EMPTY
            if rel_dir:
                state.empty.append(rel_dir)
            else:
                state.empty_root = True
            # info, logged by ``_log_unknown`` once the walk ends: the scan's one alarm names these each pass
            continue
        prefix = f"{rel_dir}/" if rel_dir else ""
        for entry in entries:
            name = entry.name
            if not name.isascii():
                name = _nfc(name)
                try:
                    name.encode("utf-8")
                except UnicodeEncodeError:
                    state.excluded += 1
                    log.warning("%s: skipping undecodable name %r in %r", source_id, entry.name, shown)
                    continue
            rel = prefix + name
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                log.debug("%s: %r vanished during the walk", source_id, rel)
                continue
            except OSError as exc:
                code = errno_mod.errorcode.get(exc.errno or 0, "E?")
                state.unknown[shown] = f"lstat {name!r}: {code}: {exc.strerror}"
                state.kinds[shown] = _errno_kind(exc.errno)
                log.warning("%s: cannot lstat %r (%s); %r is unknown", source_id, rel, exc.strerror, shown)
                continue
            mode = st.st_mode
            fmt = mode & _S_IFMT
            if fmt == _S_IFLNK:
                state.symlinks += 1
                continue
            if fmt == _S_IFDIR:
                if _dir_excluded(rel, exclude):
                    state.excluded += 1
                    continue
                if st.st_dev != root_dev:
                    state.excluded += 1
                    log.warning("%s: not crossing into another volume at %r", source_id, rel)
                    continue
                stack.append((Path(entry.path), rel, st))
                continue
            if fmt != _S_IFREG or not included(rel):
                state.excluded += 1
                continue
            prior = known_get(stable_id_for(volume, st.st_ino)) if known_get is not None else None
            if with_gen_count and prior is not None and _reusable(prior, st):
                # The common no-op case: the stored gen_count/creation time stand (see the docstring).
                append(
                    SourceItem(
                        source_id=source_id,
                        stable_id=stable_id_for(volume, st.st_ino),
                        rel_path=rel,
                        name=name,
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        ctime_ns=st.st_ctime_ns,
                        dataless=is_dataless(st),
                        gen_count=prior.gen_count,
                        remote_hashes=_NO_HASHES,
                        created_ns=prior.created_ns,
                        ino=st.st_ino,
                        mode=mode,
                        extra=_NO_EXTRA,
                    )
                )
                continue
            _emit(
                state,
                entry.path,
                rel,
                name,
                st,
                source_id=source_id,
                volume=volume,
                with_gen_count=with_gen_count,
            )

    _log_unknown(state, source_id)
    _warn_unlisted(state, source_id, echoed=True)
    items = _dedupe_hard_links(state, source_id)
    stats = WalkStats(
        files=len(items),
        dirs=state.dirs,
        dataless=sum(1 for i in items if i.dataless),
        excluded=state.excluded,
        symlinks_skipped=state.symlinks,
        unknown_dirs=tuple(sorted(state.unknown, key=natural_key)),
        sentinel_present=None,
        empty_cloud_dirs=tuple(sorted(state.empty, key=natural_key)),
        empty_cloud_root=state.empty_root,
        unknown_why=tuple(
            UnknownDir(d, state.kinds[d], state.unknown[d]) for d in sorted(state.unknown, key=natural_key)
        ),
    )
    return items, stats


_FINDER_PUNCT = "_-,;:!?.'\"()[]{}@*/\\&#%`^+<=>|~$"
"""Punctuation in the order macOS's ``localizedStandardCompare`` (Finder's) ranks it; any other character
that is no letter, digit or space ranks after these, then by itself."""
_NAME_TOKEN = re.compile(r"\s+|\d+|[^\W\d_]+|.", re.S)
_NameToken = tuple[int, int, str]
_FINDER_MARKS = "\u0301\u0300\u0306\u0302\u030c\u030a\u0308\u030b\u0303\u0307\u0327\u0328"
"""Combining marks in the order Finder ranks them (acute before grave, then breve, circumflex, caron, ring,
diaeresis, double acute, tilde, dot above, cedilla, ogonek; ``E, É, è``); any other mark after these, by
its code point (B13 round 29 C212)."""


def _marks(base: list[str], name: str) -> tuple[tuple[int, ...], ...]:
    """Fill ``base`` with ``name``'s characters in NFD less its combining marks (category Mn), and return
    each letter's marks ranked by :data:`_FINDER_MARKS`, letters only and in order, with the trailing empty
    entries trimmed: an unaccented name has ``()``, ``straße`` still ties with ``strasse``, and a digit run's
    width moves no accent onto another letter (``1 Été`` before ``01 Été``, as Finder; C212)."""
    marks: list[tuple[int, ...]] = []
    letter = False  # whether the last base character is a letter, which a mark after it belongs to
    for c in unicodedata.normalize("NFD", name):
        if unicodedata.category(c) == "Mn" and base:
            if letter:
                rank = _FINDER_MARKS.find(c)
                marks[-1] += (rank if rank >= 0 else len(_FINDER_MARKS) + ord(c),)
        else:
            base.append(c)
            letter = c.isalpha()
            if letter:
                marks.append(())
    while marks and not marks[-1]:
        marks.pop()
    return tuple(marks)


def _name_key(
    name: str,
) -> tuple[tuple[_NameToken, ...], tuple[int, ...], tuple[tuple[int, ...], ...]]:
    """One path component's tokens ranked by class, space < punctuation < a number by its value < letters
    case-folded, read from its letters with their accents taken off (NFD less its combining marks, so ``é``
    and ``e`` tokenize alike, in NFC and NFD); the length of each run of digits, which only breaks a tie
    (``file1`` before ``file01``); and the accents per letter (:func:`_marks`; B13 round 29 C212)."""
    tokens: list[_NameToken] = []
    widths: list[int] = []
    base: list[str] = []
    marks = _marks(base, name)
    for t in _NAME_TOKEN.findall("".join(base)):
        if t.isspace():
            tokens.append((0, 0, ""))
        elif t.isdecimal():
            tokens.append((2, int(t), ""))
            widths.append(len(t))
        elif t[0].isalpha():
            tokens.append((3, 0, t.casefold()))
        else:
            rank = _FINDER_PUNCT.find(t)
            tokens.append((1, rank if rank >= 0 else len(_FINDER_PUNCT), t))
    return tuple(tokens), tuple(widths), marks


def natural_key(
    path: str,
) -> tuple[
    tuple[tuple[_NameToken, ...], ...],
    tuple[tuple[tuple[int, ...], ...], ...],
    tuple[tuple[int, ...], ...],
    str,
    str,
]:
    """Finder's order for folder paths (``localizedStandardCompare``): component by component, so a folder's
    children follow it; within one, space before punctuation before numbers by value before letters
    case-folded, an accent taken off its letter; then the accents (``e01`` before ``é1``), then the digit
    runs' widths, then lowercase first (of the NFC form, so NFC and NFD names tie alike), then the raw path,
    so the order is total.
    The walk sorts its unknown and empty folders, and logs them, by it once, so the alarm's first five and
    its "+N more", the stored list, the exclude line, status and ``sync -v`` all agree, as Finder lists them
    ('b 2', 'b2', 'b10'; '... 8', '... 9', '... 10'; B13 round 27 P128, round 28 I24, I105, I48). Measured
    against ``localizedStandardCompare`` on this Mac: equal on 37 named cases and on four of five random sets
    of about 180 names, two places apart on the fifth (a tie-break among names equal but for case or
    zeros), as round 28 measured; and, round 29 C212, on eight accent sets in NFC and in NFD (``Ecole, Été
    2026, Etude``; ``e, é, f``; ``e1, e01, é1, é01``; ``E, É, è``; ``Viet, Viêt, Việt``), where the key
    before put ``Été`` after ``Facture`` and, in NFD, first. Not Finder's: ``ß`` (Finder puts ``straße``
    before ``strase``), and ``ø``, ``œ``, Thai vowels and kana, as before."""
    parts = [_name_key(part) for part in path.split("/")]
    return (
        tuple(t for t, _, _ in parts),
        tuple(m for _, _, m in parts),
        tuple(w for _, w, _ in parts),
        unicodedata.normalize("NFC", path).swapcase(),
        path,
    )


_EXCLUDE_SHOWN = 5  # folders named in one ready-to-paste exclude line; the rest are a count
_GLOB_CHARS = re.compile(r"[*?\[]")


def _unexcluded(cfg: SourceConfig, dirs: Sequence[str]) -> list[str]:
    """``dirs`` (folders of the source, as relative POSIX paths) without those its ``exclude`` prunes today,
    at the folder itself or at a folder above it: what a walk under the current sources.toml still reaches."""
    exclude = (*cfg.exclude, *(p for p in always_excluded(cfg.kind) if p not in cfg.exclude))

    def pruned(rel: str) -> bool:
        parts = rel.split("/")
        return any(_dir_excluded("/".join(parts[: i + 1]), exclude) for i in range(len(parts)))

    return [d for d in dirs if not pruned(d)]


def files_below(folders: Sequence[str], files: Iterable[str]) -> tuple[dict[str, int], frozenset[str]]:
    """Each of ``folders`` (empty cloud folders of a source, relative POSIX paths) with the number of
    ``files`` (mirrored files, relative POSIX paths) below it, counted at the nearest such folder above the
    file, and every folder holding one of ``files`` at or below it. A file counts below a folder whose name
    differs only in case, as the exclude glob matches (``paths.glob_match`` ignores case): the rows of a
    case-only rename upstream are still held under the old name (B13 round 6 G55). One count for the loop's
    waits and the walk's alarm (B13 round 10 L15)."""
    below = dict.fromkeys(folders, 0)
    holding: set[str] = set()
    by_key: dict[str, list[str]] = {}
    for d in below:
        by_key.setdefault(d.casefold(), []).append(d)
    for rel in files:
        parts = rel.split("/")[:-1]
        nested = ["/".join(parts[: i + 1]) for i in range(len(parts))]
        holding.update(nested)
        for folder in reversed(nested):  # the nearest stored folder above the file
            if hit := by_key.get(folder.casefold()):
                for d in hit:
                    below[d] += 1
                break
    return below, frozenset(holding)


def split_empty(below: Mapping[str, int], holding: Collection[str]) -> tuple[list[str], list[str], list[str]]:
    """``below`` (:func:`files_below`) split by the wait each folder lands on: those with no mirrored file
    below them that ``agentsync exclude-empty`` excludes; those whose exclude glob would also prune a folder
    of ``holding`` (a ``[`` is written as ``?``: :func:`_glob_literal`), which it leaves, since excluding one
    would retire those pages at once; and those with mirrored files below them. One rule for the command, the
    waits naming it (B13 round 5 F65) and the walk's alarm that points at those waits (round 10 L15)."""
    clear: list[str] = []
    collides: list[str] = []
    gone = [d for d, files in below.items() if files]
    for d in (d for d, files in below.items() if not files):
        (collides if any(_dir_excluded(h, [_folder_glob(d)]) for h in holding) else clear).append(d)
    return clear, collides, gone


def exclude_advice(cfg: SourceConfig, empty: Sequence[str], where: str) -> str:
    """What to do about ``empty`` (zero-child cloud folders of the source, ``WalkStats.empty_cloud_dirs``):
    a ready-to-paste ``exclude = [...]`` line for the source's table in sources.toml. ``where`` is that file
    as the line names it (``~/agent-context/sources.toml``), and the id is quoted as the file writes it, so a
    search for the printed text finds the table. The caller passes only
    folders with no mirrored file below them: excluding a folder retires its pages. The line keeps the globs
    in force (the configured or default ``exclude``, without the always-excluded ones, which a hand-written
    list cannot drop) and adds the first five folders, each anchored at the root (``/<path>/``) with its glob
    characters made literal; more than five are a count."""
    shown = exclude_globs(cfg, empty[:_EXCLUDE_SHOWN])
    listed = ", ".join(toml_string(g) for g in shown)  # as set_source_exclude writes it (R39-B1)
    more = len(empty) - min(len(empty), _EXCLUDE_SHOWN)
    rest = f" (+{more} more: status names them once these are excluded)" if more > 0 else ""
    return (
        f'set exclude = [{listed}] in [[source]] id = "{cfg.id}" in {where}{rest}; an excluded folder '
        "is not mirrored if it later gains files"
    )


def exclude_globs(cfg: SourceConfig, empty: Sequence[str]) -> list[str]:
    """The ``exclude`` list that keeps the globs in force (the configured or default ``exclude``, without the
    always-excluded ones, which a hand-written list cannot drop) and adds each of ``empty`` (folders of the
    source, relative POSIX paths) anchored at the root (``/<path>/``) with its glob characters made literal;
    one already in the list is not added twice. :func:`exclude_advice` prints it, ``agentsync exclude-empty``
    writes it."""
    kept = [g for g in cfg.exclude if g not in always_excluded(cfg.kind)]
    globs = [_folder_glob(rel) for rel in empty]
    return [*kept, *(g for g in dict.fromkeys(globs) if g not in kept)]


def _folder_glob(rel: str) -> str:
    """The exclude glob of one folder of a source: ``/<path>/``, anchored at the root, glob characters literal
    (``[`` as ``?``: :func:`_glob_literal`)."""
    return f"/{_GLOB_CHARS.sub(_glob_literal, rel)}/"


def _glob_literal(m: re.Match[str]) -> str:
    """A glob character of a folder name, to match itself: ``[*]`` and ``[?]``; ``[`` as ``?`` (any one
    character), since ``[[]`` compiles to a regex Python warns about on every walk."""
    return "?" if m.group(0) == "[" else f"[{m.group(0)}]"


def _reusable(prior: _KnownStat, st: os.stat_result) -> bool:
    """True when the stored row's stat tuple equals this lstat and it holds gen_count + creation time."""
    return (
        bool(prior.gen_count)
        and prior.created_ns is not None
        and prior.ctime_ns == st.st_ctime_ns
        and prior.mtime_ns == st.st_mtime_ns
        and prior.size == st.st_size
        and prior.ino == st.st_ino
        and prior.mode == st.st_mode
    )


def _emit(
    state: _WalkState,
    path: str,
    rel: str,
    name: str,
    st: os.stat_result,
    *,
    source_id: str,
    volume: str,
    with_gen_count: bool,
) -> None:
    """Append one file read in full: gen_count and creation time from getattrlist (never opens it)."""
    stable_id = stable_id_for(volume, st.st_ino)
    gen: int | None = None
    created = _birthtime_ns(st)
    if with_gen_count:
        try:
            attrs = _file_attrs(Path(path))
        except FileNotFoundError:
            log.debug("%s: %r vanished during the walk", source_id, rel)
            return
        except OSError as exc:
            log.debug("%s: getattrlist %r failed (%s); gen_count unknown", source_id, rel, exc)
        else:
            gen = attrs.gen_count
            if attrs.created_ns is not None:
                created = attrs.created_ns
    state.items.append(
        SourceItem(
            source_id=source_id,
            stable_id=stable_id,
            rel_path=rel,
            name=name,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            ctime_ns=st.st_ctime_ns,
            dataless=is_dataless(st),
            gen_count=gen,
            remote_hashes=_NO_HASHES,
            created_ns=created,
            ino=st.st_ino,
            mode=st.st_mode,
            extra=_NO_EXTRA,
        )
    )


def _dedupe_hard_links(state: _WalkState, source_id: str) -> list[SourceItem]:
    """Sort by rel_path and keep the first path of each inode (identity is the inode, never the path)."""
    seen: set[str] = set()
    out: list[SourceItem] = []
    for item in sorted(state.items, key=lambda i: i.rel_path):
        if item.stable_id in seen:
            state.excluded += 1
            log.warning("%s: %r is a hard link to an already-walked inode; skipped", source_id, item.rel_path)
            continue
        seen.add(item.stable_id)
        out.append(item)
    return out


# ---------------------------------------------------------------------------------------------------------
# inbox dedup
# ---------------------------------------------------------------------------------------------------------


@functools.cache
def _local_host_names() -> tuple[str, ...]:
    """This Mac's host names, as OneDrive appends them to conflict copies (``Name-<host>.ext``)."""
    names: set[str] = set()
    for raw in (socket.gethostname(), os.uname().nodename):
        base = raw.strip()
        if base.endswith(".local"):
            base = base[: -len(".local")]
        if base:
            names.add(base)
            names.add(base.split(".", 1)[0])
    return tuple(sorted((n for n in names if len(n) >= 2), key=lambda n: (-len(n), n)))


def fold_conflict_suffix(name: str) -> str:
    """Normalise a name for inbox dedup: NFC, strip ``-<COMPUTERNAME>``, `` (1)``, `` - Copy`` suffixes."""
    name = _nfc(name)
    dot = name.rfind(".")
    stem, ext = (name[:dot], name[dot:]) if dot > 0 else (name, "")
    hosts = _local_host_names()
    changed = True
    while changed:
        changed = False
        candidates = [r.sub("", stem) for r in (*_COPY_SUFFIX_RES, _WINDOWS_DEFAULT_HOST_RE)]
        candidates += [stem[: -len(h) - 1] for h in hosts if stem.lower().endswith("-" + h.lower())]
        for new in candidates:
            if new != stem and new.strip():
                stem = new
                changed = True
                break
    return stem + ext


# ---------------------------------------------------------------------------------------------------------
# arms
# ---------------------------------------------------------------------------------------------------------


def _staging_dest(dest_dir: Path, item: SourceItem) -> Path:
    """Unique staging path per item that keeps the original file name (converters route by suffix)."""
    key = hashlib.sha256(f"{item.source_id}\0{item.stable_id}".encode()).hexdigest()[:16]
    name = item.name
    if not name or "/" in name or "\0" in name or name in (".", ".."):
        name = "file" + item.suffix
    return dest_dir / key / name


class LocalArm:
    """SourceArm for kind ``local``: every scan is a FULL enumeration (T3 is the truth tier)."""

    source_id: str
    kind: SourceKind

    def __init__(self, cfg: SourceConfig) -> None:
        """Bind to one configured local source; raises ConfigError if cfg.kind is not LOCAL/INBOX."""
        if cfg.kind not in (SourceKind.LOCAL, SourceKind.INBOX):
            raise ConfigError(f"source {cfg.id!r}: kind {cfg.kind.value!r} is not served by the local arm")
        if cfg.path is None:
            raise ConfigError(f"source {cfg.id!r}: kind {cfg.kind.value!r} needs 'path'")
        self.cfg = cfg
        self.source_id = cfg.id
        self.kind = cfg.kind
        self.root = cfg.path
        self.last_stats: WalkStats | None = None  # stats of the most recent scan (for STATE.md / reports)
        self.root_missing = False  # the most recent scan found no root (ENOENT), before or during the walk
        self.root_notdir = False  # ... found a root that is not a folder (a file or a link; C2814)
        # what the root branches name, set by the cycle before a scan and run only when the root read fails:
        # ``(shown, unread)``, the kept inbox as typed (``~/agent-context/inbox``) when this source sits on it
        # and its entry is not a folder, or when that entry cannot be read, so the alarm names it, never the
        # link's target, as every other reader does (B13 round 46 C3007, ruling 204). Lazy and bounded by
        # ``listing_timeout_s``: following a link may wait on a privacy prompt (round 47 C3311, C3211)
        self.root_probe: Callable[[], tuple[str | None, str | None]] | None = None
        # the kept inbox as typed when this source is the inbox source on it, else None: set by the cycle
        # (``cycle._kept_inbox_typed``) for the walk's alarm when a root that stats as a folder does not list
        # (the kept inbox itself at mode 000), run only after that listing failed (B13 round 49 C3690 with
        # C3692, lane E's alarm reads it; C3311)
        self.kept_inbox_typed: Callable[[], str | None] | None = None
        # stable_id -> stored H0 of this source (``Manifest.observation_index``), set by the cycle before a
        # scan: files whose lstat tuple still matches skip the per-file getattrlist (see ``walk``).
        self.known_h0: Mapping[str, _KnownStat] | None = None
        self.listing_timeout_s = LISTING_TIMEOUT_S  # per directory listing (see ``walk``); tests shorten it
        self._volume: str | None = None
        self._scope: Callable[[str], bool] | None = None  # compiled by the first ``in_scope`` call

    # -- helpers -------------------------------------------------------------------------------------------

    def _exclude(self) -> tuple[str, ...]:
        return _effective_exclude(self.cfg)

    def _volume_uuid(self) -> str:
        if self._volume is None:
            self._volume = volume_uuid(self.root)
        return self._volume

    def _not_a_folder_alarm(self, shown: str) -> str:
        """The root branches' alarm for the source on the kept inbox whose entry is not a folder
        (``shown``, from :attr:`root_probe`): the folder as typed, and the walk's safety words (B13 round 46
        C3007, ruling 204). ``a file or a link that does not lead to a folder`` covers every entry
        config.inbox_entry reads as not a folder, a looping link and a link through a file too (B13 round 47
        C3213), and the pointer names the line that gives the remedy, loop's note, which status prints as well
        (C3258, ruling 210)."""
        return (
            f"source root is not a folder: {shown} is a file or a link that does not lead to a "
            "folder (walk skipped; nothing is deleted; the note that begins the inbox "
            f"({self.source_id}) is not a folder says what to do, and `{AGENTSYNC_BIN} status` prints it too)"
        )

    def _other_inbox_alarm(self) -> str:
        """The root branches' alarm for an inbox source other than the one on the kept inbox whose root is not
        a folder: ``not a folder``, as doctor and loop's note say it, its full path kept (ruling 103), and its
        own ``until``, the person's folder put back or path fixed, never step 2's, which recreates the kept
        inbox alone (B13 round 47 C3215, ruling 210; C3044, C3261)."""
        return (
            f"source root is not a folder: {self.root} (walk skipped; nothing is deleted; no later sync "
            "lists it until a folder is back at that name or its path is fixed: the note that begins the "
            f"inbox ({self.source_id}) is not a folder says how, and `{AGENTSYNC_BIN} status` prints it too)"
        )

    def _incomplete(self, alarm: str) -> ScanResult:
        log.warning("%s: %s", self.source_id, alarm, extra={ECHOED_ALARM: True})
        return ScanResult(
            source_id=self.source_id,
            pass_kind=PassKind.FULL,
            items=(),
            new_cursor=None,
            enumeration_complete=False,
            alarms=(alarm,),
        )

    def _probe_root(self) -> tuple[str | None, str | None] | ScanResult:
        """:attr:`root_probe`'s answer, run only by a root branch that names it, bounded as the root's own
        reads are; past the limit the scan is held with their words (B13 round 47 C3311)."""
        if self.root_probe is None:
            return None, None
        try:
            return call_with_timeout(self.root_probe, self.listing_timeout_s, name="agentsync-root")
        except CallTimedOutError:
            return self._held(f"reading the root did not return within {self.listing_timeout_s:.0f}s")

    def _link_leads_to_folder(self) -> bool | ScanResult:
        """For an inbox source whose root is a symlink: False when the link does not lead to a folder (a
        loop, a link to nothing, a link through a file, a link to a file), so the walk gives the not-a-folder
        alarm and its own remedy as doctor and loop's note do; True for a link to a real folder, which keeps
        the symlink alarm and is no ``root_notdir`` (B13 round 48 C3511, ruling 226).  Another refusal (a
        denied folder above the target) is no answer about the target's kind: True, the symlink alarm kept.
        The follow is bounded as the root's own reads are; past the limit the scan is held with their
        words."""
        try:
            target = call_with_timeout(self.root.stat, self.listing_timeout_s, name="agentsync-root")
        except CallTimedOutError:
            return self._held(f"reading the root did not return within {self.listing_timeout_s:.0f}s")
        except OSError as exc:
            return exc.errno not in (errno_mod.ELOOP, errno_mod.ENOENT, errno_mod.ENOTDIR)
        return stat.S_ISDIR(target.st_mode)

    def _held(self, what: str) -> ScanResult:
        """A read past ``listing_timeout_s``. Recorded like EPERM: the source is unknown this pass, never
        empty, so nothing is tombstoned; ``listing_held`` tells the cycle not to read anything else under the
        root this pass (each read would wait on the same prompt)."""
        alarm = (
            f"walk of {self.root} stopped: {what}. macOS is most likely waiting for you to click Allow on a "
            "privacy prompt (it can sit behind other windows): click Allow, then re-run the sync "
            "(enumeration incomplete, nothing is deleted)"
        )
        return dataclasses.replace(self._incomplete(alarm), listing_held=True)

    def _sentinel_present(self, items: Sequence[SourceItem]) -> bool | None:
        sentinel = self.cfg.sentinel
        if sentinel is None:
            return None
        want = _nfc(PurePosixPath(sentinel).as_posix())
        if any(i.rel_path == want for i in items):
            return True
        try:  # a directory sentinel: present if it is a real (non-symlink) directory under the root
            return stat.S_ISDIR(os.lstat(self.root / want).st_mode)
        except OSError:
            return False

    def _empty_waits(self, empty: Sequence[str], listed: Sequence[SourceItem] = ()) -> int | None:
        """How many WAITING ON YOU lines the loop gives ``empty`` (this walk's empty cloud folders): one per
        kind of :func:`split_empty` present, at most 3, from the files ``known_h0`` holds plus those this walk
        listed (``listed``), which the cycle writes before the loop reads them: on a first sync ``known_h0``
        is empty, and a file new in this walk can make a ``[`` folder collide (B13 round 11 M55); None when
        ``known_h0`` is not set, so the count is unknown (B13 round 10 L15)."""
        if self.known_h0 is None:
            return None
        files = [
            getattr(row, "rel_path", None)
            for row in self.known_h0.values()
            if not getattr(row, "is_dir", False) and str(getattr(row, "state", "live")) in _PRESENT_STATES
        ]
        if not all(isinstance(rel, str) for rel in files):
            return None  # a row with no path: the count is unknown
        merged = set(cast(list[str], files)) | {i.rel_path for i in listed if not i.is_dir}
        below, holding = files_below(empty, sorted(merged))
        return sum(1 for kind in split_empty(below, holding) if kind)

    def _mirrored_below(self, folders: Sequence[str]) -> bool | None:
        """Whether ``known_h0`` holds a mirrored file below any of ``folders``; None when it is not set or a
        row has no path, so it is not known."""
        if self.known_h0 is None:
            return None
        files = [
            getattr(row, "rel_path", None)
            for row in self.known_h0.values()
            if not getattr(row, "is_dir", False) and str(getattr(row, "state", "live")) in _PRESENT_STATES
        ]
        if not all(isinstance(rel, str) for rel in files):
            return None
        return any(files_below(folders, cast(list[str], files))[0].values())

    def _known_file_count(self) -> int:
        """Files the manifest holds for this source (from ``known_h0``, the cycle's observation index)."""
        if not self.known_h0:
            return 0
        return sum(
            1
            for row in self.known_h0.values()
            if not getattr(row, "is_dir", False) and str(getattr(row, "state", "live")) != "tombstone"
        )

    def _unknown_alarm(self, stats: WalkStats, items: Sequence[SourceItem]) -> str:
        """The alarm for ``stats.unknown_dirs`` (a walk whose root is not empty), one clause per kind: the
        folders it could not read, each with the reason the walk recorded, and the empty cloud folders, each
        group capped at five with its own pointer at ``sync -v``. A wait points here for its own kind ("names
        the folders that could not be listed"; "names the folders", "up to five" past five), so one sorted
        list capped at five hid an unreadable folder behind five empty ones (B13 round 11 M5, M45)."""
        why = {u.name: u for u in stats.unknown_why}
        empties = stats.empty_cloud_dirs
        failed = [
            d for d in stats.unknown_dirs if d not in empties and not (d == "." and stats.empty_cloud_root)
        ]
        # every failed folder with its recorded reason; a WalkStats from elsewhere may carry none
        known = all(d in why for d in failed)
        kinds = Counter(why[d].kind for d in failed if d in why)
        # an exclude is offered only when it retires nothing: no root among them, and no mirrored file known
        # below them (B13 round 11 M42 review: a mirrored folder chmod 000 was offered "or exclude it")
        excludable = "." not in failed and self._mirrored_below(failed) is False

        def listed(names: Sequence[str], reasons: bool = False) -> str:
            # The cap is applied here, so only here is it known that names were held back: the pointer at
            # ``sync -v`` (which logs each folder) is given then, and the waits that point at this alarm
            # never give it (B13 round 7 H12: they named it for a single folder).
            # Each name as step 1 lists it (B13 round 37 C1244), quoted so ", " stays a boundary.
            shown = ", ".join(
                quoted_shown_name(d) + (f" ({why[d].reason})" if reasons else "") for d in names[:5]
            )
            more = len(names) - min(len(names), 5)
            return shown + (f" (+{more} more; `{AGENTSYNC_BIN} sync -v` logs each one)" if more else "")

        # the number by each count (B13 round 14 Q24, Q38, Q42, Q57: "1 unknown dir(s)"); "dir" kept, the
        # alarm's term in the docs and in what a reader greps
        n = len(stats.unknown_dirs)
        head = f"{n} unknown {'dir' if n == 1 else 'dirs'} — "
        tail = "; enumeration incomplete, no deletions this pass"
        if failed and not known:  # no reason recorded: the cause is not known, the old text
            cause = "permission denied (TCC), provider error, or zero children in a cloud tree"
            if not empties:
                advice = "grant the agent Files and Folders access"  # a root cannot be excluded
                if stats.unknown_dirs != (".",):
                    advice = f"exclude a deliberately empty cloud folder, or {advice}"
                return f"{head}{cause}: {listed(stats.unknown_dirs)}{tail} ({advice})"
        if not empties:
            # Only folders it could not read: their reasons, and the fix for those (B13 round 11 M47: "zero
            # children in a cloud tree" and the empty-folder exclude were offered with no empty folder).
            advice = _read_advice(kinds, root=failed == ["."], excludable=excludable)
            return f"{head}could not be read: {listed(failed, reasons=True)}{tail} ({advice})"
        # The loop's WAITING ON YOU lines give the step for the empty cloud folders, and warn against
        # excluding one that held mirrored files (that retires its pages unchecked): point there, never at an
        # exclude. Each folder lands on one of three waits (the exclude-empty line, the `[` collision line,
        # the held-files line; B13 round 5 F11, F65), so one folder means one line, and two or more make one
        # line per wait kind present, at most 3, however many folders (round 6 G57; round 9 K41: the plural
        # "prints them" was false for six folders on the one exclude-empty line). The singular is chosen by
        # those kinds, counted by the loop's own rule (:meth:`_empty_waits`, over the files the cycle writes
        # for this walk too: round 11 M55), not by the folders: six on one wait read "the line"; "each" only
        # for two kinds or more, or an unknown count (round 10 L15). The line is named by its subject, the
        # empty folders, since a folder it could not read beside them gets a wait about the same source (round
        # 11 M46, M56). The waits name this alarm as where the folders are named, so it names them for the
        # step, not the step's command for the folders (round 6 G13, G42): the end of a sync's output, where
        # its waits print, and status, which prints them too, by its full path, which works with ~/.local/bin
        # off PATH (round 5 F44, as §16.51 Q49).
        status = f"`{AGENTSYNC_BIN} status`"
        where = (
            f"the WAITING ON YOU line about the empty cloud {'folder' if len(empties) == 1 else 'folders'} "
            f"in {self.source_id} {SYNC_OUTPUT_END} "
            f"says what to do, and {status} prints it too"
            if len(empties) == 1 or self._empty_waits(empties, items) == 1
            else f"each WAITING ON YOU line about empty cloud folders in {self.source_id} {SYNC_OUTPUT_END} "
            f"says what to do, and {status} prints each one too"
        )
        folders = "folder" if len(empties) == 1 else "folders"
        if not failed:  # counted as the mixed form below counts it (B13 round 14 Q24, Q38)
            cause = f"{len(empties)} empty cloud {folders}, zero children in a cloud tree"
            return f"{head}{cause}: {listed(empties)}{tail} ({where})"
        read = (
            _read_advice(kinds, root=False, excludable=excludable, named=True)
            if known
            else "grant the agent Files and Folders access"
        )
        # the number by each count, as the advice's (B13 round 12 N36, N37: "folder(s)" beside "it")
        empty = "one" if len(empties) == 1 else "ones"
        unread = "folder" if len(failed) == 1 else "folders"
        return (
            f"{head}{len(failed)} could not be read: {listed(failed, reasons=known)}; {len(empties)} empty "
            f"cloud {folders}, zero children in a cloud tree: {listed(empties)}{tail} (for the {unread} it "
            f"could not read, {read}; for the empty {empty}, {where})"
        )

    def _walk_scan(self) -> tuple[list[SourceItem], WalkStats, list[str]] | ScanResult:
        """Walk the root; returns (items, stats, alarms) or an incomplete, empty ScanResult."""

        def root_reads() -> tuple[os.stat_result, str | OSError | None]:
            root_st = os.lstat(self.root)
            if not stat.S_ISDIR(root_st.st_mode):  # a symlink or a file: refused below, no volume read
                return root_st, None
            try:
                return root_st, self._volume_uuid()
            except OSError as exc:
                return root_st, exc

        # The root's own metadata reads share the listings' time limit: a privacy prompt may hold them too.
        self.root_missing = False
        self.root_notdir = False
        try:
            root_st, volume = call_with_timeout(root_reads, self.listing_timeout_s, name="agentsync-root")
        except CallTimedOutError:
            return self._held(f"reading the root did not return within {self.listing_timeout_s:.0f}s")
        except FileNotFoundError:
            self.root_missing = True
            if isinstance(shown := self._probe_root(), ScanResult):
                return shown
            if shown[0] is not None:
                return self._incomplete(self._not_a_folder_alarm(shown[0]))
            return self._incomplete(f"source root missing: {self.root} (walk skipped; nothing is deleted)")
        except OSError as exc:
            if isinstance(shown := self._probe_root(), ScanResult):
                return shown
            if shown[0] is not None:  # ENOTDIR or ELOOP through the kept inbox's link (round 47 C3312)
                self.root_notdir = True
                return self._incomplete(self._not_a_folder_alarm(shown[0]))
            if shown[1] is not None:  # the kept inbox's entry cannot be read: named as typed (C3211)
                return self._incomplete(_unread_root_alarm(shown[1], exc.strerror))
            if exc.errno == errno_mod.ENOTDIR and self.kind is SourceKind.INBOX:  # a path through a file
                self.root_notdir = True
                return self._incomplete(self._other_inbox_alarm())
            return self._incomplete(f"source root unreadable: {self.root}: {exc.strerror}")
        if stat.S_ISLNK(root_st.st_mode):
            if isinstance(shown := self._probe_root(), ScanResult):
                return shown
            if shown[0] is not None:
                self.root_notdir = True
                return self._incomplete(self._not_a_folder_alarm(shown[0]))
            if self.kind is SourceKind.INBOX:  # any other inbox source: is it a folder at all? (C3511)
                if isinstance(leads := self._link_leads_to_folder(), ScanResult):
                    return leads
                if not leads:
                    self.root_notdir = True
                    return self._incomplete(self._other_inbox_alarm())
            else:
                self.root_notdir = True
            return self._incomplete(f"source root is a symlink: {self.root}; configure the canonical path")
        if not stat.S_ISDIR(root_st.st_mode):
            self.root_notdir = True
            if isinstance(shown := self._probe_root(), ScanResult):
                return shown
            if shown[0] is not None:
                return self._incomplete(self._not_a_folder_alarm(shown[0]))
            if self.kind is SourceKind.INBOX:  # any other inbox source: its own remedy (round 47 C3215)
                return self._incomplete(self._other_inbox_alarm())
            return self._incomplete(f"source root is not a directory: {self.root}")
        if not isinstance(volume, str):
            return self._incomplete(f"volume UUID unavailable for {self.root}: {volume}")
        try:
            items, stats = walk(
                self.root,
                source_id=self.source_id,
                volume=volume,
                include=self.cfg.include,
                exclude=self._exclude(),
                known=self.known_h0,
                listing_timeout_s=self.listing_timeout_s,
            )
        except FileNotFoundError:
            self.root_missing = True
            return self._incomplete(f"source root vanished during the walk: {self.root}")
        except CallTimedOutError as exc:
            return self._held(str(exc))
        except OSError as exc:
            return self._incomplete(f"walk failed at {self.root}: {exc}")
        sentinel = self._sentinel_present(items)
        stats = dataclasses.replace(stats, sentinel_present=sentinel)
        alarms: list[str] = []
        known_files = self._known_file_count()
        empty_root = (
            not items
            and stats.dirs <= 1
            and not stats.excluded
            and (not stats.unknown_dirs or stats.empty_cloud_root)
        )
        if empty_root and known_files:
            # An existing but EMPTY root (an unmounted volume's mount point, a sync client that has not
            # populated it yet) while files are mirrored: a scope with zero children is unknown, never
            # "everything was deleted" (design 4.7), sentinel or not.
            stats = dataclasses.replace(stats, unknown_dirs=(".",))
            alarms.append(
                f"source root {self.root} is empty but {plural(known_files, 'file')} "
                f"{'is' if known_files == 1 else 'are'} mirrored "
                "(unmounted volume?): "
                "enumeration incomplete, nothing is deleted"
            )
        elif empty_root and stats.unknown_dirs:
            # An empty cloud root with nothing mirrored yet: a root cannot be excluded, so no exclude advice.
            alarms.append(
                f"source root {self.root} has zero children in a cloud tree: enumeration incomplete, "
                "nothing is deleted"
            )
        if sentinel is False:
            alarms.append(
                f"sentinel {self.cfg.sentinel!r} missing under {self.root}: enumeration treated as incomplete"
            )
        if stats.unknown_dirs and not empty_root:
            alarms.append(self._kept_root_alarm(stats) or self._unknown_alarm(stats, items))
        return items, stats, alarms

    def _kept_root_alarm(self, stats: WalkStats) -> str | None:
        """C3211's alarm for a walk whose one unknown folder is its own root, refused by its mode or by macOS
        privacy, when this is the inbox source on the kept inbox (the kept inbox itself at mode 000, which
        stats as a folder and so reached the walk): ``source root is not read: <inbox as typed>: <strerror>``,
        the words every other reader of it gives, logged as ``_incomplete`` logs them, where the walk's
        generic words pointed at ``ls -ld`` (B13 round 49 C3692, ruling 237).  The probe
        (``kept_inbox_typed``, lane B's ``cycle._kept_inbox_typed``) runs only here, after the listing
        failed, bounded by ``listing_timeout_s`` (round 47 C3311); None, past its time or for any other
        source, keeps the generic alarm.  The walk's items and stats are unchanged."""
        if stats.unknown_dirs != (".",) or self.kind is not SourceKind.INBOX or self.kept_inbox_typed is None:
            return None
        why = next((u for u in stats.unknown_why if u.name == "."), None)
        if why is None or why.kind not in (UNKNOWN_MODE, UNKNOWN_PRIVACY):
            return None
        try:
            typed = call_with_timeout(self.kept_inbox_typed, self.listing_timeout_s, name="agentsync-inbox")
        except CallTimedOutError:
            return None
        if typed is None:
            return None
        alarm = _unread_root_alarm(typed, why.reason.split(": ", 1)[-1])
        log.warning("%s: %s", self.source_id, alarm, extra={ECHOED_ALARM: True})
        return alarm

    # -- SourceArm -----------------------------------------------------------------------------------------

    def scan(self, cursor: str | None, *, full: bool) -> ScanResult:
        """Walk the source root; ``cursor`` and ``full`` are ignored (always FULL, new_cursor=None).

        enumeration_complete is True only if the root exists, the sentinel (if configured) is present, and
        ``unknown_dirs`` is empty; otherwise False with an alarm naming the cause.  Root missing -> an empty
        ScanResult with enumeration_complete=False (never mass deletion).
        """
        del cursor, full
        walked = self._walk_scan()
        if isinstance(walked, ScanResult):
            self.last_stats = None
            return walked
        items, stats, alarms = walked
        self.last_stats = stats
        complete = stats.sentinel_present is not False and not stats.unknown_dirs
        log.info(
            "%s: walked %d files, %d dirs (%d dataless, %d excluded, %d symlinks skipped); complete=%s",
            self.source_id,
            stats.files,
            stats.dirs,
            stats.dataless,
            stats.excluded,
            stats.symlinks_skipped,
            complete,
        )
        return ScanResult(
            source_id=self.source_id,
            pass_kind=PassKind.FULL,
            items=tuple(items),
            new_cursor=None,
            enumeration_complete=complete,
            unknown_dirs=stats.unknown_dirs,
            alarms=tuple(alarms),
        )

    def in_scope(self, rel_path: str) -> bool:
        """:func:`in_scope` for this source, compiled once per arm.  The cycle asks it about queued rows and
        about rows an incomplete pass did not list: a file the config no longer covers is not fetched, and
        its row is retired."""
        if self._scope is None:
            self._scope = _scope_matcher(self.cfg)
        return self._scope(rel_path)

    def _source_path(self, item: SourceItem) -> Path:
        rel = PurePosixPath(item.rel_path)
        if rel.is_absolute() or not rel.parts or any(p in ("", ".", "..") for p in rel.parts):
            raise MaterialiseError(item.rel_path, None, "rel_path escapes the source root")
        return self.root.joinpath(*rel.parts)

    def _check_identity(self, path: Path, item: SourceItem) -> None:
        st = os.lstat(path)  # FileNotFoundError propagates
        if item.ino is not None and st.st_ino != item.ino:
            raise FileNotFoundError(
                errno_mod.ENOENT, f"inode changed ({item.ino} -> {st.st_ino}); re-classify", str(path)
            )

    def fetch(self, item: SourceItem, dest_dir: Path, budget: ByteBudget) -> FetchResult:
        """Materialise ``root/item.rel_path`` into ``dest_dir`` via ``materialise.materialise``.

        Re-lstats first: if the inode no longer matches ``item.ino`` raises FileNotFoundError (re-classify).
        """
        if item.source_id != self.source_id:
            raise ValueError(f"item of source {item.source_id!r} fetched through arm {self.source_id!r}")
        path = self._source_path(item)
        self._check_identity(path, item)
        dest = _staging_dest(dest_dir, item)
        result = materialise(path, dest, budget)
        try:
            self._check_identity(path, item)  # a safe-save between our lstat and materialise's
        except FileNotFoundError:
            with contextlib.suppress(FileNotFoundError):
                dest.unlink()
            raise
        return FetchResult(
            stable_id=item.stable_id, path=result.dest, size=result.size, content_sha256=result.content_sha256
        )

    def stage_if_empty(self, item: SourceItem, dest_dir: Path) -> FetchResult | None:
        """Stage ``root/item.rel_path`` as an empty file only when it holds 0 bytes, reading no byte of it
        (B13 round 41 C2038 with C2086, ruling 144): the zero-byte recording probe of a source's queue
        (``cycle._empty_recording``). The path must be the listed inode and a regular file, not dataless, of
        size 0, both at its lstat and on the descriptor opened with ``O_NOFOLLOW`` (no materialisation is
        allowed: an empty local file needs none); an empty file is staged, and the descriptor's size and the
        path's inode, size and mtime are checked again. Any other answer, or a file that grew, was replaced or
        went away, returns None with nothing staged and no byte read, so the recording waits for the recording
        pass. The checks before and after, which read no content, replace InboxArm's second hash for a file
        that is empty; InboxArm inherits this unchanged."""
        if item.source_id != self.source_id:
            raise ValueError(f"item of source {item.source_id!r} fetched through arm {self.source_id!r}")
        path = self._source_path(item)
        try:
            st0 = os.lstat(path)
        except OSError:
            return None
        if item.ino is not None and st0.st_ino != item.ino:
            return None
        if not stat.S_ISREG(st0.st_mode) or st0.st_size != 0 or is_dataless(st0):
            return None
        try:  # a FIFO swapped in after the lstat opens at once and fails the fstat check (B13 round 42 C2294)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return None
        dest = _staging_dest(dest_dir, item)
        staged = False
        try:
            opened = os.fstat(fd)
            if not _still_empty(opened, st0):
                return None
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.unlink(missing_ok=True)
            staged = True
            made = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            os.close(os.open(dest, made, 0o600))
            after = os.fstat(fd)
            try:
                st1 = os.lstat(path)
            except OSError:
                st1 = None
            if (
                not _still_empty(after, st0)
                or st1 is None
                or not _still_empty(st1, st0)
                or after.st_mtime_ns != st0.st_mtime_ns
                or st1.st_mtime_ns != st0.st_mtime_ns
            ):
                return None
            staged = False  # the caller owns it now
            return FetchResult(
                stable_id=item.stable_id, path=dest, size=0, content_sha256=hashlib.sha256(b"").hexdigest()
            )
        finally:
            os.close(fd)
            if staged:  # nothing staged is left: the file, then its per-item folder if empty
                with contextlib.suppress(FileNotFoundError):
                    dest.unlink()
                with contextlib.suppress(OSError):
                    dest.parent.rmdir()


def _still_empty(st: os.stat_result, st0: os.stat_result) -> bool:
    """True when ``st`` is the file ``st0`` was (same inode and device), still a regular file of 0 bytes and
    not dataless: ``LocalArm.stage_if_empty``'s test, read from a stat that opens no content."""
    return (
        (st.st_ino, st.st_dev) == (st0.st_ino, st0.st_dev)
        and stat.S_ISREG(st.st_mode)
        and st.st_size == 0
        and not is_dataless(st)
    )


@dataclasses.dataclass
class SettleBudget:
    """The wait one interactive sync has left for settling inbox files; every inbox arm of the cycle shares
    one (field N4)."""

    remaining_s: float = INBOX_SETTLE_MAX_S


class InboxArm(LocalArm):
    """SourceArm for kind ``inbox``: LocalArm plus quiescence, lock-file ignores and max(created,
    modified)."""

    def __init__(self, cfg: SourceConfig) -> None:
        """Bind to one configured inbox source (see LocalArm)."""
        super().__init__(cfg)
        self._clock: Callable[[], int] = time.time_ns  # wall clock in ns; replaceable in tests
        self._sleep: Callable[[float], None] = time.sleep  # replaceable in tests
        # Set by the cycle for an interactive sync (field N4): when the only gap in a walk is withheld files,
        # wait until the youngest settles and list the inbox once more, drawing the wait from this budget.
        self.settle: SettleBudget | None = None

    def scan(self, cursor: str | None, *, full: bool) -> ScanResult:
        """As LocalArm.scan, but items whose size/mtime changed within ``quiescence_s`` are withheld.

        mtime_ns is reported as max(created_ns, mtime_ns) (a copied file keeps its original mtime).  Withheld
        items make enumeration_complete False (they are neither new nor absent this pass).  With ``settle``
        set and withheld files the walk's only gap, the arm sleeps until the youngest of them leaves the
        window, at most what ``settle`` has left (nothing when even the oldest would not settle in that time;
        a future-dated file is never waited for and stays withheld), and walks once more; what is still
        withheld then stays withheld.
        """
        del cursor, full
        quiescence_ns = self.cfg.quiescence_s * 1_000_000_000
        for attempt in range(2):
            walked = self._walk_scan()
            if isinstance(walked, ScanResult):
                self.last_stats = None
                return walked
            items, stats, alarms = walked
            self.last_stats = stats
            now = self._clock()
            horizon = now - quiescence_ns
            kept: list[SourceItem] = []
            withheld: list[str] = []
            withheld_ids: list[str] = []
            settling: list[int] = []  # withheld stamps that leave the window in time (not future-dated)
            for item in items:
                created = item.created_ns if item.created_ns is not None else item.mtime_ns
                stamp = max(item.mtime_ns, item.ctime_ns, created)
                if stamp > horizon:
                    withheld.append(item.rel_path)
                    withheld_ids.append(item.stable_id)
                    if stamp <= now:
                        settling.append(stamp)
                    continue
                kept.append(
                    dataclasses.replace(
                        item,
                        mtime_ns=max(created, item.mtime_ns),
                        extra={"dedup_name": fold_conflict_suffix(item.name)},
                    )
                )
            budget = self.settle
            only_withheld = stats.sentinel_present is not False and not stats.unknown_dirs
            if attempt or budget is None or not settling or not only_withheld:
                break
            if (min(settling) - horizon) / 1e9 > budget.remaining_s:
                break  # not even the oldest settles in the time this sync has left
            wait_s = min((max(settling) - horizon) / 1e9, budget.remaining_s)  # until the youngest leaves
            budget.remaining_s -= wait_s
            log.warning(
                "%s: %s still settling; waiting %.0fs, then listing the inbox once more",
                self.source_id,
                plural(len(withheld), "inbox item"),
                wait_s,
                extra={PROGRESS: True},
            )
            self._sleep(wait_s)
        # the withheld alarm is the cycle's (withheld_alarm): a ``materialise PATH`` run reads a named file
        # the walk withheld, so only the cycle knows which paths it still holds back (B13 round 45 C2813)
        complete = stats.sentinel_present is not False and not stats.unknown_dirs and not withheld
        log.info(
            "%s: inbox walk %d files (%d withheld, %d excluded); complete=%s",
            self.source_id,
            stats.files,
            len(withheld),
            stats.excluded,
            complete,
        )
        return ScanResult(
            source_id=self.source_id,
            pass_kind=PassKind.FULL,
            items=tuple(kept),
            new_cursor=None,
            enumeration_complete=complete,
            unknown_dirs=stats.unknown_dirs,
            alarms=tuple(alarms),
            withheld=tuple(withheld_ids),
            withheld_paths=tuple(withheld),
        )

    def fetch(self, item: SourceItem, dest_dir: Path, budget: ByteBudget) -> FetchResult:
        """As LocalArm.fetch, plus two-read agreement: hash differs across two reads -> MaterialiseError."""
        first = super().fetch(item, dest_dir, budget)
        path = self._source_path(item)
        try:
            with materialize_allowed():
                second = sha256_file(path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                first.path.unlink()
            raise
        if second != first.content_sha256:
            with contextlib.suppress(FileNotFoundError):
                first.path.unlink()
            raise MaterialiseError(
                str(path), None, "unstable: two reads disagree (still being written?); retried next cycle"
            )
        return first
