"""Value types shared by every agentsync module (the vocabulary of docs/design/CONTRACTS.md)."""

from __future__ import annotations

import enum
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple, Protocol

from agentsync.errors import BudgetExhaustedError

TreeLookup = Callable[[str], tuple[str | None, str] | None]
"""Manifest lookup ``stable_id -> (parent_id, name)`` the Graph drive arm derives paths from (None =
unknown)."""

ExtraValue = str | int | float | bool | None
"""Allowed value type in ``SourceItem.extra`` (JSON scalars only, so it serialises deterministically)."""


class SourceKind(enum.StrEnum):
    """Which arm owns a source (design section 4.2)."""

    LOCAL = "local"  # arm B: a folder (typically a File Provider sync-client folder), T3 metadata walk
    INBOX = "inbox"  # arm C: manual drag-and-drop folder; max(created, modified), quiescence, dedup
    GRAPH_DRIVE = "graph_drive"  # arm A: OneDrive / SharePoint document library, one delta cursor per drive
    GRAPH_MAIL = "graph_mail"  # arm A: one mail folder, folder-scoped message delta
    GRAPH_TEAMS = "graph_teams"  # arm A: one Teams channel, read back to the last seen -> monthly rollups

    @property
    def is_graph(self) -> bool:
        """True for the three Graph-backed kinds."""
        return self in (SourceKind.GRAPH_DRIVE, SourceKind.GRAPH_MAIL, SourceKind.GRAPH_TEAMS)


class SourceState(enum.StrEnum):
    """Operator-declared lifecycle of a configured source (design section 4.2 Arm 0, 4.7 retirement)."""

    PAUSED = "paused"
    LIVE = "live"
    RETIRED = "retired"


class PassKind(enum.StrEnum):
    """The two pass kinds the classifier must never confuse (design section 4.3)."""

    DELTA = "delta"  # incremental: deletes only from explicit tombstones
    FULL = "full_enumeration"  # bootstrap / 410 resync / reconcile / T3 walk: absence is evidence if complete


class RowState(enum.StrEnum):
    """Manifest ``items.state`` (design section 4.3): a failure is a row, never a log line."""

    LIVE = "live"
    DATALESS = "dataless"
    TOMBSTONE = "tombstone"
    QUARANTINED = "quarantined"
    REFUSED = "refused"


PRESENT_STATES: tuple[RowState, ...] = (
    RowState.LIVE,
    RowState.DATALESS,
    RowState.QUARANTINED,
    RowState.REFUSED,
)
"""Row states of an object the mirror holds (everything except a tombstone): one tuple for the cycle, the
manifest and the walk's alarm, so the alarm's count of waits cannot drift from the loop's (B13 round 11
M63)."""


class Verdict(enum.StrEnum):
    """Per-object classifier verdicts, exactly the states of design section 4.3.

    Phase 1 (zero bytes) yields CREATED, DATALESS, UNCHANGED, MAYBE_CHANGED, METADATA_ONLY, DELETED,
    DELETION_CANDIDATE.  Phase 2 (after ``materialise``) turns MAYBE_CHANGED/CREATED into
    TOUCHED_NOT_CHANGED or CHANGED.  Phase 3 (after conversion) turns CHANGED into OUTPUT_UNCHANGED when every
    unit's H2 equals the recorded one (ninja ``restat`` early cutoff).  A rename is not a verdict: it is
    ``Classification.prev_path`` and classification of content continues.
    """

    CREATED = "created"  # stable id never seen before in this source
    UNCHANGED = "unchanged"  # provider hash / cTag / stat tuple equal (and not racily clean)
    MAYBE_CHANGED = "maybe_changed"  # a zero-byte signal moved; needs H1 to decide
    METADATA_ONLY = "metadata_only"  # eTag moved but size/mtime/hash hold: re-map path, rewrite frontmatter
    DATALESS = "dataless"  # SF_DATALESS placeholder: never open, never hash, never read null hash as a diff
    TOUCHED_NOT_CHANGED = "touched_not_changed"  # bytes read, canonical hash (H1) equal: update H0 only
    CHANGED = "changed"  # H1 differs: convert (through the cache)
    OUTPUT_UNCHANGED = "output_unchanged"  # converted, but every unit's H2 equals the recorded one
    DELETED = "deleted"  # explicit tombstone (Graph ``deleted`` facet, confirmed mail removal)
    DELETION_CANDIDATE = "deletion_candidate"  # absent from a COMPLETE full enumeration; subject to breaker
    DEFERRED = "deferred"  # needed bytes but the per-cycle budget was exhausted; retried next cycle
    QUARANTINED = "quarantined"  # IRM/encrypted/password/pending/checked-out/secret-in-content/duplicate
    REFUSED = "refused"  # no converter for the type, or out of scope: stub page, never silent
    ERROR = "error"  # unexpected failure on this object; recorded on the row, cycle continues


class OutputStatus(enum.StrEnum):
    """Manifest ``outputs.status`` (design section 4.3 ``output`` table)."""

    OK = "ok"
    FAILED = "failed"
    SKIPPED_DATALESS = "skipped-dataless"
    QUARANTINED = "quarantined"
    REFUSED = "refused"
    TOMBSTONE = "tombstone"


class PageStatus(enum.StrEnum):
    """Mirror page frontmatter ``status`` (design section 4.4); read verbatim by the refresh queue."""

    CURRENT = "current"
    DELETED = "deleted"
    SUPERSEDED = "superseded"
    UNREADABLE = "unreadable"
    REFUSED = "refused"
    ARCHIVED = "archived"  # a docs/archive/ copy of a page whose source was deleted ([governance] archive)


class ConversionStatus(enum.StrEnum):
    """Outcome of one conversion."""

    OK = "ok"
    FAILED = "failed"  # converter raised / produced nothing: stub page, row status failed
    UNREADABLE = "unreadable"  # encrypted / password-protected / IRM bytes: UNREADABLE stub, quarantined row
    REFUSED = "refused"  # no converter registered for the type


class UnitKind(enum.StrEnum):
    """Addressable citation unit kinds (design section 4.4, 'one file per addressable citation unit')."""

    WHOLE = "whole"
    INDEX = "index"  # e.g. <Name>.xlsx.d/00-index.md, the workbook's grep-recall surface
    SHEET = "sheet"
    SUMMARY = "summary"  # streaming path for giant workbooks: schema + sample + CSV sidecar
    WINDOW = "window"  # one five-minute window of a meeting recording, <Name>.mp4.d/NN-tHHMMSS.md


class ChangeOp(enum.StrEnum):
    """CHANGELOG / commit-subject operation letters."""

    ADDED = "A"
    MODIFIED = "M"
    RENAMED = "R"
    DELETED = "D"


class CycleMode(enum.StrEnum):
    """How a cycle was invoked (one launchd job per mode, design section 4.7)."""

    POLL = "poll"  # delta where a cursor exists; local sources still walk (T3 is the full enumeration)
    RECONCILE = "reconcile"  # full enumeration for every source
    DRY_RUN = "dry_run"  # classify only: no materialise, no publish, no commit, cursors untouched


# ---------------------------------------------------------------------------------------------------------
# Observation
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RemoteHashes:
    """Provider-side hashes as reported by Graph; each comparable ONLY to itself, never to a local sha256."""

    quickxor: str | None = None
    sha256: str | None = None  # documented "isn't supported. Don't use" for drives; carried if present
    sha1: str | None = None

    @property
    def empty(self) -> bool:
        """True when the provider supplied no hash at all."""
        return self.quickxor is None and self.sha256 is None and self.sha1 is None


@dataclass(frozen=True, slots=True)
class SourceItem:
    """One observed object from any arm, in one schema (design section 4.2 'one change-record schema').

    Identity is ``(source_id, stable_id)`` and is NEVER the path: local = ``f"{volume_uuid}:{inode}"``;
    graph drive = driveItem id; mail = message id; teams = ``f"{channel_id}:{yyyy-mm}"`` (monthly rollup).
    ``rel_path`` is a derived, mutable POSIX path relative to the source root, NFC-normalised.
    Times are integer nanoseconds since the epoch (UTC); for Graph items they come from
    ``lastModifiedDateTime``/``createdDateTime``.  ``extra`` holds arm-specific JSON scalars (sorted on
    export) and is excluded from hashing/equality of the dataclass.
    """

    source_id: str
    stable_id: str
    rel_path: str
    name: str
    size: int
    mtime_ns: int
    ctime_ns: int
    is_dir: bool = False
    dataless: bool = False
    gen_count: int | None = None  # ATTR_CMN_GEN_COUNT; None/0 = unknown => hash to confirm
    remote_hashes: RemoteHashes = field(default_factory=RemoteHashes)
    etag: str | None = None
    ctag: str | None = None
    deleted: bool = False  # explicit tombstone from the provider (never inferred from absence)
    parent_id: str | None = None  # id -> (parent, name) tree; paths are re-derived from it
    created_ns: int | None = None  # birthtime / createdDateTime; inbox arm keys on max(created, modified)
    ino: int | None = None  # H0 stat tuple (local only)
    mode: int | None = None  # H0 stat tuple (local only)
    content_type: str | None = None  # MIME type where the provider reports it
    extra: Mapping[str, ExtraValue] = field(default_factory=dict, hash=False, compare=False)

    @property
    def suffix(self) -> str:
        """Lower-case extension of ``name`` including the dot, e.g. ``.xlsx`` (``.teams.json`` kept whole)."""
        low = self.name.lower()
        if low.endswith(".teams.json"):
            return ".teams.json"
        dot = low.rfind(".")
        return low[dot:] if dot > 0 else ""


@dataclass(frozen=True, slots=True)
class ScanResult:
    """What one arm's ``scan`` returns for one source and one pass.

    ``new_cursor`` is the PENDING cursor (e.g. the final ``@odata.deltaLink``): the cycle stores it as
    pending and promotes it only after the git commit.  ``enumeration_complete`` is True only for a
    FULL pass that saw the whole scope (every page, canary present, no budget abort).
    """

    source_id: str
    pass_kind: PassKind
    items: tuple[SourceItem, ...]
    new_cursor: str | None
    enumeration_complete: bool
    cursor_reset: bool = False  # a 410 or a dropped bad cursor forced a re-enumeration this pass
    unknown_dirs: tuple[str, ...] = ()  # zero-child cloud dirs / EPERM dirs: 'unknown', never 'empty'
    alarms: tuple[str, ...] = ()  # operator-visible problems (bad cursor dropped, canary missing, ...)
    # a read of the root past its time limit: macOS is holding it for an Allow prompt, so every other read
    # under the root would wait too; the cycle fetches, rewrites and removes nothing for the source this pass
    listing_held: bool = False
    # stable ids an inbox walk listed but held back (changed within quiescence_s): present, so the cycle
    # stamps their rows seen, though neither new nor changed this pass
    withheld: tuple[str, ...] = ()
    # and their paths relative to the source root: a new start keeps the page of each for the next pass
    # rather than count it removed (B13 round 27 P117)
    withheld_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FetchResult:
    """Bytes of one item, copied into the staging dir by ``SourceArm.fetch``."""

    stable_id: str
    path: Path  # staging copy; converters read ONLY this, never the live source path
    size: int
    content_sha256: str  # sha256 of exactly the bytes at ``path``


class SourceArm(Protocol):
    """The uniform interface every arm class implements; ``cycle.py`` depends only on this."""

    source_id: str
    kind: SourceKind

    def scan(self, cursor: str | None, *, full: bool) -> ScanResult:
        """Enumerate changes since ``cursor`` (or everything when ``full`` or cursor is None); zero file
        bytes."""
        ...

    def fetch(self, item: SourceItem, dest_dir: Path, budget: ByteBudget) -> FetchResult:
        """Copy one item's bytes into ``dest_dir`` charging ``budget``; raises BudgetExhaustedError first."""
        ...


class ByteBudget:
    """Mutable per-cycle, per-source byte/file budget; ``charge`` raises BudgetExhaustedError when exceeded.

    The byte side bounds downloads: callers charge a file's size only when reading it downloads it (a
    dataless, online-only local file, or any Graph item), and 0 bytes for an already-local file, which still
    counts one file against ``max_files``.

    Deliberately not a frozen dataclass: one instance lives for one source for one cycle.
    """

    __slots__ = ("files_used", "max_bytes", "max_files", "used")

    def __init__(self, max_bytes: int, max_files: int) -> None:
        self.max_bytes = max_bytes
        self.max_files = max_files
        self.used = 0
        self.files_used = 0

    def can_afford(self, size: int) -> bool:
        """True when one more file of ``size`` bytes fits in both budgets."""
        return self.used + size <= self.max_bytes and self.files_used + 1 <= self.max_files

    def charge(self, size: int) -> None:
        """Reserve one file of ``size`` bytes or raise BudgetExhaustedError without charging."""
        if not self.can_afford(size):
            raise BudgetExhaustedError(
                f"budget exhausted: {self.used}+{size} of {self.max_bytes} bytes, "
                f"{self.files_used}+1 of {self.max_files} files"
            )
        self.used += size
        self.files_used += 1

    @property
    def remaining_bytes(self) -> int:
        """Bytes still available this cycle."""
        return max(0, self.max_bytes - self.used)


# ---------------------------------------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CanonicalHash:
    """H1: canonical content hash plus the per-part digests it rolled up (so a CHANGED verdict can log
    parts)."""

    sha256: str
    method: str  # e.g. "ooxml-parts@1", "pdf-text@1", "bytes@1"
    parts: tuple[tuple[str, str], ...] = ()  # sorted (part name, sha256) for OOXML; () otherwise


@dataclass(frozen=True, slots=True)
class Classification:
    """The classifier's decision for one object."""

    source_id: str
    stable_id: str
    verdict: Verdict
    reason: str  # short machine-greppable reason, e.g. "quickxor-differs", "racily-clean", "canonical-equal"
    prev_path: str | None = None  # set when the object was renamed/moved (rename is reported, not churn)
    replaces_id: str | None = None  # safe-save: new FILEID at a path whose old id vanished in the same pass
    changed_parts: tuple[str, ...] = ()  # OOXML part names that differed (logged on every CHANGED)


# ---------------------------------------------------------------------------------------------------------
# Conversion
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RenderedUnit:
    """One addressable output unit of one conversion (a whole document, one sheet, the workbook index).

    ``body`` is the markdown BELOW the frontmatter; ``rendered_sha256`` (H2) = sha256(body.encode("utf-8")).
    ``file_stem`` is the unit's output name inside a ``<Name>.<ext>.d/`` directory (e.g. ``01-q3-budget``);
    it is "" for a WHOLE unit, which is written as ``<Name>.<ext>.md`` / ``<name>.md``.
    """

    unit_id: str  # "whole" | "index" | "sheet:<n>" | "summary"
    kind: UnitKind
    index: int  # 0 for whole/index
    of: int  # total number of units in this conversion
    name: str  # sheet name etc.; "" for whole
    file_stem: str
    title: str
    summary: str  # converter-derived (title, headings, used range) — never model output
    tokens_estimate: int
    body: str
    rendered_sha256: str
    sidecars: tuple[tuple[str, bytes], ...] = ()  # (relative name, bytes), e.g. CSV for giant sheets


@dataclass(frozen=True, slots=True)
class ConversionResult:
    """The result of converting one fetched source file (cached write-once by ``action_key``)."""

    status: ConversionStatus
    converter_id: str
    converter_version: str
    options_hash: str
    action_key: str
    content_sha256: str
    canonical_sha256: str
    units: tuple[RenderedUnit, ...]
    reason: str | None = None  # for non-OK statuses: human-readable cause, goes into the stub page
    from_cache: bool = False


# ---------------------------------------------------------------------------------------------------------
# Publication and reporting
# ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MirrorChange:
    """One path-level change in docs/mirror for CHANGELOG and the commit subject."""

    op: ChangeOp
    path: str  # docs-repo-relative, e.g. "mirror/finance/fy26-budget.xlsx.d/01-q3.md"
    source_id: str
    stable_id: str
    prev_path: str | None = None
    # a unit of a still-live item tombstoned (``unit-removed``): op D, but no removal from the source, so the
    # A/M/R/D counts take it as M (:func:`counted_op`, B13 round 42 C2205)
    unit_removed: bool = False


def counted_op(change: MirrorChange) -> ChangeOp:
    """The letter ``change`` counts under in a commit subject, its body, the CHANGELOG and the run record: its
    op, but M for a unit of a still-live item the run tombstoned (``unit-removed``: a recording's outage stub
    replaced by its index and windows, a sheet gone from a workbook), which removed nothing from the source
    and so is no ``d`` (B13 round 42 C2205, ruling 155)."""
    return ChangeOp.MODIFIED if change.op is ChangeOp.DELETED and change.unit_removed else change.op


@dataclass(frozen=True, slots=True)
class LintFinding:
    """One land-gate lint result; any finding with ``blocking=True`` stops the commit."""

    code: str  # e.g. "SYMLINK", "FRONTMATTER", "NONDETERMINISTIC", "SECRET", "PATH", "INDEX-BUDGET"
    path: str
    message: str
    blocking: bool = True
    # the shell command that fixes it, as agentsync built it (the hand-edited page's checkout, the unreadable
    # page's chmod), None for every other finding: the land gate's step and sync --json's ``next`` read it,
    # never a backtick span of the message, which can hold a page's name or quote page content (B13 round 49
    # C3612 with C3644, ruling 239)
    command: str | None = None


@dataclass(frozen=True, slots=True)
class SourceReport:
    """Per-source outcome of one cycle."""

    source_id: str
    kind: SourceKind
    pass_kind: PassKind | None  # None when the source was skipped (network down, paused, lock, error)
    enumeration_complete: bool
    counts: Mapping[Verdict, int] = field(default_factory=dict, hash=False)
    materialised_bytes: int = 0  # bytes downloaded (online-only files and Graph items), not local reads
    deferred: int = 0  # items left for a later run (budget or refused hydration)
    breaker_tripped: bool = False
    cursor_advanced: bool = False
    skipped_reason: str | None = None
    alarms: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    converted: int = 0  # files whose bytes were read and converted this run (pages changed or not)
    deferred_online_only: int = 0  # of ``deferred``: online-only files (a download the budget did not allow)
    absent_marked: int = 0  # of the deletion candidates: local/inbox files absent for the first time (kept)
    absent_removed: int = 0  # of the deletion candidates: files removed this pass as deleted upstream
    unreadable: int = 0  # of ``converted``: UNREADABLE stubs (encrypted, not the type its name says, ...)
    conversion_failed: int = 0  # of ``converted``: conversions that failed (the FAILED stub)
    # of ``converted``: REFUSED after a read (a label rule, a .msg whose label cannot be read; B13 round 6
    # G35). An inbox duplicate is quarantined, not refused (round 7 H49)
    refused: int = 0
    # of ``refused``: those whose stub says a label rule withheld it (a binary .msg on this Mac, read, then
    # refused on its compound-file head): named in the sync line's split, never in ``withheld_unread``, so the
    # line's withheld counts add up to the stubs that say so (B13 round 10 L33)
    withheld_read: int = 0
    # of ``refused``, never of ``withheld_read``: a label rule refused it because its label cannot be read (a
    # mail's label header that does not parse, under any label rule; any label read error under
    # refuse_unlabelled): the sync line's own clause after K, which stays the stubs that say withheld
    # (B13 round 30 C326)
    label_unreadable: int = 0
    # refused with no byte read (no converter for the name, a rule that needs no bytes, a withheld online-only
    # .msg): in the source's REFUSED count, never in ``converted`` (B13 round 7 H32); not one whose stub says
    # a label rule withheld it, which ``withheld_unread`` counts (B13 round 8 J29)
    refused_unread: int = 0
    # refused with no byte read, and its stub says a label rule withheld it (a .msg not on this Mac, or an
    # image while OCR could read it, on this Mac or not; without an engine an image is in ``refused_unread``):
    # in the source's REFUSED count, never in ``converted``, never in ``refused_unread`` (B13 round 8 J29,
    # round 9 K54; a .msg on this Mac is read, so a refused one is in ``refused``)
    withheld_unread: int = 0
    # refused with no byte read, an image whose OCR helper fails this run (``ocr.engine_state`` ``failed``:
    # its build failed, it may not be run, or it is built and does not answer ``--version``; B13 round 37
    # C1271) with no label rule on, or a recording while the media helper is ready (C1268): its page says the
    # helper is not working, never ``no converter``, and it is read again once the helper works; in the
    # source's REFUSED count, never in ``refused_unread`` (B13 round 36 C1101)
    ocr_unread: int = 0
    # of ``counts[CHANGED]``: files new this run (phase 1 counted them as created); the sync line reads
    # ``changed=N (K new)`` (B13 round 12 N39)
    new: int = 0
    # files whose converter could not start, so nothing read their bytes: never in ``converted`` or
    # ``conversion_failed``; the sync line names them apart, and the cycle reads each once its converter
    # starts (B13 round 18 V13)
    converter_waiting: int = 0
    # of ``unreadable``: files converted this run whose page the secret scan then made a ``contains a
    # credential`` stub, counted once each so the sync line and the run table agree (B13 round 29 C145)
    credential_stubbed: int = 0
    # files whose fetch raised, so nothing opened them and they have no page: each has its ``error:`` line,
    # and the sync line, the run's ``run_sources`` row (``error``) and status count them (B13 round 49 C3721)
    unopened: int = 0


SYNC_OUTPUT_END = "at the end of a sync's output"
"""Where an alarm says its WAITING ON YOU line is (``arm_local``'s empty-cloud-folder alarm); STATE.md writes
its wait legend only when an alarm it holds says so (B13 round 9 K42)."""


class CarriedLines(NamedTuple):
    """A source's alarm and error lines from the last run that selected it (``run_id``), which STATE.md shows
    under that source after a run that did not (B13 round 7 H73)."""

    run_id: int
    alarms: tuple[str, ...]
    errors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CycleReport:
    """Everything one ``run_cycle`` did; the CLI prints it and STATE.md is rendered from it."""

    run_id: int
    mode: CycleMode
    sources: tuple[SourceReport, ...]
    changes: tuple[MirrorChange, ...]
    commit_sha: str | None  # None when nothing content-changing happened (no commit by design)
    lint_findings: tuple[LintFinding, ...] = ()
    broke_stale_lock: bool = False
    auth_required: bool = False
    exit_code: int = 0
    # KISS K06, the automatic checkpoint: "advanced" | "held" | "failed"; None without session pages
    checkpoint: str | None = None
    checkpoint_detail: str = ""  # advanced: the curated sha; failed: why (the cycle itself still landed)
    checkpoint_blockers: tuple[LintFinding, ...] = ()  # held: what holds it (curate.checkpoint_blockers)
    snapshot_tag: str | None = None  # [governance] archive: the snapshot/<UTC> tag cut at the new commit
    read_again: int = 0  # files read again for what their converter has gained (the run tally's reread)
    # of those, the ones whose bytes were read for the first time (a no-converter stub made from the name, or
    # bytes that changed): also counted in their source's converted (B13 round 4 Q28)
    read_first: int = 0
    # files converted again for a [policy] or secret-rule change that forgot their hashes: the bytes their
    # pages were made from, or a stub a label rule withheld by its name that a [policy] change queued, this
    # run's or an earlier one's, possibly a first read (B13 round 20 X34, round 21 Y73); also counted in their
    # source's converted (B13 round 5 F35); of those, the ones whose pages came out the same
    rescreened: int = 0
    rescreened_unchanged: int = 0
    # of ``rescreened``, the mail the label reader's re-screen marked (``_check_label_reader``'s own record),
    # which the sync line names apart from the rule's share (B13 round 31 C505, C517, C518, C524, C544)
    rescreened_reader: int = 0
    # label-capable files a [policy] change queued that are still to be re-screened after this run: the CLI
    # holds the run's "[policy] changed" WARNING back only when none is (B13 round 16 T33)
    rescreen_left: int = 0
    # a converter whose version could not be read in this run (pandoc could not start) was asked for a file:
    # the sync's NEXT names the pandoc check by it even when no error line says so, as for a stub an older
    # build settled (B13 round 18 V57)
    converter_down: bool = False
    # failed conversions an older build had settled for good, given the bounded retries again by this run
    # (``Manifest.retry_settled_failure_rows``, once per manifest): the sync's note says why their errors come
    # back (B13 round 19 W18)
    legacy_retried: int = 0
    # of those, the ones this run made current: the sync's note says "tried again in this sync and now
    # current", the retry words only for the rest (B13 round 21 Y28), and the run record keeps the count
    # (``legacy_cleared``), so the setup report says it too (B13 round 22 Z35)
    legacy_cleared: int = 0
    # of those, the ones this run settled with no retry left (unreadable, refused, removed): "tried again in
    # this sync and is settled", never the retry words (B13 round 22 Z55); the run record keeps it as well
    # (``legacy_settled``), so the report gives them no retry words either (B13 round 22 Z35)
    legacy_settled: int = 0
    # of those, the ``no converter`` stubs a later run reads again once a converter for their type is ready
    # (the OCR engine for an image): "is refused until a converter for its type is ready", neither the
    # settled words nor the retry words, and the run record keeps it (``legacy_waiting``; B13 round 23 A63)
    legacy_waiting: int = 0
    # of ``legacy_retried``, the ones whose stored reason named a folder on this Mac (``_names_a_path``):
    # the legacy retry took them before the path re-read could; its note says so, ``path_reread`` untouched
    # (B13 round 31 C506)
    legacy_pathed: int = 0
    # stubs whose reason an older build wrote a staging or home path into, converted once more past their
    # retries in this run (``Cycle._retries``' one-shot, B13 round 29 C181): of them, the ones live now and
    # the ones still a stub, never read again; and the ones this run queued for it but did not read (another
    # source's sync, paused, out of time), which the next sync of their source reads. The sync's notes and
    # the run record say each, as the legacy counts do (B13 round 30 C362, C327). Of the still a stub
    # (``path_reread_failed``, the total), the unreadable and the refused ones, so the note says which each
    # is, the rest failed conversions (B13 round 32 C626); and the held ones, a stub the cycle made itself
    # after a conversion that worked (a path too long for the sidecar, a duplicate), which the sync line
    # counts converted, not unreadable (``path_reread_held``, B13 round 33 C754)
    path_reread: int = 0
    path_reread_current: int = 0
    path_reread_failed: int = 0
    path_reread_unreadable: int = 0
    path_reread_refused: int = 0
    path_reread_waiting: int = 0
    path_reread_held: int = 0
    # the heartbeat this account could not open (its PermissionError, with the path): the cycle stops trying
    # after the first source and logs nothing above DEBUG; the CLI says it once, an interactive sync as an
    # ``error: state:`` line, a NEXT to status and exit 1 (B13 round 23 A1, A34, A84; round 23 ruling 5)
    heartbeat_refused: PermissionError | None = None
    # the existing mirror pages a new manifest (no runs, no tree) started over, each removed as an orphan: the
    # CLI says it in one plain note, not one WARNING per page (B13 round 24 B37: the person's new start, after
    # heartbeat.json is moved aside); the ones the run writes back go unnamed, and each it did not is a
    # WARNING (B13 round 25 D40)
    new_manifest_pages: int = 0
    # of those, the ones this run did not write back: each a deletion in the commit and the CHANGELOG, and
    # the count on the CLI's note (B13 round 26 E10)
    new_manifest_removed: int = 0
    # of those, the deletion notices it removed: no new deletion, never in the commit's d count, said in their
    # own clause (B13 round 27 P116)
    new_manifest_notices: int = 0
    # of those, the pages of files a walk withheld as still settling, put back for the next pass: no deletion
    # (B13 round 27 P117)
    new_manifest_kept: int = 0
    # the new start was the background job's, said by this foreground run (B13 round 26 E74)
    new_manifest_by_job: bool = False
    # the mirror changes of earlier failed runs (the land gate blocked them, or the cycle failed) that this
    # run's commit holds, net per page and only those still uncommitted, and those runs: counted in the commit
    # subject and named in its body, never written to the CHANGELOG again, which those runs did (B13 round 47
    # C3228, ruling 212); of them, the runs that failed rather than were blocked, said apart (B13 round 48
    # C3444, ruling 222); the pages stay in ``carried``, counted once (C3445; B13 round 49 C3615 deleted the
    # never-read ``carried_failed``)
    carried: tuple[MirrorChange, ...] = ()
    carried_runs: tuple[int, ...] = ()
    carried_failed_runs: tuple[int, ...] = ()
    # the land gate held this run's commit: a cycle that failed after the gate passed carries a blocking
    # ``CYCLE`` finding too, which never reads as the gate's block (B13 round 47 C3227)
    land_gate_blocked: bool = False
    # the cycle raised, after the gate or before it: set where its ``CYCLE`` finding is appended, never
    # inferred from a blocking finding (B13 round 48 C3416, ruling 222), nor from ``commit_sha``, which names
    # a commit that landed before the raise (B13 round 49 C3614 with C3642, ruling 239)
    cycle_failed: bool = False
    # this run's commit holds a mirror/ path; the CLI's no-mirror-page note is for one that holds none (C3228)
    commit_holds_mirror: bool = False


TEAMS_MONTH_SCHEMA = "agentsync.teams-month/1"
"""``schema`` value of the per-channel-per-month JSON the Teams arm writes and the teams converter reads.

Shape (keys sorted on write, messages sorted by (created, id)):
``{"schema", "team_id", "team_name", "channel_id", "channel_name", "month": "YYYY-MM", "messages": [
{"id", "reply_to_id": str|null, "created": ISO-8601 UTC, "last_modified": ISO-8601 UTC, "from": display name,
"subject": str|null, "body_html": str, "deleted": bool, "attachments": [{"name", "content_url"}]}]}``.
"""
