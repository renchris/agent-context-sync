"""One sync cycle, in the durability order of design 4.7 (owner: integrator).

Order: fail_closed -> lock -> open manifest -> recover -> sync_sources -> per live source: scan (pending
cursor) -> classify phase 1 -> persist observations + pending cursor (one transaction) -> materialise within
budget -> H1 -> convert via cache -> H2 cutoff -> plan/write pages -> tombstones (unless breaker) -> curate
(DEPENDS, banners) -> INDEX/CHANGELOG/QUARANTINE/shards -> land-gate lints -> ONE git commit if anything
changed -> tree_sha -> promote cursors -> heartbeat -> STATE.md -> release lock.

Invariants this module keeps (tests/test_cycle.py, tests/test_e2e.py):

- A cursor is promoted only after the git commit of the cycle that staged it (or, with nothing to commit,
  after every change it covered is either published or durable pending work in the manifest).  A failed
  source, a blocking lint or any cycle-level error discards the pending cursors of this run.
- A failure in one source is recorded on that source (report + ``run_sources`` + heartbeat); other sources
  continue, and pages already written for the failed source are consistent with the manifest.
- Row verdicts after publishing are settled (UNCHANGED / TOUCHED_NOT_CHANGED / OUTPUT_UNCHANGED /
  QUARANTINED / REFUSED); a row still pending (CREATED/MAYBE_CHANGED/CHANGED/DEFERRED/ERROR) is retried.
- An item whose pages are missing or do not hash to their ``outputs`` row is always re-published (this is
  also how ``recover`` re-publishes after a crash or a moved HEAD).
"""

from __future__ import annotations

import contextlib
import dataclasses
import enum
import functools
import gc
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import socket
import sqlite3
import stat
import struct
import tempfile
import threading
import time
import unicodedata
import zlib
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from agentsync import __version__, curate, gitops, governance, lints, materialise, net, skill, tm_exclude
from agentsync import policy as content_policy
from agentsync.arm_local import (
    UNKNOWN_EMPTY,
    UNKNOWN_MISSING,
    UNKNOWN_NOTDIR,
    CallTimedOutError,
    InboxArm,
    LocalArm,
    SettleBudget,
    WalkStats,
    cloud_provider_root,
    fold_conflict_suffix,
    withheld_alarm,
)
from agentsync.classifier import (
    ClassifyContext,
    PassClassification,
    breaker_trips,
    classify_content,
    classify_output,
)
from agentsync.classifier import classify_pass as _classify_pass
from agentsync.config import (
    INBOX_ENTRY_NOT_A_FOLDER,
    INBOX_ENTRY_TIMED_OUT,
    INBOX_ENTRY_UNREAD,
    RETIRE_ADVICE,
    BreakerConfig,
    Config,
    SourceConfig,
    canonical_source_root,
    derive_source_id,
    kept_inbox_entry,
)
from agentsync.convert import (
    CONVERSION_FAILED,
    CONVERTER_UNAVAILABLE,
    NO_CONVERTER_ID,
    NO_CONVERTER_PREFIX,
    NO_CONVERTER_VERSION,
    convert_file,
    effective_options_hash,
    media,
    ocr,
    speech,
)
from agentsync.convert import _common as convert_common
from agentsync.convert import _reason as convert_reason
from agentsync.convert import recording as recording_mod
from agentsync.convert.base import Converter
from agentsync.convert.cache import ConverterCache
from agentsync.convert.canonical import canonical_hash
from agentsync.convert.image import ImageConverter
from agentsync.convert.media import MediaEngine
from agentsync.convert.ocr import OcrEngine, OcrError, OcrImage
from agentsync.convert.pieces import PieceStore
from agentsync.convert.recording import RecordingConverter, RecordingNotFinished
from agentsync.convert.registry import (
    SIDECAR_DIGEST_PREFIX,
    Registry,
    label_withheld_suffixes,
    sidecar_digest_lines,
)
from agentsync.convert.speech import SpeechEngine
from agentsync.errors import (
    AgentSyncError,
    AuthRequiredError,
    BudgetExhaustedError,
    ConfigError,
    DatalessRefusedError,
    GitError,
    GraphThrottled,
    LockHeldError,
    ProviderTimeoutError,
    PublishError,
    SidecarPathError,
)
from agentsync.frontmatter import FrontmatterError, parse_frontmatter, parse_mirror_page, split_frontmatter
from agentsync.graph.auth import MsalAuth, settings_from_config
from agentsync.graph.client import GraphClient, user_agent
from agentsync.graph.drive import DriveArm
from agentsync.graph.errors import AuthBlockedError
from agentsync.graph.mail import MailArm
from agentsync.graph.teams import TeamsArm
from agentsync.manifest import (
    ACCESS_ERRNOS,
    OPTIONS_DRIFT_VERSION,
    ItemRow,
    Manifest,
    OutputRow,
    cursor_fingerprint,
    migration_backups,
    parse_convert_options,
    redacted_path,
)
from agentsync.model import (
    PRESENT_STATES,
    ByteBudget,
    CanonicalHash,
    CarriedLines,
    ChangeOp,
    ConversionResult,
    ConversionStatus,
    CycleMode,
    CycleReport,
    FetchResult,
    LintFinding,
    MirrorChange,
    OutputStatus,
    PageStatus,
    PassKind,
    RemoteHashes,
    RowState,
    ScanResult,
    SourceArm,
    SourceItem,
    SourceKind,
    SourceReport,
    SourceState,
    Verdict,
    counted_op,
)
from agentsync.ops.launchd import rotate_logs, started_by_our_job
from agentsync.ops.lock import (
    EMPTY_BODY_HOLDER,
    STARTED_BY_LAUNCHD,
    STARTED_BY_OTHER,
    LockAcquisition,
    LockInfo,
    SingleWriterLock,
    read_heartbeat,
    write_heartbeat,
)
from agentsync.ops.lock import Stage as LockStage
from agentsync.paths import cloud_storage_roots, expand, is_under
from agentsync.policy import PolicyConfig
from agentsync.publish import (
    _CHANGELOG_HEADING,
    ARCHIVE_DIR,
    DELETED_UPSTREAM,
    STUB_RENDER,
    KeptBlock,
    PlannedPage,
    Publisher,
    SourceStatus,
    _display_path,
    _withheld_on_page,
    archive_path,
    notice_gone_why,
    read_needs_download,
    render_tombstone,
    sidecar_rel,
    source_still_exists,
    superseded_page,
)
from agentsync.publish import _one_line as _state_line  # STATE.md's bound for a quoted line
from agentsync.text import plural, run_span

log = logging.getLogger(__name__)

# The head of the reason a label rule gives a file whose label cannot be read (policy.label_decision's
# ``label-unreadable``): the sync line counts these refusals apart from K (B13 round 30 C326)
_LABEL_UNREADABLE_HEAD = f"{content_policy.REFUSED_PREFIX}sensitivity label unreadable"

_RUN_DIGITS_MAX = 18
"""The most digits an ``Agentsync-Run`` value may hold (:func:`_run_value`): inside SQLite's int64 and far
below Python's 4300-digit int() limit, which raised ValueError on a 5000-digit value (B13 round 45 C2920)."""
_RUN_TRAILER_FORMAT = "--format=%(trailers:key=Agentsync-Run,valueonly,unfold)"
"""git's own trailer extraction, the one reader of a run number in a commit message for all three readers
(``trailer.separators`` is pinned to ``:`` in ``gitops._SAFE_CONFIG``, so an operator's setting cannot hide
agentsync's own trailers; B13 round 45 C2920). ``unfold`` joins a folded value onto one line, so
:func:`_run_values` reads each value whole: ``7`` folded over `` 500`` is ``7 500``, no run, never 500 (B13
round 46 C3090)."""


def _run_value(value: str) -> int | None:
    """A run number from one trailer value: ASCII digits only (an Arabic-Indic digit is no run agentsync
    wrote), at most :data:`_RUN_DIGITS_MAX` of them; None otherwise (B13 round 45 C2920)."""
    if value.isascii() and value.isdigit() and len(value) <= _RUN_DIGITS_MAX:
        return int(value)
    return None


def _run_values(out: str) -> list[int]:
    """Every valid run number in ``git log``'s trailer extraction output (:func:`_run_value`), one value per
    LF-ended line, each read whole: splitting on any whitespace took ``750`` from ``invalid 750`` and ``500``
    from a folded value (B13 round 46 C3090). Only blanks and tabs around a value are dropped."""
    return [run for line in out.split("\n") if (run := _run_value(line.strip(" \t"))) is not None]


_SETTLED_PUBLISHED = Verdict.UNCHANGED  # a published row is in sync; CHANGED would be pending work again
_PRESENT = PRESENT_STATES
_NEVER_TRIPS = BreakerConfig(fraction=1.0, floor=10**12, hold_days=0)
_WORK_BATCH = 256  # work-queue rows per manifest transaction (one commit + fsync per batch)
_LABEL_CAPABLE = (*content_policy.OOXML_SUFFIXES, ".pdf", ".eml", ".msg", *ImageConverter.extensions)
"""Names whose content can carry a sensitivity label: re-screened when the effective [policy] changes. An
image's label cannot be read, so under a label rule an image is not converted at all (``Registry.default``);
the re-screen is what turns an image page published before the rule into the ``no converter`` stub. The same
holds for a binary ``.msg``, whose label nothing here reads either; a ``.msg`` that holds MIME text is
screened as an ``.eml`` (msg-mime, B13 round 4 Q78)."""
_OCR_BUDGET_S = 180.0
"""The seconds of on-device OCR one cycle may use before it starts no more: the images still waiting are
deferred like files past ``max_files``, so a folder of thousands of screenshots is read over many cycles and
never holds one cycle (or the installer's first sync) for an hour. The read that passes the budget finishes;
a page takes about 2 to 6 s, a 49-megapixel one about 26 s (``convert/ocr.py``). A document does not wait:
past the budget it is converted without OCR (``_Cycle._converting``)."""
_NO_CONVERTERS = Registry([])
_PAGE_CAP_MARK = "over the OCR page limit"
_PICTURE_CAP_MARK = "past the OCR picture limit"
"""What a converter's summary or stub reason says, in fixed wording, when a count limit of OCR left pages
or pictures of a document unread (``convert/pdf.py``, ``convert/image.py``).  The run record counts the
conversions that say so (``_Cycle._tally_ocr``)."""
_ocr_clock = time.monotonic
_OCR_CANARY = ".agentsync-ocr-canary.png"
"""The name, in the folder a read ran in, of the blank image the helper is handed after a read that failed
(``_CycleOcr``): it tells a file that sinks the helper from a helper that fails on everything."""
_OCR_CANARY_S = 30.0
_OCR_DOWN = (
    "on-device OCR stopped working in this sync (the helper fails on a blank image); files are converted "
    f"without it and read again once it works: run {skill.INSTALL_SH} again"
)
_REREAD_META = "reread:"
"""``reread:<source_id>``, for a local or inbox source: what the cycle looked for among the source's pages
and how far it got.  A JSON list of at most two records ``{"done": bool, "for": <sha256>, "tried": [<stable
id>, ...]}``: the one the last cycle wrote, then the last one written for another ``for``.  A record can
also hold ``"failed": {<stable id>: <count>}`` and ``"reading": <stable id>``.

``for`` is ``_Cycle._capabilities``: this build (``_build_digest``), the suffixes that have a converter,
the OCR engine's identity, each converter's ``outdated_key`` and the installed version of each converter
library (``_CONVERTER_DISTS``; §16.45 R100).  ``failed``: the files whose re-read
failed, with the number of cycles it failed in.  ``tried``: those it failed in ``_REREAD_ATTEMPTS`` cycles;
they are not read again for the same ``for``, and the second record keeps that true when an engine goes and
comes back.  ``reading``: the file being read when the record was stored, cleared when its read ends; a
cycle that finds one was killed in that read, and counts it as a failed one.  ``done`` counts in the first
record only: no file on this Mac was left to read again, so no cycle looks until one leaves such a file."""
_ZERO_BYTES_META = "zero-bytes-v1:"
"""``zero-bytes-v1:<source_id>``, a local or inbox source's one-shot zero-byte re-read token: set once
``_Cycle._reread_zero_byte_stubs`` has looked at every row it names, so each such row is read once and never
again (B13 round 42 C2219, ruling 155's one amendment of ruling 132 for C930's settled rows).  Until then,
``zero-bytes-v1:<source_id>:<stable_id>`` marks each row it probed, whatever the answer, and the token, once
set, takes those marks away (B13 round 43 C2512, ruling 166)."""


_FAMILY_PARSE_META = "family-parse-v1:"
"""``family-parse-v1:<source_id>``, a local or inbox source's one-shot family re-read token: set once
``_Cycle._reread_family_stubs`` has read every Office row of the source settled with a family mismatch, so
each is read once under the ``family_parse`` key and never again (B13 round 45 C2925, ruling 196; modeled on
:data:`_ZERO_BYTES_META`).  Until then ``family-parse-v1:<source_id>:<stable_id>`` marks each row it read,
whatever the answer, set only once the row's fetch returned (a failed fetch leaves it unmarked, as a dataless
row is; B13 round 46 C3107 with C3097, ruling 202), and the token, once set, takes those marks away."""


def _zero_byte_mismatches() -> frozenset[str]:
    """The converters' own type-mismatch answers an older build gave a file of no bytes (before C930, C1050,
    C1647 and C2001 said ``empty`` for it): a zero-byte row settled with one of these is read once more
    (``_reread_zero_byte_stubs``).  A label refusal, ``refused:``, ``no converter``, a withheld,
    hydration-refused or path-length stub is never one: their answer is the same however often the file is
    read.  Imported here, not at the top: msg loads ``convert.pandoc``, which doctor defers (round 23 A67)."""
    from agentsync.convert import image as image_mod  # noqa: PLC0415 - doctor defers convert.pandoc, msg's
    from agentsync.convert import msg as msg_mod  # noqa: PLC0415
    from agentsync.convert import vtt as vtt_mod  # noqa: PLC0415

    return frozenset(
        {
            content_policy.NOT_OOXML_REASON,
            msg_mod.NOT_MSG_REASON,
            image_mod._NOT_RASTER,
            vtt_mod._NOT_VTT,
            recording_mod._NOT_RECORDING,
        }
    )


def _zero_byte_mark(row: ItemRow) -> str:
    """The meta key that marks ``row`` probed by the zero-byte re-read (:data:`_ZERO_BYTES_META`, C2512)."""
    return f"{_ZERO_BYTES_META}{row.source_id}:{row.stable_id}"


_REREAD_BATCH = 20  # files asked for at a time, and read between two lock beats
_CONVERTER_DISTS = ("olefile", "openpyxl", "pdfminer.six", "pypandoc_binary", "pypdfium2", "python-pptx")
"""The distributions the converters read files with (pyproject.toml's dependencies) except lxml; their
installed versions are in ``_Cycle._capabilities``.  lxml is left out on purpose: ``content_types_tree`` and
pptx's ``_decoded_deck_types`` parse ``[Content_Types].xml`` with it, but it arrives with python-pptx, and
adding it would move the capabilities digest and open every source's re-read (B13 round 43 C2454; CONTRACTS
§16.45 R100; round 44 C2655).  A library upgrade (a reinstall of the uv tool environment with no
agentsync change; ``uv sync`` never reaches that environment) may read a file the old one failed on, so it
opens the re-read as a new build does.  Distribution versions only: a
converter's ``version()`` also carries the OCR identity and an import failure's word, which change from
run to run."""
_REREAD_ATTEMPTS = 2
"""The cycles in which one file's re-read may fail before the file is given up for what this install has.
One would make every passing fault final (a full disk, pandoc timing out under load); none would read a
file that cannot be converted in every cycle for ever."""
_CONVERT_RETRIES = 2
"""The later cycles in which a file whose conversion failed is converted again from the same bytes (B13 round
17 U3): a pandoc that timed out under load converts it the next time, and a converter that always fails on one
file stops being run on it. A failure whose converter could not start (``CONVERTER_UNAVAILABLE``) is not
counted: the file waits, its error and stub as they are, until the converter starts."""
_UNAVAILABLE = "unavailable"
"""The converter version ``convert_file`` gives a conversion whose converter could not start
(``CONVERTER_UNAVAILABLE``)."""
_RETRY_META = "convert-retry:"
"""``convert-retry:<source_id>``: a JSON object ``{stable_id: [canonical sha256, retries]}`` of the source's
files whose conversion failed and was tried again from those bytes (``_CONVERT_RETRIES``). New bytes count
from zero; a file that converts leaves it."""
_RESCREEN_STUBS_META = "rescreen-stubs"
"""A JSON object ``{source_id: [stable_id, ...]}`` of the stubs a label rule withheld by their name that a
[policy] change queued for a re-screen (``mark_for_rescreen``'s withheld arm) and no sync has converted yet,
so the sync that converts one, the one that queued it or a later one, counts it as re-screened (B13 round 21
Y73). A conversion takes it out; each cycle's first read drops one that waits no more (converted, settled
without a read, deleted, its source gone)."""
_RETRY_LEGACY_META = "convert-retry-legacy:done"
"""Set once the failed-conversion stubs a build before the retry settled were given the ERROR verdict again
(``Manifest.retry_settled_failure_rows``, B13 round 18 V65), so each gets the same bounded retries once."""
_PATH_REREAD_META = "convert-path-reread:done"
"""Set once the failed-conversion stubs whose reason an older build wrote a staging or home path into, and
whose retries it used up, were given the ERROR verdict again (``_Cycle._queue_path_stubs``, B13 round 29
C181), so the next fetch reaches ``_Cycle._retries``' one-shot re-read: a settled stub is never fetched."""
_UNAVAILABLE_FOLD_META = "convert-unavailable-fold:done"
"""Set once the stubs of a converter that could not start, whose stored reason an older build wrote the home
folder into, had it folded to ``~`` in place, row and page (``_Cycle._fold_unavailable_reasons``, B13 round 30
C361): such a stub is never converted while its converter cannot start, and its waiting line never rewrites
it."""
_ESCAPED_FOLD_META = "convert-escaped-fold:done"
"""Set once the failed conversions' stubs whose stored reason a round 29 build wrote an escaped spelling of
the staging folder or home folder into had it folded in place, row and page (``_Cycle._fold_escaped_reasons``,
B13 round 31 C546): its one-shot re-read was used, so no conversion wrote the reason again."""
_PATH_FOLD_V2_META = "convert-path-fold-v2:done"
"""Set once the failed conversions' stubs whose stored reason an older build cut inside the login (8 to
11 characters into a staging folder under the home folder, below the old floor of 12), or whose page's reason
still names the staging or home folder, had it folded in place, row and page (``_Cycle._fold_pathed_reasons``,
B13 round 32 C660): on a Mac whose re-read and escaped-fold keys were already written, nothing else reads
them."""
LAND_GATE_BLOCK_META = "land_gate_block"
"""A JSON object ``{"run", "count", "code", "path", "message", "command", "findings", "fixable"}``: the last
run the land gate blocked, its blocking count, its first blocking finding in the report's order and every one
of them, bounded (:class:`LandGateBlock`; B13 round 49 C3643, C3612 and C3713, ruling 239; a row an older
build wrote has only the first). Written by the cycle the gate blocks; deleted the moment a later cycle's gate
passes or is skipped on a clean tree, even if its commit or a later step then raises. A cycle that raises
before its gate leaves it as it is, and STATE.md then shows its findings under ``## Land gate block (run N)``
(B13 round 49 C3640). Status's ``last_run.land_gate`` check FAILs while it stands (B13 round 48 C3531 with
C3457, ruling 223)."""


CYCLE_FAILURE_META = "cycle_failure"
"""A JSON object ``{"run", "message"}``: the last run whose cycle raised with no commit landed, and its CYCLE
finding's message (:class:`CycleFailure`; B13 round 49 C3671, ruling 239). Written where that run's CYCLE
finding is; deleted by every later run that reaches its land gate's decision, blocked, passed, or skipped on a
clean tree, so a healthy sync that commits nothing clears it too, never only a commit (a failure with 0
changes leaves a clean tree, _sync/STATE.md being gitignored); a raise after that decision writes it again
only when no commit landed. Status's ``last_run.cycle`` check FAILs while it stands: status after a failed
sync exited 0 with the loop's step."""


@dataclass(frozen=True, slots=True)
class CycleFailure:
    """A run's cycle failure as :data:`CYCLE_FAILURE_META` keeps it: the run and its CYCLE finding's message
    (B13 round 49 C3671, ruling 239)."""

    run: int
    message: str

    def to_meta(self) -> str:
        """The meta value: one JSON object."""
        return json.dumps({"run": self.run, "message": self.message}, sort_keys=True)

    @classmethod
    def from_meta(cls, raw: str | None) -> CycleFailure | None:
        """The failure a meta value keeps, None for no value or one that is not such an object."""
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        run, message = data.get("run"), data.get("message")
        if not (isinstance(run, int) and not isinstance(run, bool) and isinstance(message, str) and message):
            return None
        return cls(run, message)


@dataclass(frozen=True, slots=True)
class LandGateBlock:
    """The land gate's block of a run's commit, as :data:`LAND_GATE_BLOCK_META` keeps it: the run, how many
    findings blocked it and the first of them in the report's order, the one the sync's NEXT names (B13 round
    48 C3531, ruling 223; round 49 C3643, ruling 239)."""

    run: int
    count: int
    code: str
    path: str
    message: str
    command: str | None = None  # the finding's own fix command (B13 round 49 C3612 with C3644, ruling 239)
    # every blocking finding but a CYCLE one, the first LAND_GATE_KEPT in the report's order, each message one
    # line of at most publish's reason bound as STATE.md quotes it; () in a row an older build wrote (C3713)
    findings: tuple[LintFinding, ...] = ()
    fixable: bool | None = None  # every blocking finding had a command; None in an older row (C3713)

    def finding(self) -> LintFinding:
        """The first blocking finding, as the cycle had it."""
        return LintFinding(self.code, self.path, self.message, command=self.command)

    def named(self) -> tuple[LintFinding, ...]:
        """The findings the step names: the kept list, else the first finding alone (an older row)."""
        return self.findings if len(self.findings) > 1 else (self.finding(),)

    @classmethod
    def of(cls, run: int, findings: Sequence[LintFinding]) -> LandGateBlock:
        """The block of ``run`` from its findings in the report's order: the count of blocking ones, the
        first of them, and the gate's (every blocking one but a CYCLE one), bounded (B13 round 49 C3713)."""
        blocking = [f for f in findings if f.blocking]
        gate = [f for f in blocking if f.code != "CYCLE"] or blocking
        first = blocking[0]
        kept = tuple(
            LintFinding(f.code, f.path, _state_line(f.message), command=f.command)
            for f in gate[:LAND_GATE_KEPT]
        )
        fixable = all(f.command is not None for f in gate)
        return cls(run, len(blocking), first.code, first.path, first.message, first.command, kept, fixable)

    def to_meta(self) -> str:
        """The meta value: one JSON object."""
        return json.dumps(
            {
                "run": self.run,
                "count": self.count,
                "code": self.code,
                "path": self.path,
                "message": self.message,
                "command": self.command,
                "findings": [
                    {"code": f.code, "path": f.path, "message": f.message, "command": f.command}
                    for f in self.findings
                ],
                "fixable": self.fixable,
            },
            sort_keys=True,
        )

    @classmethod
    def from_meta(cls, raw: str | None) -> LandGateBlock | None:
        """The block a meta value keeps, None for no value or one that is not such an object."""
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        run, count = data.get("run"), data.get("count")
        texts = [data.get(k) for k in ("code", "path", "message")]
        if not (isinstance(run, int) and isinstance(count, int) and count > 0):
            return None
        if not all(isinstance(t, str) for t in texts):
            return None
        code, path, message = (str(t) for t in texts)
        command = data.get("command")  # absent from a row an older build wrote: no command, as it had none
        fixable = data.get("fixable")
        return cls(
            run,
            count,
            code,
            path,
            message,
            command if isinstance(command, str) else None,
            _kept_findings(data.get("findings")),
            fixable if isinstance(fixable, bool) else None,
        )


LAND_GATE_KEPT = 20
"""How many of a blocked run's findings :class:`LandGateBlock` keeps: as many as the step names
(``loop.LAND_GATE_SHOWN``; B13 round 49 C3713, ruling 239)."""


def _kept_findings(raw: object) -> tuple[LintFinding, ...]:
    """A meta row's ``findings`` list, () for none or one that is not such a list (an older row has none)."""
    if not isinstance(raw, list):
        return ()
    out: list[LintFinding] = []
    for item in raw[:LAND_GATE_KEPT]:
        if not isinstance(item, dict):
            return ()
        code, path, message, command = (item.get(k) for k in ("code", "path", "message", "command"))
        if not (isinstance(code, str) and isinstance(path, str) and isinstance(message, str)):
            return ()
        out.append(LintFinding(code, path, message, command=command if isinstance(command, str) else None))
    return tuple(out)


_REREAD_STREAK = 3
"""Re-reads that failed in a row, after which a cycle starts no more: what fails three files running is
more likely the Mac than the files, and each of them has used one of its attempts."""
_REREAD_BUDGET_S = 120.0
"""The seconds one cycle may spend reading files again before it starts no more (the read that passes it
finishes).  The rest wait for later cycles.  Reading again also stops once the cycle's OCR time is used up
(``_OCR_BUDGET_S``): past it a file would be converted without OCR, which is what it was read again for."""
_reread_clock = time.monotonic
_recording_clock = time.monotonic  # the staging of a recording, charged to the recording allowance
_POLICY_META = "policy_fingerprint"
_STUB_RENDER_META = "stub_render"
"""The ``publish.STUB_RENDER`` the stub pages were last re-rendered for (``Cycle._rerender_stubs``)."""
_SCOPE_CHANGE_META = "scope_change:"
_SCOPE_CHANGE_REASON = "retired:scope-change"
_SCOPE_ROOT_META = "scope_root:"
"""``scope_root:<source_id>`` holds ``<run>:<path>`` for a local or inbox source: the first run under the
``path`` it has now (0: the path it had when this was first recorded)."""
_RESCREEN_META = "policy_rescreen_pending"
_LABEL_READER_META = "label_reader_revision"
"""The ``content_policy.LABEL_READER_REVISION`` the mail rows were last screened under (``_Cycle.
_check_label_reader``, B13 round 30 C404, C360): none stored is an older build's manifest."""
_MAIL_SUFFIXES = (".eml", ".msg")
_READER_RESCREEN = "label-reader:"
"""How ``_RESCREEN_META`` begins when a label reader's revision, not [policy], queued the re-screen, so
STATE.md's line does not say [policy] changed (B13 round 30 C404)."""
_RESCREEN_READER_META = "rescreen-reader"
"""A JSON object ``{source_id: [stable_id, ...]}`` of the mail the label reader's re-screen marked
(``_Cycle._check_label_reader``) and no sync has converted yet, kept while no [policy] re-screen is pending
(a [policy] re-screen clears it), so the sync that converts one, the one that queued it or a later one,
counts it in ``rescreened_reader``, never as a file converted again from the same bytes (B13 round 31 C505,
C517, C518, C524, C544). Each cycle's first read drops one that waits no more."""
_SECRET_RULES_META = "secret_rules"
"""Manifest meta: the JSON ``lints.secret_rules_identity()`` of the last secret-scan re-screen.  When the
identity this run has differs, the ``contains a credential`` stubs on this Mac are converted and scanned
again, and every published page is scanned again (``_Cycle._check_secret_rules``)."""
_SECRET_RESCAN_META = "secret_rescan_pending"
"""Manifest meta: "1" from the run that found the secret-scan rules moved until a run has scanned every
published page again (a run that fails before its secret scan leaves it set)."""
NEW_START_UNSAID_META = "new_manifest_unsaid"
"""Manifest meta key: the person's new start the LaunchAgent's poll ran first, ``{"pages": N, "orphans":
[rel, ...], "notices": [rel, ...]}``, whose note and WARNINGs reached only the poll log; the next foreground
sync says them once and clears it, and status counts it read-only (B13 round 26 E74). ``notices`` holds the
deletion notices it removed, said apart (B13 round 27 P116)."""
_NEW_START_KEPT_META = "new_start_kept:"
"""Manifest meta ``new_start_kept:<source id>``: a JSON list of the mirror pages a new start's reset removed
and put back from HEAD, each the page of a file the source's walk withheld as still settling; the source's
next complete pass removes any no row owns then, counted as a deletion, and clears it (B13 round 27 P117)."""
_SECRET_WAITING_META = "secret_rescreen_waiting"
"""Manifest meta: a JSON list of ``[source_id, stable_id]``, the credential stubs that were online-only when
the rules moved; each is marked for the re-screen once it is on this Mac again."""
_SECRET_ONCE_META = "secret_once_credential"
"""Manifest meta: a JSON list of ``[source_id, stable_id]``, the files that were a ``contains a credential``
stub at some time.  Each later conversion of one is screened before it is written, by the builtin patterns
too (``_Cycle._still_credential``), whatever its row says by then."""
_CHECKPOINT_PENDING_META = "checkpoint_pending"  # KISS K06: the HEAD a held or failed checkpoint retries
_SEED_PAGE_NAMES = frozenset({"CLAUDE.md", "INDEX.md"})  # under topics/: scaffold files, never curated pages
_EMPTY_DIRS_META = "empty_cloud_dirs:"
"""Manifest meta ``empty_cloud_dirs:<source id>``: the zero-child cloud folders the source's last walk found,
a JSON list of paths relative to its root ("" when it found none, or could not walk). ``loop.next_step``
names them from here, so status and STATE.md never walk a source to explain why its listing is incomplete."""
_ROOT_UNLISTED_META = "root_unlisted:"
"""Manifest meta ``root_unlisted:<source id>``: "1" when the source's last walk could not list its root
folder or found it empty (the root its only unknown folder, or no walk at all: missing, unreadable, not a
folder), else "". ``loop.next_step`` then gives the source a wait with no exclude, since a root cannot be
excluded (b13 R102/R103 review)."""
_UNLISTED_DIRS_META = "unlisted_dirs:"
"""Manifest meta ``unlisted_dirs:<source id>``: the folders below the root the source's last walk could not
list for a cause other than an empty cloud folder (no access, a provider error), a JSON list of paths relative
to its root ("" when there were none). ``loop.next_step`` gives a source whose walk also stored empty cloud
folders the could-not-be-listed wait beside theirs, on the first sync, not after exclude-empty and another
(B13 round 10 L68)."""
_UNLISTED_KINDS_META = "unlisted_kinds:"
"""Manifest meta ``unlisted_kinds:<source id>``: the folders the source's last walk could not list, each with
its kind ("." for the root), for a cause other than an empty cloud folder, except the root, whose
``UNKNOWN_EMPTY`` is stored too (B13 round 36 C1004; round 37 C1264): an empty folder below it is in
empty_cloud_dirs instead. The kinds: ``arm_local.UNKNOWN_PRIVACY`` for EPERM, ``UNKNOWN_MODE`` for EACCES,
``UNKNOWN_OTHER``, ``UNKNOWN_MISSING`` for a root that does not exist (B13 round 14 Q34), and
``UNKNOWN_EMPTY`` for "." alone; a JSON object ("" when there were none). ``loop.next_step`` words the fix of
a could-not-be-listed wait by it; a folder it does not hold (state from before B13 round 11 M42) keeps the
generic words."""
_ROOT_MISSING_STATE_META = "root_missing_state:"
"""Manifest meta ``root_missing_state:<source id>``: for a root the source's last walk found missing under
~/Library/CloudStorage, what its provider folder said of the app's sign-in then (``doctor.provider_state``:
``signed-in``, ``other-account``, ``library`` or ``signed-out``), read during the walk within the listing's
time bound; "" otherwise. ``loop._missing_root_wait`` words the wait's cause from it, so status reads no
folder (round 13 O47). Its own key, never a suffix on ``unlisted_kinds``' "missing", which every reader, an
older installed build's too, compares whole (B13 round 15 S3)."""
VANISHED_FIX = (
    "put the [[source]] block back with "
    + RETIRE_ADVICE.replace(" (", ", which means ", 1).removesuffix(")")
    + ", or restore it"
)
"""Doctor's fix for a source still mirrored whose [[source]] block is gone (B13 round 15 S7): the sync's
refusal advice, :data:`config.RETIRE_ADVICE` word for word (round 5 F97), with its bracket turned into a
clause, since a FAIL line puts its fix in one parenthesis. It starts "put the [[source]] block back ", which
``doctor.PERSONS_FIX_RE`` and install.sh's ``persons_fails`` read as the person's fix."""


VANISHED_WORDS = "mirrored but no longer in sources.toml"
"""The words of :func:`vanished_detail` after the ids, which the setup report reads in step 2's refusal."""
VANISHED_ADVICE = f"retirement is explicit: put the [[source]] block back with {RETIRE_ADVICE}, or restore it"
"""The tail of the cycle's vanished-source refusal (:meth:`Cycle._refuse_vanished_sources`), which the setup
report's Configuration line gives too (B13 round 16 T87)."""


def vanished_from(configured: Iterable[str], counts: Mapping[str, int]) -> dict[str, int]:
    """The ids of ``counts`` (source id -> present file rows, ``Manifest.present_counts``) with rows and not
    in ``configured``: :func:`vanished_sources`'s rule, which the setup report runs on its own read-only
    connection (B13 round 16 T52, T87)."""
    ids = set(configured)
    return {sid: n for sid, n in counts.items() if sid not in ids and n}


def vanished_sources(config: Config, manifest: Manifest) -> dict[str, int]:
    """Sources the manifest still mirrors (present file rows) whose [[source]] block is gone from
    sources.toml, with their file counts: the cycle refuses the config for them (exit 78), and doctor's
    ``config.vanished_sources`` check reports them, so status does not call such a config clean (B13 round
    15 S7). A block set to ``state = "retired"`` is still configured (``config.sources``, never
    ``live_sources()``): its retiring sync is the one that tombstones the pages."""
    return vanished_from((s.id for s in config.sources), manifest.present_counts())


def vanished_add_backs(
    config: Config, scope_root: Callable[[str], str | None], vanished: Iterable[str]
) -> list[Path]:
    """The folders that ``add-source`` adds back under a vanished id, in id order: the root recorded in the
    manifest's meta ``scope_root:<id>`` (``scope_root``, a manifest's ``get_meta`` or the setup report's
    read-only read of it) when it is a folder here and the id add-source derives for it is that id,
    install.sh's ``vanished_folders`` rule ("a name alone never matches"). A custom id, or a root that is
    gone, has none: re-adding it would mirror the folder twice under a new id and leave the refusal (B13
    round 17 U9, U25, U46). Nor does a folder another source has now (an id renamed in sources.toml):
    add-source would only say it is configured already. A root this process may not read is skipped, never
    an error that would drop the FAIL itself (review). Doctor's fix, the sync's refusal and the setup
    report's loads line all name these (B13 round 18 V7)."""
    configured = {s.id for s in config.sources}
    taken = {canonical_source_root(expand(s.path)) for s in config.sources if s.path is not None}
    inbox = canonical_source_root(expand(config.docs_repo).parent / "inbox")  # every init adds it back
    out: list[Path] = []
    for sid in sorted(vanished):
        raw = (scope_root(f"scope_root:{sid}") or "").partition(":")[2]
        if not raw:
            continue
        try:
            root = canonical_source_root(Path(raw))
            if root == inbox or root in taken or str(root) != raw or not root.is_dir():
                continue
        except OSError:  # 3.11's is_dir raises EACCES and EPERM
            continue
        if derive_source_id(root, configured) == sid:
            out.append(root)
    return out


def _shown_arg(value: str) -> str:
    r"""``value`` as install.sh's ``shown_arg`` shows a folder in its NEXT lines: in double quotes, with
    ``\``, ``"``, ``$`` and a backquote escaped; one holding ``!`` or a character that does not print is
    single-quoted instead (``shown_arg`` falls back to ``printf %q`` there), which a shell reads the same."""
    if "!" in value or not value.isprintable():
        return shlex.quote(value)
    for ch in ("\\", '"', "$", "`"):
        value = value.replace(ch, "\\" + ch)
    return f'"{value}"'


def vanished_add_back_tail(roots: Sequence[Path], *, every: bool) -> str:
    """What follows :data:`VANISHED_FIX` or :data:`VANISHED_ADVICE` for the folders
    :func:`vanished_add_backs` found: ``; or add its folder again, under the same id: <command>``, or "" for
    none. ``every``: every vanished source has one. Under install.sh (``AGENTSYNC_NO_NEXT_HINT=1``, which it
    exports for every agentsync call) the command is install.sh's own ``--source-local``, as step 1's NEXT
    names it, so the step's NEXT and the [FAIL] line beside it agree; elsewhere the CLI's own verb by its full
    path, the operator's re-add (B13 round 17 U9, U25, U46; round 18 V7, V8); both quote the folder as
    :func:`_shown_arg` does."""
    if not roots:
        return ""
    if os.environ.get("AGENTSYNC_NO_NEXT_HINT", "").strip() == "1":  # loop.NO_NEXT_HINT_ENV
        cmds = f"{skill.INSTALL_SH} " + " ".join(f"--source-local {_shown_arg(str(r))}" for r in roots)
    else:
        # a concrete folder, double-quoted by _shown_arg (its \ " $ ` escaped): a ' in a name stays whole,
        # where shlex.quote's '"'"' pieces left it to no redaction in the setup report (V7's review); the
        # loop's placeholder is single-quoted with its fill-in rule (B13 round 49 C3722)
        cmds = ", then ".join(f"{skill.AGENTSYNC_BIN} add-source {_shown_arg(str(r))}" for r in roots)
    if every:
        what = "its folder" if len(roots) == 1 else "their folders"
    else:
        what = "the folder still here" if len(roots) == 1 else "the folders still here"
    return f"; or add {what} again, under the same id: {cmds}"


def vanished_detail(vanished: Mapping[str, int]) -> str:
    """What :func:`vanished_sources` found, noun and verb by the count (``source 'a' (3 files) is ...``)."""
    names = ", ".join(f"{sid!r} ({plural(n, 'file')})" for sid, n in sorted(vanished.items()))
    one = len(vanished) == 1
    return f"{'source' if one else 'sources'} {names} {'is' if one else 'are'} {VANISHED_WORDS}"


_SENTINEL_MISSING_META = "sentinel_missing:"
"""Manifest meta ``sentinel_missing:<source id>``: the sentinel the source's last walk looked for and did not
find, as sources.toml set it then ("" when it found it, or none was set). ``loop.next_step`` gives the source
its sentinel wait by it while sources.toml still sets that sentinel, and says sync again once it is removed or
changed (B13 round 12 N51: keyed on today's config, removing the sentinel turned the wait into a false
could-not-be-listed one)."""
HYDRATION_REFUSED = "hydration-refused"
"""``state_reason`` of a live/dataless row whose download the OS refused (EDEADLK) on its last attempt: a
later sync's budget never clears it, so ``loop`` makes it an operator wait. Cleared when the row is next
processed."""
RECORDING_WAITS = "recording-waits"
"""``state_reason`` of a local recording the recording pass has not finished reading: it waits for a
background sync or ``agentsync materialise <file>`` (spec S0 rule 6, ruling 4).  ``loop`` counts it in a
bucket of its own with the minutes read so far; it is never rule 3.  Cleared when its page is published."""
RECORDING_PROGRESS_META = "recording_progress:"
"""Manifest meta ``recording_progress:<source id>:<stable id>``: ``"<done_ms> <total_ms>"`` of a recording
that waits with part of it read (``RecordingNotFinished``), ``""`` once it is published or given up.  ``loop``
reads it for the "N of M minutes" note without running anything."""
_RECORDING_BUDGET_S = 180.0
"""The seconds of recording work one background cycle may spend (spec S0 rule 5): pieces of one recording at a
time, the piece in flight finishing.  Kept apart from the cycle's OCR time (``_OCR_BUDGET_S``), so the images
beside a recording keep theirs; recordings are read after every source, so nothing waits behind them."""

_CONVERT_OPTIONS_META = "convert_options"
"""Manifest meta ``convert_options``: ``"<fingerprint of [convert]> <run id>"``, the run in which the section
last changed (``_Cycle._drift_since``, B13 round 41 C2021)."""
_CONVERT_EDIT_HASHES_META = "convert_options_hashes"
"""Manifest meta ``convert_options_hashes``: JSON ``{"run": <run id>, "hashes": {"<converter id>\\t<suffix>":
[<options hash>, ...]}}``, the options hashes each converter gave in the run ``[convert]`` last changed in,
stored with it (``_Cycle._drift_since``). A page carrying one of them was converted under the edited options,
so a later BANNER_VERSION or SIDECAR_DIGEST_VERSION bump, which moves today's hashes and no option, makes no
page an options-drift target (B13 round 42 C2270, ruling 154). An older build ignores the key."""


def _convert_fingerprint(config: Config) -> str:
    """A digest of the ``[convert]`` values a converter hashes into its options (every field but the ``ocr``
    and ``recordings`` switches): an edit of ``max_page_bytes`` moves it (B13 round 41 C2021)."""
    values = {
        k: str(v) for k, v in dataclasses.asdict(config.convert).items() if k not in ("ocr", "recordings")
    }
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode("utf-8")).hexdigest()[:16]


RECORDING_OCR_DOWN_META = "recording_ocr_down:"
"""Manifest meta ``recording_ocr_down:<source id>:<stable id>``: ``"1"`` while the recording's refused stub
is the OCR-down page (``publish.OCR_DOWN_RECORDING_REASON``, given while the OCR helper fails and the media
helper is ready), ``""`` once a stub without those words replaces it.  ``loop._unpublished`` counts a REFUSED
recording row with it among the waiting recordings, never by its ``no converter`` reason alone, which a Mac
with no media helper gives too (B13 round 41 C2039 with C2007, ruling 144)."""

_RECORDING_META = "recording:"
"""``recording:<source_id>``: what the recording pass knows of the source's recordings across cycles.  A JSON
object of ``reading`` (the stable id being read when it was stored, cleared when the read ends: a cycle
that finds one was killed in that read, and counts it as a failed one), ``failed`` ({stable id: the cycles a
read of it was killed, timed out or failed in at one piece}), ``failed_at`` ({stable id: the media time read
before that piece, ms}), ``started`` ({stable id: the run that stored its first piece}, which orders the
recordings that have pieces), ``staged`` ({stable id: the canonical hash its unfinished read was staged
under, committed before the read, so its pieces are found when the row holds no hash or another one}) and
``fetch`` ({stable id: [failed downloads, the stat they failed at]})."""
_NEW_BYTES = frozenset({Verdict.CREATED, Verdict.CHANGED, Verdict.MAYBE_CHANGED})
"""The verdicts of a row whose bytes may not be the ones its pages were made from."""
_RECORDING_STOPPED = (
    "reading this recording stopped or failed in two syncs; run "
    f"{skill.AGENTSYNC_BIN} materialise on it from a terminal to read it"
)
"""The stub of a recording whose read was killed, timed out or failed in two cycles (spec O13).  Fixed
wording: it names no file.  Its stored pieces are kept, so ``agentsync materialise PATH`` resumes from
them."""
_RECORDING_STOPPED_OLD = (
    "reading this recording stopped or failed in two syncs; run agentsync materialise on it from a terminal "
    "to read it"
)
""":data:`_RECORDING_STOPPED` before it named the binary by its full path (B13 round 5 F95): the quarantine
reason a row stored then, still read as a stopped recording."""
_RECORDING_STOPPED_REASONS = (_RECORDING_STOPPED, _RECORDING_STOPPED_OLD)
_MEDIA_DOWN = (
    "the media helper stopped working in this sync (it does not answer --version); recordings wait and are "
    f"read once it works: run {skill.INSTALL_SH} again"
)
_RECORDING_FETCHES = 1
"""Recordings downloaded per cycle (spec S0 rule 3, ruling 1): newest modification time first, only in the
recording pass of a reconcile job or ``agentsync materialise PATH``, so no document is held behind one."""
_RECORDING_MAX_BYTES = 4 * 1024**3
"""A larger online-only recording is not downloaded (about 9 hours at 466.6 MB an hour); it is counted with
the ones the OS refused (``HYDRATION_REFUSED``)."""
_RECORDING_SPARE_BYTES = 5 * 1024**3
"""A download starts only while the volume has twice the recording's size and this much more free: staging
copies the file once more (spec S0 rule 9)."""
_RECORDING_DEADLINE_S = 60.0
_RECORDING_FLOOR_BPS = 500_000
"""A download's deadline is ``_RECORDING_DEADLINE_S + size / _RECORDING_FLOOR_BPS`` seconds (a 4 Mbit/s
floor): past it the download is given up as a refusal.  The reconcile job's watchdog is far longer."""
_PURGE_QUEUE_STEPS = (
    f"(preview with `{skill.AGENTSYNC_BIN} purge --queue --dry-run` before "
    f"`{skill.AGENTSYNC_BIN} purge --queue`)"
)
"""How an alarm that queued a purge ends (label escalation): the preview first, as the loop's wait says."""
_RECORDING_NOT_DOWNLOADED = (
    "{path}: an online-only recording could not be downloaded; in Finder choose Always Keep on This Device"
)
_NOW_A_STUB = "it is a `contains a credential` stub now"
_HISTORY_MATCHES = "the text committed before this run does"
_TEXT_SIDECARS = (".txt", ".md", ".csv")
"""The sidecars the secret scan reads (spec S10 rule 2): a keyframe's bytes are never scanned as text."""


class RecoveryAction(enum.StrEnum):
    """What ``recover`` found and did before any source was touched."""

    NONE = "none"
    RESET_GENERATED = "reset_generated"  # tree_sha != HEAD^{tree}: died between publish and commit
    ADOPT_PENDING = "adopt_pending"  # commit landed but cursors not promoted: promote pending
    DISCARD_PENDING = "discard_pending"  # died before publish: pending cursors discarded


# ---------------------------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------------------------


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _kept_inbox_shown(config: Config, src: SourceConfig) -> tuple[str | None, str | None]:
    """``LocalArm.root_probe`` for ``src``: ``(shown, unread)``, the kept inbox as typed (``~/...``) in the
    first slot when ``src`` is the inbox-kind source on it and its entry is not a folder
    (config.kept_inbox_not_a_folder's test), in the second when that entry cannot be read, else None in both;
    apart, so the not-a-folder words never fire on a link this account cannot follow (B13 round 47 C3211).
    A kept read that timed out (config.kept_inbox_read's one bounded read, kept for the process) reads as
    held, as the probe's own limit would: arm_local keeps ``reading the root did not return within <N>s`` and
    never names the link's target (B13 round 47 C3007; round 48 C3414 with C3442, ruling 225)."""
    on = kept_inbox_entry(config, src)
    if on is None:
        return None, None
    typed, entry = on
    if entry == INBOX_ENTRY_TIMED_OUT:
        raise CallTimedOutError(entry)
    shown = _display_path(typed)
    if entry == INBOX_ENTRY_NOT_A_FOLDER:
        return shown, None
    return None, shown if entry.startswith(INBOX_ENTRY_UNREAD) else None


def _kept_inbox_typed(config: Config, src: SourceConfig) -> str | None:
    """The kept inbox as typed (``~/...``) when ``src`` is the inbox-kind source on it, else None, None too
    when config.kept_inbox_read's one bounded read timed out: the lazy probe lane E's ``_walk_scan`` reads for
    C3211's ``source root is not read`` alarm when the walk could not list the root of a folder that stats as
    a folder (the kept inbox itself at mode 000), run only after that listing failed, never before a walk
    (B13 round 49 C3690 with C3692, ruling 237; C3311). It never raises: a read it cannot make is None, and
    the walk keeps its own alarm."""
    try:
        on = kept_inbox_entry(config, src)
    except OSError:
        return None
    if on is None or on[1] == INBOX_ENTRY_TIMED_OUT:
        return None
    return _display_path(on[0])


def _withheld_lines(
    withheld: Sequence[str], named: Collection[str], quiescence_s: int | float, backed: Collection[str] = ()
) -> list[str]:
    """The lines for the inbox files a walk withheld as still settling, built in ``_scan_and_classify`` so a
    dry run shows them as a real run does (B13 round 46 C3093 with C3045, ruling 204: a dry run lost them when
    C2813 moved the alarm after the work-queue beat). A path a ``materialise PATH`` run names is read, or told
    as still being written, so it is never also reported withheld (B13 round 45 C2813); when every withheld
    path is named, one line says why the listing still reads INCOMPLETE, since the INCOMPLETE mark and the
    cursor hold stay as the walk did hold the file back (B13 round 46 C3010, makes worse True for marking the
    pass complete). The line counts only the named paths with a manifest row (``backed``): a new file with no
    row yet already gets ``_forced_ids``' one ``is still being written`` line, so it is never told twice; and
    it has no ``note: `` head, since it is carried in the alarms and every reader prints it as ``alarm: ...``
    (B13 round 47 C3214 with C3229 and C3259)."""
    alarm = withheld_alarm([p for p in withheld if p not in named], quiescence_s)
    if alarm is not None:
        return [alarm]
    n = sum(1 for p in withheld if p in backed)
    if not n:
        return []
    verb, it = ("is", "it settles") if n == 1 else ("are", "they settle")
    return [
        f"{plural(n, 'inbox item')} named by materialise {verb} inside the {quiescence_s}s settle "
        f"window, so the listing stays INCOMPLETE and the cursor held until a sync after {it}"
    ]


def _sha256_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".agentsync-{secrets.token_hex(6)}.tmp"
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _without_options_hash(page: str) -> str:
    """A page with its frontmatter's ``options_hash:`` line taken out."""
    head, sep, body = page.partition("\n---\n")
    return "\n".join(ln for ln in head.split("\n") if not ln.startswith("options_hash: ")) + sep + body


def _rescreen_suffixes(pending: str | None) -> Sequence[str]:
    """What a pending re-screen marked: mail alone under the label reader's own marker, every label-capable
    suffix under [policy]'s (B13 round 31 C548)."""
    return _MAIL_SUFFIXES if (pending or "").startswith(_READER_RESCREEN) else _LABEL_CAPABLE


def _failure_words(exc: Exception) -> str:
    """What a cycle's CYCLE finding says of the exception it raised: a git failure's command, code and own
    error (:meth:`GitError.brief`, B13 round 49 C3705, ruling 239), any other its text."""
    if isinstance(exc, GitError):
        return exc.brief()
    return str(exc) or repr(exc)


def _one_line(text: str, limit: int = 300) -> str:
    """``text`` on one line, cut to ``limit`` characters with ``…``; a quoted name that leads it (a rel_path
    given ``!r``) is kept whole, the cut falling after it, so the report's quoted-span pass still finds its
    closing quote and cuts the name whole (B13 round 49 ruling 232, lane RA's find: a long name lost its
    closing quote and the part before its first ``: `` reached the report)."""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    keep = max(limit - 1, _leading_quoted(flat))
    return flat if keep >= len(flat) else flat[:keep] + "…"


def _leading_quoted(text: str) -> int:
    """The length of the quoted span ``text`` opens with, its closing quote included (a repr's: a backslash
    escapes the next character), else 0."""
    if not text or text[0] not in "'\"":
        return 0
    at = 1
    while at < len(text):
        if text[at] == "\\":
            at += 2
            continue
        if text[at] == text[0]:
            return at + 1
        at += 1
    return 0


def _scope_change_alarm(count: int) -> str:
    return (
        f"scope changed in sources.toml: {plural(count, 'file')} now outside it retired "
        "(not deleted upstream; no purge queued)"
    )


def _accept_incomplete_alarm(source_id: str, held: int | None) -> str:
    """``accept-deletions`` on a pass that did not list the whole source: no deletion applied (N15)."""
    text = (
        "accept-deletions applied no deletion: this pass did not list the whole source, so no absent file is "
        "confirmed"
    )
    if held is None:
        return text
    return (
        f"{text}; the deletion breaker still holds {plural(held, 'file')}: once a sync lists {source_id} in "
        "full, "
        f"run `{skill.AGENTSYNC_BIN} accept-deletions {source_id}` again"
    )


def _download_cost(src: SourceConfig, row: ItemRow) -> int:
    """The bytes fetching ``row`` costs the per-cycle materialise budget: a download only. A Graph item is
    always a download; a local or inbox file only when the manifest saw it dataless (online-only). An
    already-local file costs 0, so ``sync --materialise-budget 0`` still converts every local file
    (``materialise.materialise`` charges again from its own lstat: a file evicted since the scan is caught).
    """
    size = max(row.size or 0, 0)
    return size if src.kind.is_graph or row.dataless else 0


def _item_from_row(row: ItemRow) -> SourceItem:
    """Rebuild the SourceItem an arm's ``fetch`` needs from the manifest row (its latest observation)."""
    return SourceItem(
        source_id=row.source_id,
        stable_id=row.stable_id,
        rel_path=row.rel_path,
        name=row.name,
        size=row.size or 0,
        mtime_ns=row.mtime_ns or 0,
        ctime_ns=row.ctime_ns or 0,
        is_dir=row.is_dir,
        dataless=row.dataless,
        gen_count=row.gen_count,
        remote_hashes=RemoteHashes(quickxor=row.quickxor, sha256=row.sha256_remote, sha1=row.sha1_remote),
        etag=row.etag,
        ctag=row.ctag,
        parent_id=row.parent_id,
        created_ns=row.created_ns,
        ino=row.ino,
        mode=row.mode,
        content_type=row.content_type,
        extra=dict(row.extra),
    )


def _outdated_rule(conv: Converter) -> Callable[[str, str | None], bool] | None:
    """A converter's own answer to "is what version X made of a file worth reading the file again for?":
    its ``outdated(produced, reason)``, looked for behind the registry's guard.  None for a converter that
    has none, which is one that never asks for a re-read."""
    rule = getattr(getattr(conv, "inner", conv), "outdated", None)
    return rule if callable(rule) else None


def _replaced(conv: Converter) -> tuple[str, ...]:
    """The converter ids whose pages ``conv`` makes anew (its ``replaces``, looked for behind the registry's
    guard): a page one of them made of a file ``conv`` now claims is read again once."""
    replaces = getattr(getattr(conv, "inner", conv), "replaces", ())
    return tuple(replaces) if isinstance(replaces, tuple) else ()


@dataclass(slots=True)
class _Rereads:
    """One source's re-read record for what this cycle looks for, in memory (``_REREAD_META``)."""

    done: bool = False
    failed: dict[str, int] = field(default_factory=dict)  # stable id -> cycles its re-read failed in

    def tried(self) -> set[str]:
        """The files given up: their re-read failed in ``_REREAD_ATTEMPTS`` cycles."""
        return {stable for stable, count in self.failed.items() if count >= _REREAD_ATTEMPTS}


_RereadRecord = tuple[str, bool, dict[str, int], str | None]  # for, done, failed, reading
_BUILD_ROOT = Path(__file__).resolve().parent
"""The installed agentsync package, whose files name the build in ``_Cycle._capabilities``."""


@functools.cache
def _build_digest(root: Path) -> str:
    """sha256 over the files of the package at ``root``: each one's path under it and the sha256 of its
    bytes, in path order, compiled caches left out.  ``__version__`` has been 0.1.0 since the first commit,
    so it never told two builds apart; this does, from a clean or a changed checkout or a wheel alike.
    Worked out once a process.  A file or a folder that cannot be read counts as such, so the digest is
    still made (CONTRACTS.md 16.39 N4)."""
    h = hashlib.sha256()
    try:
        files = sorted(
            p for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc"
        )
    except OSError:  # the tree is being replaced under this process: the next process lists it whole
        files = []
    for path in files:
        try:
            data = hashlib.sha256(path.read_bytes()).digest()
        except OSError:
            data = b"unreadable"
        h.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0" + data)
    return h.hexdigest()


_REREAD_FOR_DIGITS = 8


def _reread_number(wanted: str) -> int:
    """The first ``_REREAD_FOR_DIGITS`` hex digits of a ``for`` digest as an integer: all a run record
    holds of it (``reread_for``), since a run record holds integers only.  Enough to tell two digests apart,
    and it names nothing."""
    return int(wanted[:_REREAD_FOR_DIGITS], 16)


def _reread_records(stored: str | None) -> list[_RereadRecord]:
    """The (for, done, failed, reading) records of a ``_REREAD_META`` value, newest first; none for a value
    that is not there or cannot be read.  ``failed`` holds the ``tried`` ids too, at ``_REREAD_ATTEMPTS``."""
    try:
        doc = json.loads(stored) if stored else None
    except ValueError:
        doc = None
    records: list[_RereadRecord] = []
    for record in doc if isinstance(doc, list) else ():
        if not isinstance(record, dict) or not isinstance(record.get("for"), str):
            continue
        failed: dict[str, int] = {}
        counts, tried, reading = record.get("failed"), record.get("tried"), record.get("reading")
        for stable, count in counts.items() if isinstance(counts, dict) else ():
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                failed[str(stable)] = count
        for stable in tried if isinstance(tried, list) else ():
            if isinstance(stable, str):
                failed[stable] = max(failed.get(stable, 0), _REREAD_ATTEMPTS)
        records.append(
            (record["for"], record.get("done") is True, failed, reading if isinstance(reading, str) else None)
        )
    return records


def _reread_value(records: Sequence[_RereadRecord]) -> str:
    """The ``_REREAD_META`` value of ``records``.  ``failed`` and ``reading`` are written only when they
    hold something, so a source nothing failed in stores what it always did."""
    out: list[dict[str, object]] = []
    for wanted, done, failed, reading in records:
        doc: dict[str, object] = {
            "done": done,
            "for": wanted,
            "tried": sorted(stable for stable, count in failed.items() if count >= _REREAD_ATTEMPTS),
        }
        once = {stable: count for stable, count in sorted(failed.items()) if count < _REREAD_ATTEMPTS}
        if once:
            doc["failed"] = once
        if reading is not None:
            doc["reading"] = reading
        out.append(doc)
    return json.dumps(out, sort_keys=True)


@dataclass(slots=True)
class _Recordings:
    """One source's recording record (``_RECORDING_META``), in memory."""

    reading: str | None = None
    failed: dict[str, int] = field(default_factory=dict)
    failed_at: dict[str, int] = field(default_factory=dict)
    started: dict[str, int] = field(default_factory=dict)
    staged: dict[str, str] = field(default_factory=dict)
    fetch: dict[str, tuple[int, str]] = field(default_factory=dict)

    @classmethod
    def parse(cls, stored: str | None) -> _Recordings:
        """The record of a ``_RECORDING_META`` value; an empty one for a value that is not there or cannot be
        read."""
        try:
            doc = json.loads(stored) if stored else None
        except ValueError:
            doc = None
        record = cls()
        if not isinstance(doc, dict):
            return record
        reading = doc.get("reading")
        record.reading = reading if isinstance(reading, str) else None
        for name, target in (
            ("failed", record.failed),
            ("failed_at", record.failed_at),
            ("started", record.started),
        ):
            values = doc.get(name)
            for stable, count in values.items() if isinstance(values, dict) else ():
                if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                    target[str(stable)] = count
        staged = doc.get("staged")
        for stable, sha in staged.items() if isinstance(staged, dict) else ():
            if isinstance(sha, str) and sha:
                record.staged[str(stable)] = sha
        fetch = doc.get("fetch")
        for stable, entry in fetch.items() if isinstance(fetch, dict) else ():
            if (
                isinstance(entry, list)
                and len(entry) == 2
                and isinstance(entry[0], int)
                and isinstance(entry[1], str)
            ):
                record.fetch[str(stable)] = (entry[0], entry[1])
        return record

    def value(self) -> str:
        """The ``_RECORDING_META`` value; ``""`` for a record that holds nothing."""
        doc: dict[str, object] = {}
        if self.reading is not None:
            doc["reading"] = self.reading
        for name, values in (
            ("failed", self.failed),
            ("failed_at", self.failed_at),
            ("started", self.started),
            ("staged", self.staged),
        ):
            if values:
                doc[name] = dict(sorted(values.items()))
        if self.fetch:
            doc["fetch"] = {stable: list(entry) for stable, entry in sorted(self.fetch.items())}
        return json.dumps(doc, sort_keys=True) if doc else ""

    def fail(self, stable: str, at: int) -> int:
        """Count one failed read of ``stable`` at the piece after ``at`` ms of media time; a failure at
        another piece starts the count again (spec 4.1: two failures of the same piece).  The count."""
        same = stable in self.failed and self.failed_at.get(stable) == at
        self.failed[stable] = self.failed[stable] + 1 if same else 1
        self.failed_at[stable] = at
        return self.failed[stable]

    def forget(self, stable: str) -> None:
        """Clear the failure count of ``stable`` and its place in the reading order."""
        for values in (self.failed, self.failed_at, self.started):
            values.pop(stable, None)


_RecordingRun = Literal["none", "background", "named"]
"""Who reads recordings in a cycle (spec S0 rule 5): ``background``, a LaunchAgent's poll or reconcile job,
under ``_RECORDING_BUDGET_S``; ``named``, ``agentsync materialise PATH``, every recording it names to the end;
``none``, an interactive ``sync``, the operator verbs ``reconcile`` and ``accept-deletions`` (a tool's timeout
may end any of them) or a dry run."""


class _HelperDown(Exception):  # noqa: N818 - a signal: the media or OCR helper stopped working
    """Raised out of ``_after_fetch`` in the recording pass when a recording's read failed because a helper
    stopped working, before anything is published: the row waits as it was and the read is not counted."""


_STUB_STATES = {
    ConversionStatus.UNREADABLE: (RowState.QUARANTINED, OutputStatus.QUARANTINED),
    ConversionStatus.REFUSED: (RowState.REFUSED, OutputStatus.REFUSED),
}


def _no_converter_stub(row: ItemRow) -> bool:
    """True when ``row`` has the stub of a file no converter claimed.  It was made from the name alone, so
    the row may hold no hash of the file's bytes yet."""
    return row.state is RowState.REFUSED and (row.state_reason or "").startswith(NO_CONVERTER_PREFIX)


def _no_byte_page(outs: Sequence[OutputRow]) -> bool:
    """True when an item's one live output is a refused stub no converter made (``NO_CONVERTER_ID``): a page
    made from no byte read, whatever the row's state now (a recording a replan set waiting is LIVE; B13
    round 43 C2407)."""
    live = [o for o in outs if o.status is not OutputStatus.TOMBSTONE]
    return (
        len(live) == 1 and live[0].status is OutputStatus.REFUSED and live[0].converter_id == NO_CONVERTER_ID
    )


def _unavailable_stub(row: ItemRow) -> bool:
    """True when ``row`` has the stub of a conversion whose converter could not start: no byte of the file
    was read for it (B13 round 18 V61)."""
    return row.state is RowState.QUARANTINED and (row.state_reason or "").startswith(CONVERTER_UNAVAILABLE)


def _one_change_per_page(changes: Sequence[MirrorChange]) -> list[MirrorChange]:
    """``changes`` with one added or modified entry per page, at its first place: an add wins over a modify.

    One run can write a page twice: the one-time stub re-render rewrites a ``no converter`` stub, and the
    re-read that follows in the same run converts the file (B13 round 6 G7, G28). Both writes say the page
    differs from HEAD, so the commit subject, its body, CHANGELOG and the run's counts name it once."""
    seen: dict[tuple[str, str, str, str | None], int] = {}
    out: list[MirrorChange] = []
    for c in changes:
        if c.op not in (ChangeOp.ADDED, ChangeOp.MODIFIED):
            out.append(c)
            continue
        key = (c.path, c.source_id, c.stable_id, c.prev_path)
        if key in seen:
            if c.op is ChangeOp.ADDED:
                out[seen[key]] = c
            continue
        seen[key] = len(out)
        out.append(c)
    return out


def _same_stub(outs: Sequence[OutputRow], row: ItemRow, result: ConversionResult) -> OutputStatus | None:
    """The status of the stub ``row`` already has when ``result`` says what it says (one page, the same
    reason), else None: the unreadable stub, or the ``no converter`` refusal an image gets once more when
    the engine failed on it again."""
    state, status = _STUB_STATES.get(result.status, (None, None))
    if result.status is ConversionStatus.REFUSED and not _no_converter_stub(row):
        return None
    live = [o for o in outs if o.status is not OutputStatus.TOMBSTONE]
    same = (
        status is not None
        and row.state is state
        and row.state_reason == _one_line(result.reason or result.status.value, 200)
        and len(live) == 1
        and live[0].status is status
    )
    return status if same else None


def _git_log_text(repo: Path, *args: str) -> str:
    """git's trailer output for the run readers, decoded from its bytes with no newline translation: text
    mode turned a lone CR into LF, so ``invalid<CR>750`` read as the run 750 (B13 round 47 C3310, ruling
    209). A CR left in a value fails :func:`_run_value`; git trims the CR of a CRLF-ended trailer itself."""
    return gitops.run_git_raw(repo, *args).decode("utf-8", "surrogateescape")


def _head_run_id(repo: Path) -> int | None:
    """The ``Agentsync-Run`` trailer of HEAD's commit message (None if HEAD is not an agentsync commit), read
    as the history readers read it: git's trailer extraction, so a line in a body paragraph that is not the
    trailer block is no run, and the largest valid value of a squashed message, as :func:`_newest_run_trailer`
    takes it; a regex over the whole message took the first match anywhere (B13 round 45 C2920)."""
    try:
        if gitops.head_sha(repo) is None:
            return None
        out = _git_log_text(repo, "log", "-1", _RUN_TRAILER_FORMAT, "HEAD")
    except AgentSyncError:
        return None
    return max(_run_values(out), default=None)


def _highest_recorded_run(config: Config) -> int:
    """The highest run number the docs repo records: any commit's ``Agentsync-Run`` trailer (a curated commit
    at HEAD has none, and a new start before this fix restarted the numbers, so every commit is read, not
    HEAD's) and any ``## <date> · run N ·`` heading in CHANGELOG/*.md; 0 when it records none. A manifest that
    starts with no runs over these continues after it (B13 round 26 E9). ``_sync/STATE.md``'s ``run:`` line is
    read too: a run that changed nothing commits nothing and writes no heading, and only that page records it
    (:func:`_state_md_run`, B13 round 28 I22)."""
    repo = config.docs_repo
    high = _state_md_run(config)
    try:
        if gitops.head_sha(repo) is not None:
            out = _git_log_text(repo, "log", _RUN_TRAILER_FORMAT)
            high = max([high, *_run_values(out)])
    except AgentSyncError:
        pass
    folder = config.layout.changelog_dir
    for month in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        try:
            text = month.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            m = _CHANGELOG_HEADING.match(line)
            if m and (run := _run_value(m.group(2))) is not None:  # bounded as a trailer is (C3042)
                high = max(high, run)
    return high


_INDEX_RUN = re.compile(r"^- \d{4}-\d{2}-\d{2} · run (\d+) · ", re.MULTILINE)
_STATE_RUN = re.compile(r"^run: (\d+) · ", re.MULTILINE)


def _state_md_run(config: Config) -> int:
    """The run ``_sync/STATE.md``'s ``run:`` line names (every real run writes it, one that committed nothing
    too); 0 when the page is missing, a link, unreadable or has no such line (B13 round 28 I22), or its value
    is no run :func:`_run_value` takes (19 digits overflowed SQLite's int64 and 5000 raised ValueError, on
    every later sync; B13 round 46 C3042)."""
    path = config.layout.state_md
    try:
        if path.is_symlink():
            return 0
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    m = _STATE_RUN.search(text)
    return (_run_value(m.group(1)) if m else None) or 0


def _recorded_run_hint(config: Config) -> int:
    """The largest of three cheap reads of the run the docs repo last recorded: the newest ``Agentsync-Run``
    trailer (:func:`_newest_run_trailer`), the run on CHANGELOG.md's first index line and STATE.md's ``run:``
    line (:func:`_state_md_run`: a run that changed nothing records only that, B13 round 28 I22); 0 when none
    has one. A manifest whose last run is below it was restored from an older copy, and continues
    after :func:`_highest_recorded_run`, never reusing a number the repo records (B13 round 27 P137)."""
    try:
        text = config.layout.changelog_md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    m = _INDEX_RUN.search(text)
    index = (_run_value(m.group(1)) if m else None) or 0  # bounded as a trailer is (C3042)
    return max(_newest_run_trailer(config.docs_repo), index, _state_md_run(config))


_NEWEST_RUN_BATCH = 32
"""Commits :func:`_newest_run_trailer` reads per ``git log`` call (B13 round 46 C3091)."""


def _newest_run_trailer(repo: Path) -> int:
    """The ``Agentsync-Run`` trailer of the newest commit that has a valid one (a curated commit over a run
    that wrote no CHANGELOG section hides it from HEAD's); 0 when none does, or git cannot say (P137).

    The commits whose message may hold one are read newest first, :data:`_NEWEST_RUN_BATCH` at a time,
    behind a prefilter as blind to case and spacing as git's own key match, and the first commit with a valid
    value gives it (its largest, a squash's). ``-1`` trusted the newest commit the prefilter matched, so a
    newer body-only line or invalid value hid an older valid run and a restored manifest reused a number
    (B13 round 46 C3091)."""
    try:
        if gitops.head_sha(repo) is None:
            return 0
        skip = 0
        while True:
            out = _git_log_text(
                repo,
                "log",
                f"-n{_NEWEST_RUN_BATCH}",
                f"--skip={skip}",
                "-i",
                "-E",
                "--grep=^agentsync-run[[:space:]]*:",
                _RUN_TRAILER_FORMAT + "%x00",
            )
            chunks = out.split("\x00")[:-1]  # one per commit, each ended by its NUL
            for chunk in chunks:
                if runs := _run_values(chunk):
                    return max(runs)
            if len(chunks) < _NEWEST_RUN_BATCH:
                return 0
            skip += _NEWEST_RUN_BATCH
    except AgentSyncError:
        return 0


def _where_run_recorded(config: Config, run: int) -> str:
    """Where the docs repo records ``run`` (what :func:`_highest_recorded_run` read it from), as the console
    names it: ``the Agentsync-Run trailer of commit <sha12>`` (the newest commit whose trailer holds it, read
    by the same prefiltered query :func:`_newest_run_trailer` makes), else ``_sync/STATE.md's run line``, else
    ``CHANGELOG/<month>.md``; ``the docs repo`` when none says it now (B13 round 48 C3540, ruling 224)."""
    repo = config.docs_repo
    try:
        if gitops.head_sha(repo) is not None:
            out = _git_log_text(
                repo,
                "log",
                "-i",
                "-E",
                "--grep=^agentsync-run[[:space:]]*:",
                "--format=%H%x01" + _RUN_TRAILER_FORMAT.removeprefix("--format=") + "%x00",
            )
            for chunk in out.split("\x00"):
                sha, _sep, values = chunk.lstrip("\n").partition("\x01")
                if run in _run_values(values):
                    return f"the Agentsync-Run trailer of commit {sha[:12]}"
    except AgentSyncError:
        pass
    if _state_md_run(config) == run:
        return "_sync/STATE.md's run line"
    folder = config.layout.changelog_dir
    for month in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        try:
            text = month.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            m = _CHANGELOG_HEADING.match(line)
            if m and _run_value(m.group(2)) == run:
                return f"CHANGELOG/{month.name}"
    return "the docs repo"


_OCR_KEPT_CONVERTERS = frozenset({ImageConverter.converter_id, RecordingConverter.converter_id})
"""The converters whose pages :meth:`Cycle._keeps_ocr_page` keeps while the OCR helper fails: the image's,
and the recording's, whose read needs the OCR helper too (B13 round 37 C1286; round 38 C1442)."""


def _pages_intact(repo: Path, outputs: Sequence[OutputRow]) -> bool:
    """True when the item has live pages and every one exists and hashes to its ``outputs`` row."""
    live = [o for o in outputs if o.status is not OutputStatus.TOMBSTONE]
    if not live:
        return False
    for out in live:
        path = repo / out.output_path
        if path.is_symlink() or not path.is_file():
            return False
        try:
            data = path.read_bytes()
        except OSError:
            return False
        if not _page_bytes_intact(repo, out, data):
            return False
    return True


def _page_bytes_intact(repo: Path, out: OutputRow, data: bytes) -> bool:
    """True when a page's bytes, read once by the caller, hash to its ``outputs`` row and every sidecar it
    names matches: :func:`_pages_intact`'s test of one page, shared with ``Cycle._stub_again``, which reads
    its page once and must never judge one read and parse another (B13 round 47 C3314)."""
    if out.page_sha256 is not None and hashlib.sha256(data).hexdigest() != out.page_sha256:
        return False
    return not (_SIDECAR_MARK in data and not _sidecars_intact(repo, out.output_path, data))


_SIDECAR_MARK = f"\n{SIDECAR_DIGEST_PREFIX}`".encode()


def _sidecars_intact(repo: Path, page_path: str, data: bytes) -> bool:
    """True when every sidecar the page body lists exists and hashes to the listed sha256."""
    for name, digest in sidecar_digest_lines(data.decode("utf-8", errors="replace")):
        side = repo / sidecar_rel(page_path, name)
        if side.is_symlink() or not side.is_file() or _sha256_file(side) != digest:
            return False
    return True


def _page_provenance_matches(
    repo: Path, item: ItemRow, outputs: Sequence[OutputRow], graph: bool, durable_id: str | None = None
) -> bool:
    """True when every live page's frontmatter still names the item's current path (and eTag for Graph) and,
    when ``durable_id`` is given, the item's durable key (``Manifest.durable_id``) as its ``stable_id``."""
    for out in outputs:
        if out.status is OutputStatus.TOMBSTONE:
            continue
        try:
            data, _ = parse_frontmatter((repo / out.output_path).read_text(encoding="utf-8"))
        except (OSError, FrontmatterError, UnicodeDecodeError):
            return False
        if data.get("source_path") not in (item.rel_path, redacted_path(item.rel_path)):
            return False
        if durable_id is not None and data.get("stable_id") != durable_id:
            return False
        if graph and item.etag is not None and data.get("source_etag") not in (None, item.etag):
            return False
    return True


@contextlib.contextmanager
def _gc_paused() -> Iterator[None]:
    """Pause the cyclic garbage collector for one allocation-heavy, cycle-free phase.

    A pass allocates several objects per file (the walk's items, the observation index, verdicts) and keeps
    them alive until the pass ends, so the generational collector's full collections re-traverse an ever
    larger live set: measured at 20k files, about 0.3 s of a no-op pass went to collections.  Nothing in the
    phase creates reference cycles that must be reclaimed before it ends; the previous state is restored.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def _clear_staging(staging: Path) -> None:
    """Empty staging/ for a cycle, in place: the folder keeps its inode, so its Time Machine exclusion xattr
    holds through every exit, a stop on the state file (65), a sign-in stop, a crash or a kill included (B13
    round 20 X4, X13: rmtree and mkdir made a folder with no exclusion, which only an exit 0 or 1 put back,
    so tenant downloads sat unexcluded through every cycle and stayed so after an exit 65). A symlink is
    removed, as before; the exclusion is set again at once, best effort (a setxattr, about no time), so a
    folder this makes, or one an older build made, is excluded before any download lands in it."""
    if staging.is_symlink() or (staging.exists() and not staging.is_dir()):
        staging.unlink()
    if staging.is_dir():
        # the mode first, as rmtree-then-chmod repaired a folder left at 000 or 0500; a child that will not go
        # is left, as rmtree's ignore_errors left it, never a failed cycle (B13 round 20 X4's reviewer)
        with contextlib.suppress(OSError):
            staging.chmod(0o700)
        with contextlib.suppress(OSError):
            for child in list(staging.iterdir()):
                with contextlib.suppress(OSError):
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
    staging.mkdir(parents=True, exist_ok=True)
    staging.chmod(0o700)
    tm_exclude.exclude_new_file(staging)


_AGENT_TREES = ("_eval", "topics")  # docs-repo folders a coding agent writes, under its own umask
# and the mirror, whose page a person may chmod by hand: a sync that does not write it still clears it (C3536)
_WALKED_TREES = (*_AGENT_TREES, "mirror")
_OWN_WALK = 2000  # entries looked at below each tree that is made owner-only (status samples 500 a tree)
# How an own path is opened: never through a symlink, and never waiting (a FIFO opens at once).
_NO_LINK = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

_Own = tuple[Path, str | Path, int | None]
"""A path :func:`_tighten_own_paths` makes owner-only, and how it is opened: the path as
``docs_repo.permissions`` names it, then its name in the folder that holds it and a descriptor on that
folder.  A folder the config names has no such folder: its path, and None."""


def _clear_group_other(path: str | Path, *, dir_fd: int | None = None) -> bool:
    """Clear ``path``'s group/other permission bits; True when they were set.  A symlink is left alone (its
    target may lie outside the docs repo), and so is anything that is not a regular file or a folder.  The
    mode is read again and changed through one descriptor opened without following a link: these are
    entries others can still write, so one swapped for a symlink after the first look is an error (ELOOP),
    never a chmod of its target.  ``O_NOFOLLOW`` covers the entry and not the folders above it, so an
    entry found by a walk is given as its name in the folder that holds it, with ``dir_fd`` a descriptor
    on that folder: no folder above it is looked up a second time."""

    def loose(mode: int) -> bool:
        return bool(mode & 0o077) and (stat.S_ISREG(mode) or stat.S_ISDIR(mode))

    if not loose(os.lstat(path, dir_fd=dir_fd).st_mode):
        return False
    fd = os.open(path, _NO_LINK, dir_fd=dir_fd)
    try:
        mode = os.fstat(fd).st_mode
        if not loose(mode):
            return False
        os.fchmod(fd, stat.S_IMODE(mode) & ~0o077)
    finally:
        os.close(fd)
    return True


def _open_folder(top: str | Path, below: Sequence[str] = (), *, dir_fd: int | None = None) -> int:
    """A descriptor on the folder ``below`` (names, outermost first) under ``top``, which is a path, or a
    name in the open folder ``dir_fd``.  Each step is opened from the one above it and none through a
    symlink, so what is reached is inside ``top`` whatever was renamed meanwhile.  Nor does it wait: a
    FIFO put where a folder was is an error, not a sync that hangs (``os.fwalk`` opens without
    ``O_NONBLOCK`` before Python 3.12)."""
    fd = os.open(top, _NO_LINK | os.O_DIRECTORY, dir_fd=dir_fd)
    for name in below:
        try:
            inner = os.open(name, _NO_LINK | os.O_DIRECTORY, dir_fd=fd)
        finally:
            os.close(fd)
        fd = inner
    return fd


def _listed(fd: int) -> tuple[list[str], list[str]]:
    """The names in the open folder ``fd``: its folders, then the rest, split and ordered as ``os.walk``
    does (the check walks with it), so a symlink to a folder counts as a folder here too."""
    dirs: list[str] = []
    rest: list[str] = []
    with os.scandir(fd) as entries:
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            (dirs if is_dir else rest).append(entry.name)
    return dirs, rest


def _below(tree: Path, top: str | Path, dir_fd: int | None = None) -> Iterator[_Own]:
    """At most :data:`_OWN_WALK` entries below the folder ``tree``, in the order ``os.walk`` lists them.
    ``tree`` is opened once, as ``top``: its own path, or its name in the open folder ``dir_fd``.  Each
    entry comes with a descriptor on the folder that holds it, good until the next entry is asked for.
    One folder below is open at a time, reached again from the tree's descriptor (:func:`_open_folder`),
    so a deep tree takes no more descriptors than a flat one.  A tree or a folder that is a symlink, is
    gone or cannot be listed is passed over, as ``os.walk`` passes it."""
    try:
        root = _open_folder(top, dir_fd=dir_fd)
    except OSError:
        return
    pending: list[tuple[str, ...]] = [()]  # folders still to list, as names below the tree: the last is next
    seen = 0
    try:
        while pending:
            below = pending.pop()
            try:
                fd = _open_folder(".", below, dir_fd=root)
            except OSError:
                continue
            try:
                try:
                    dirs, rest = _listed(fd)
                except OSError:
                    continue
                folder = tree.joinpath(*below)
                for name in (*dirs, *rest):
                    if seen == _OWN_WALK:
                        return
                    seen += 1
                    yield folder / name, name, fd
            finally:
                os.close(fd)
            pending.extend((*below, name) for name in reversed(dirs))
    finally:
        os.close(root)


def _in_repo(repo: Path) -> Iterator[_Own]:
    """Each entry at the top of the docs repo, then what is below :data:`_WALKED_TREES` (the agent's trees
    and ``mirror/``), all of it reached from one descriptor on the repo.  A docs repo that is not made yet,
    or is a symlink, has none."""
    try:
        fd = _open_folder(repo)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            dirs, rest = _listed(fd)
            for name in sorted((*dirs, *rest)):
                yield repo / name, name, fd
        for name in _WALKED_TREES:
            yield from _below(repo / name, name, fd)
    finally:
        os.close(fd)


def _holds_home(folder: Path) -> bool:
    """True when ``folder`` is the home folder or holds it.  A config may name any folder for its cache,
    its logs and its state, and that one is not agentsync's alone: neither a sync nor setup
    (``cli._owner_only_dirs``) makes it owner-only.  The file system says which folder a path is (the
    same device and inode), not its spelling: ``~/x/..``, a path through a symlink and, on a volume that
    takes a name in any case, another case are all the home folder, and the folder that is opened is the
    one that is changed.  The folders above it are those of its path as written and of where it really is
    (a home folder reached through a symlink).  A folder that is not there is neither."""

    def same(above: Path) -> bool:
        try:
            return folder.samefile(above)
        except OSError:
            return False

    home = Path.home()
    above = {home, *home.parents}
    with contextlib.suppress(OSError, RuntimeError):  # a home folder that does not resolve (a symlink loop)
        above.update(home.resolve().parents)
    return any(same(path) for path in above)


def _own_entries(config: Config) -> Iterator[_Own]:
    """:func:`_own_paths`, each with how it is opened (:data:`_Own`).  A folder the config names is opened
    by its path.  Everything inside one is opened by its name from a descriptor on the folder that holds
    it, so a folder swapped for a symlink after the walk listed it leads no change into the link's
    target: the walk does not enter it, and an entry it listed before is still found where it was."""
    repo, home = expand(config.docs_repo), Path.home()
    ctx = expand(config.config_path).parent
    own = [d for d in (expand(config.cache_dir), expand(config.log_dir)) if not _holds_home(d)]
    if ctx != home and ctx in repo.parents:
        yield ctx, ctx, None
    for folder in (repo, *own):
        yield folder, folder, None
    yield from _in_repo(repo)
    for folder in own:
        yield from _below(folder, folder)


def _own_paths(config: Config) -> Iterator[Path]:
    """The paths :func:`_tighten_own_paths` makes owner-only: agentsync's own, and all of them paths
    ``docs_repo.permissions`` looks at.  The agent-context folder (the config's folder when the docs repo
    is inside it and it is not the home folder, which is the check's rule), the docs repo and every entry
    at its top (the entry itself, not its contents), the cache folder and the log folder; then what is
    below :data:`_WALKED_TREES`, the cache folder and the log folder: at most :data:`_OWN_WALK` entries a
    tree, in the order the check walks them, so the walk is bounded and still reaches every entry the
    check samples.  ``mirror/`` is walked: the publisher writes pages 0600, but a page chmod 644 by hand kept
    that mode through every sync that did not write it, and status failed docs_repo.permissions with a
    chmod as its fix (B13 round 48 C3536, ruling 224); a sync now clears it whether or not it publishes the
    page.  ``.git`` is not walked: git writes under ``core.sharedRepository``, which ``gitops.ensure_repo``
    sets.  A tree that is a symlink
    is not walked, nor is anything in a docs repo that is one, and a cache or log folder that is the home
    folder, or holds it, is not agentsync's alone: it is left out, however it is spelled
    (:func:`_holds_home`)."""
    return (path for path, _name, _dir_fd in _own_entries(config))


def _tighten_own_paths(config: Config) -> int:
    """Make agentsync's own paths owner-only (:func:`_own_paths`); return how many changed.

    agentsync writes under umask 077, but an agent's file tool runs under the agent's umask (usually 022),
    so the baseline draft left ``_eval/`` readable by group and other and the next ``status`` ended on a
    ``docs_repo.permissions`` FAIL the loop itself had caused; a cache folder or a log that something else
    made does the same.  Every non-dry cycle calls this, and so do ``init`` and ``add-source``
    (``cli._ensure_setup``), which ``install.sh`` runs before its status step: a setup run stopped on that
    FAIL before the sync that would have cleared it.  Only group and other bits are cleared, so no mode is
    widened, and no symlink is followed or changed, at an entry or at a folder above it inside the folders
    the config names (:func:`_own_entries`).  Modes are not content: git tracks only the executable bit,
    so this never dirties the tree.  A path that cannot be changed is skipped with one warning (the status
    check still reports it, with a chmod as its fix)."""
    changed, failed = 0, 0
    for _path, name, dir_fd in _own_entries(config):
        try:
            changed += _clear_group_other(name, dir_fd=dir_fd)
        except FileNotFoundError:  # not made yet (the log folder before the first job), or gone since
            continue
        except OSError:
            failed += 1
    if changed:
        log.info("cleared group/other access on %d of agentsync's own path(s)", changed)
    if failed:
        log.warning(
            "%d path(s) could not be made owner-only (%s status names them)", failed, skill.AGENTSYNC_BIN
        )
    return changed


def _sync_leaves(config: Config, paths: Iterable[Path]) -> list[Path]:
    """Those of ``paths`` the next sync does not make owner-only: one outside :func:`_own_paths`, one that
    is neither a regular file nor a folder, one of another user's (only its owner may change a mode), or
    one its owner may not read (:func:`_clear_group_other` changes a mode through a descriptor, and
    opening one takes the owner's read bit; a chmod does not).  ``docs_repo.permissions`` words its fix by
    it: a sync when it clears them all, else the chmod.  Nothing is changed here."""
    own = set(_own_paths(config))

    def ours(path: Path) -> bool:
        try:
            st = path.lstat()
        except OSError:
            return False
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            return False
        return st.st_uid == os.geteuid() and bool(st.st_mode & stat.S_IRUSR)

    return [p for p in paths if p not in own or not ours(p)]


def _charge(allowance: recording_mod.Allowance | None, started: float) -> None:
    """Add the time since ``started`` (on ``_recording_clock``) to the recording allowance, if any."""
    if allowance is not None:
        allowance.spent_s += _recording_clock() - started


def _discard_staged(fetched: FetchResult, staging: Path) -> None:
    fetched.path.unlink(missing_ok=True)
    parent = fetched.path.parent
    if parent != staging and staging in parent.parents:
        with contextlib.suppress(OSError):
            parent.rmdir()


class _DownloadDeadline(Exception):  # noqa: N818 - a signal: the download passed its deadline
    """A recording's download did not finish by its deadline (spec S0 rule 3)."""


def _free_bytes(path: Path) -> int:
    """Free bytes of the volume that holds ``path`` (or its nearest existing parent)."""
    while not path.exists() and path.parent != path:
        path = path.parent
    return shutil.disk_usage(path).free


def _fetch_by(deadline_s: float, fetch: Callable[[], FetchResult]) -> FetchResult:
    """Run ``fetch`` and wait at most ``deadline_s`` for it; past that raise :class:`_DownloadDeadline`.  The
    copy left running ends with the process (a daemon thread) or finishes into the staging folder, which the
    next cycle clears before it starts."""
    done: list[FetchResult | BaseException] = []

    def work() -> None:
        try:
            done.append(fetch())
        except BaseException as exc:  # handed to the waiting cycle
            done.append(exc)

    worker = threading.Thread(target=work, name="agentsync-recording-download", daemon=True)
    worker.start()
    worker.join(deadline_s)
    if not done:
        raise _DownloadDeadline
    if isinstance(done[0], BaseException):
        raise done[0]
    return done[0]


def _stat_key(row: ItemRow) -> str:
    """What a failed download of ``row`` is remembered against: its size, modification time and online-only
    flag.  A change to any of them makes it worth trying again."""
    return f"{row.size or 0}:{row.mtime_ns or 0}:{int(row.dataless)}"


# ---------------------------------------------------------------------------------------------------------
# arms, client, recovery
# ---------------------------------------------------------------------------------------------------------


def build_arms(
    config: Config,
    manifest: Manifest,
    client: GraphClient | None,
    *,
    persist_page_links: bool = True,
) -> dict[str, SourceArm]:
    """Instantiate one arm per live source (Graph kinds skipped with a reason when ``client`` is None)."""
    arms: dict[str, SourceArm] = {}
    for src in config.live_sources():
        if src.kind is SourceKind.LOCAL:
            arms[src.id] = LocalArm(src)
        elif src.kind is SourceKind.INBOX:
            arms[src.id] = InboxArm(src)
        elif client is None:
            log.info("source %s (%s): no Graph client this cycle; skipped", src.id, src.kind.value)
        elif src.kind is SourceKind.GRAPH_DRIVE:
            cursor = manifest.get_cursor(src.id)

            def save(link: str | None, sid: str = src.id) -> None:
                manifest.set_page_link(sid, link)

            arms[src.id] = DriveArm(
                client,
                src,
                manifest.tree_lookup(src.id),
                save_page_link=save if persist_page_links else None,
                resume_link=cursor.page_link if cursor is not None else None,
            )
        elif src.kind is SourceKind.GRAPH_MAIL:
            arms[src.id] = MailArm(client, src)
        elif src.kind is SourceKind.GRAPH_TEAMS:
            arms[src.id] = TeamsArm(client, src, config.state_paths.teams_store / src.id)
    return arms


NETWORK_POLICY_FAILED = "failed: "
"""Prefix of a client problem that FAILS the Graph sources (network policy), rather than skipping them."""

LISTING_HELD = "listing held: "
"""Prefix of the ``run_sources.skipped_reason`` of a local walk that timed out on a read macOS holds for an
Allow prompt (``ScanResult.listing_held``, field N8): the pass fetched nothing, and next-step says click
Allow."""


def _proxy_setting(config: Config) -> str | None:
    network = getattr(config, "network", None)
    value = getattr(network, "proxy", None) if network is not None else None
    return value if isinstance(value, str) else None


def _make_client(
    config: Config,
    sources: Sequence[SourceConfig],
    *,
    probe: Callable[[str, net.ProxySettings], net.Reachability] | None = None,
) -> tuple[GraphClient | None, str | None, MsalAuth | None]:
    """A Graph client when a selected live Graph source exists and ``[graph] client_id`` is set.

    The reachability gate (C15 section 9 item 34) runs first: one HTTPS HEAD to the Graph host through the
    resolved proxy with truststore TLS.  Offline -> the Graph sources are *skipped*; a certificate, proxy or
    PAC failure -> ``failed: network-policy (...)`` (the problem starts with :data:`NETWORK_POLICY_FAILED`),
    never skipped, because waiting does not fix it.
    """
    if not any(s.kind.is_graph and s.is_live for s in sources):
        return None, None, None
    if not config.graph.client_id:
        return (
            None,
            "Graph source configured but [graph] client_id is unset (IT app registration pending)",
            None,
        )
    try:
        auth = MsalAuth(settings_from_config(config))
    except AgentSyncError as exc:
        return None, f"Graph auth unavailable: {exc}", None
    proxy = net.resolve_proxy(_proxy_setting(config))
    reach = (probe or net.probe_reachability)(config.graph.base_url, proxy)
    if reach.failed:
        return None, f"{NETWORK_POLICY_FAILED}{reach.state} ({_one_line(reach.detail, 200)})", auth
    if reach.skipped:
        return None, f"offline: {_one_line(reach.detail, 200)}", auth
    client = GraphClient(
        auth,
        base_url=config.graph.base_url,
        user_agent=user_agent("agentsync", __version__),  # [graph] company is ignored (KISS K15)
        proxy=proxy,
    )
    return client, None, auth


def _republish_from_cache(
    config: Config,
    manifest: Manifest,
    publisher: Publisher,
    cache: ConverterCache,
    *,
    item: ItemRow,
    run_id: int,
) -> list[MirrorChange] | None:
    """Re-render an item's pages from its cached conversion; None when the cache cannot serve it."""
    outs = [o for o in manifest.outputs_for(item.source_id, item.stable_id) if o.status is OutputStatus.OK]
    keys = {o.action_key for o in outs if o.action_key}
    if len(keys) != 1:
        return None
    cached = cache.get(next(iter(keys)))
    if cached is None or cached.status not in (ConversionStatus.OK, ConversionStatus.UNREADABLE):
        return None
    try:
        source = config.source(item.source_id)
    except ConfigError:
        return None
    result = dataclasses.replace(cached, content_sha256=item.content_sha256 or cached.content_sha256)
    pages = publisher.plan_pages(source, item, result)
    return publisher.write_pages(item, pages, run_id)


def unowned_mirror_pages(config: Config, owned: frozenset[str] = frozenset()) -> list[str]:
    """The mirror pages (``*.md`` under ``docs/mirror``, repo-relative) no manifest row in ``owned`` holds:
    every one but ``mirror/CLAUDE.md`` and what sits under a ``.files/`` folder. Read-only: the repair removes
    them, and status counts them over a manifest a new start will begin, with one count, so its line and the
    sync's "a new manifest was started over N existing mirror pages" never disagree (B13 round 25 D26)."""
    repo = config.docs_repo
    mirror = config.layout.mirror
    if not mirror.is_dir():
        return []
    out: list[str] = []
    for page in sorted(mirror.rglob("*.md")):
        rel = page.relative_to(repo).as_posix()
        if rel == "mirror/CLAUDE.md" or ".files/" in rel or rel in owned:
            continue
        out.append(rel)
    return out


def _kept_pages(config: Config, manifest: Manifest) -> set[str]:
    """Every page a new start kept for a file still settling (:data:`_NEW_START_KEPT_META`) that its source's
    next complete pass has not swept yet: only that pass removes one, and counts it, never the repair after a
    crash or a moved HEAD, which would remove it with no count (B13 round 27 P117)."""
    return {rel for pages in _kept_by_source(config, manifest).values() for rel in pages}


def _kept_by_source(config: Config, manifest: Manifest) -> dict[str, list[str]]:
    """:func:`_kept_pages` by source id, each source that has one; a value that is not a JSON list keeps
    none.  Read-only: status counts them from it (B13 round 28 I108)."""
    out: dict[str, list[str]] = {}
    for src in config.sources:
        try:
            raw = json.loads(manifest.get_meta(_NEW_START_KEPT_META + src.id) or "[]")
        except (ValueError, TypeError):
            continue
        pages = [str(rel) for rel in raw] if isinstance(raw, list) else []
        if pages:
            out[src.id] = pages
    return out


def _deletion_notice(page: Path) -> bool:
    """True when the page's frontmatter says ``status: deleted`` (a deletion notice: its file was already
    reported gone) or ``status: archived``, as ``cli._is_tombstone`` and the purge's history walk read it."""
    try:
        with page.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    front = head.split(b"\n---\n", 1)[0] + b"\n"
    return head.startswith(b"---\n") and (b"\nstatus: deleted\n" in front or b"\nstatus: archived\n" in front)


def _content_commit_at(repo: Path, output_path: str) -> str | None:
    """The newest commit on ``output_path`` whose page there is not a tombstone (``status: deleted``),
    read-only; None when history holds none."""
    proc = gitops.run_git(repo, "log", "--format=%H", "--", output_path, check=False)
    if proc.returncode != 0:
        return None
    for sha in proc.stdout.split():
        blob = gitops.file_at(repo, sha, output_path)
        if blob is None:
            continue
        try:
            status = parse_frontmatter(blob.decode("utf-8", "replace"))[0].get("status")
        except FrontmatterError:
            status = None
        if status != PageStatus.DELETED.value:
            return sha
    return None


def _committed_title(repo: Path, output_path: str, last_commit: str | None) -> str | None:
    """The ``source_title`` a damaged tombstone page committed, read from git (B13 round 44 C2672, ruling
    182, reversing round 43's "needs a manifest field"): the committed tombstone's own at HEAD (only when its
    front matter parses and says ``status: deleted``), else the page's at ``last_commit`` or, with none, at
    the newest commit whose page there is not a tombstone (:func:`_content_commit_at`); None when neither
    holds one.  Never called for a hidden item, whose title is its redacted path."""
    for rev, tomb in (("HEAD", True), (last_commit or _content_commit_at(repo, output_path), False)):
        if rev is None:
            continue
        blob = gitops.file_at(repo, rev, output_path)
        if blob is None:
            continue
        try:
            fm = parse_frontmatter(blob.decode("utf-8", "replace"))[0]
        except FrontmatterError:
            continue
        if tomb and fm.get("status") != PageStatus.DELETED.value:
            continue
        title = fm.get("source_title")
        if isinstance(title, str) and title.strip():
            return title
    return None


def _repair_outputs(
    config: Config,
    manifest: Manifest,
    run_id: int,
    *,
    orphaned: list[str] | None = None,
    notices: set[str] | None = None,
    quiet: bool = False,
) -> list[MirrorChange]:
    """Make ``docs/mirror`` match the manifest: re-publish damaged/missing pages, drop orphan files.

    Used after a crash or when HEAD moved under the manifest.  Items the cache cannot re-render are marked
    MAYBE_CHANGED so the next work queue fetches and re-publishes them (``_pages_intact`` forces it). Each
    orphan page removed is appended to ``orphaned``, and added to ``notices`` too when it was a deletion
    notice, whose removal is no new deletion (B13 round 27 P116); ``quiet`` logs each at DEBUG, for a new
    manifest over existing pages, whose one plain note the CLI prints (B13 round 24 B37).
    """
    repo = config.docs_repo
    publisher = Publisher(config, manifest)
    cache = ConverterCache(config.cache_dir)
    changes: list[MirrorChange] = []
    owned: set[str] = set()
    for src in config.sources:
        for out in manifest.iter_outputs(source_id=src.id):
            owned.add(out.output_path)
        graph = src.kind.is_graph
        by_item: dict[str, list[OutputRow]] = {}
        for out in manifest.iter_outputs(source_id=src.id):
            by_item.setdefault(out.stable_id, []).append(out)
        for stable_id, outs in sorted(by_item.items()):
            item = manifest.get_item(src.id, stable_id)
            if item is None:
                continue
            for out in outs:  # tombstone pages are re-rendered from their tombstones row
                if out.status is OutputStatus.TOMBSTONE:
                    t = manifest.get_tombstone(out.output_path)
                    path = repo / out.output_path
                    if t is not None and (not path.is_file() or _sha256_file(path) != out.page_sha256):
                        hidden = manifest.is_redacted(src.id, stable_id)
                        # the title the page committed, never the item's name for a removed unit (Q4, not
                        # book.xlsx); the redacted path first for a hidden item, with no git read for it (B13
                        # round 44 C2672, ruling 182)
                        title = (
                            redacted_path(item.rel_path)
                            if hidden
                            else _committed_title(repo, out.output_path, t.last_commit) or item.name
                        )
                        text = render_tombstone(
                            t,
                            title=title,
                            source_kind=src.kind.value,
                            source_path=redacted_path(item.rel_path) if hidden else item.rel_path,
                            durable_id=manifest.durable_id(src.id, stable_id),
                            archived=t.reason == DELETED_UPSTREAM
                            and (repo / archive_path(out.output_path)).is_file(),
                            superseded_by=superseded_page(
                                t, [o.output_path for o in outs if o.status is not OutputStatus.TOMBSTONE]
                            ),
                            source_exists=source_still_exists(item),
                        )
                        _write_atomic(path, text)
                        # the row takes the page it now holds, as _rerender_tombstones' does, so the next
                        # repair does not take it for damage and a re-render can reach it again (B13 round
                        # 43 C2510, ruling 164)
                        body = split_frontmatter(text)[1]
                        fixed = dataclasses.replace(
                            out,
                            page_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                            rendered_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                        )
                        manifest.replace_outputs(
                            src.id,
                            stable_id,
                            [
                                fixed if o.output_path == out.output_path else o
                                for o in manifest.outputs_for(src.id, stable_id)
                            ],
                        )
            live = [o for o in outs if o.status is not OutputStatus.TOMBSTONE]
            if not live:
                continue
            if _pages_intact(repo, outs):
                if not _page_provenance_matches(
                    repo, item, outs, graph, manifest.durable_id(src.id, stable_id)
                ):
                    try:
                        changes += publisher.rewrite_frontmatter(item, run_id)
                    except PublishError as exc:
                        log.warning("repair %s/%s: %s", src.id, stable_id, exc)
                        manifest.set_verdict(src.id, stable_id, Verdict.MAYBE_CHANGED)
                continue
            try:
                redone = _republish_from_cache(config, manifest, publisher, cache, item=item, run_id=run_id)
            except (AgentSyncError, OSError) as exc:
                log.warning("repair %s/%s from cache failed: %s", src.id, stable_id, exc)
                redone = None
            if redone is None:
                manifest.set_verdict(src.id, stable_id, Verdict.MAYBE_CHANGED)
                log.warning("repair %s/%s: pages damaged; queued for re-fetch", src.id, stable_id)
            else:
                changes += redone
    if config.layout.mirror.is_dir():
        owned = {o.output_path for o in manifest.iter_outputs()} | _kept_pages(config, manifest)  # P117
        for rel in unowned_mirror_pages(config, frozenset(owned)):
            page = repo / rel
            level = logging.DEBUG if quiet else logging.WARNING
            log.log(level, "repair: removing orphan mirror page %s", rel)
            if orphaned is not None:
                orphaned.append(rel)
            if notices is not None and _deletion_notice(page):
                notices.add(rel)
            page.unlink()
            sidecars = page.with_suffix(".files")
            if sidecars.is_dir() and not sidecars.is_symlink():
                shutil.rmtree(sidecars)
    return changes


def recover(
    config: Config, manifest: Manifest, *, orphaned: list[str] | None = None, notices: set[str] | None = None
) -> RecoveryAction:
    """Compare manifest tree_sha / pending cursors with git HEAD and repair (design 4.7 recovery).

    - HEAD's tree differs from ``tree_sha`` and HEAD carries the ``Agentsync-Run`` trailer of the run that
      staged the pending cursors (or of the run that crashed): the commit landed, so promote -> ADOPT_PENDING.
    - HEAD's tree differs for any other reason (a manual commit or reset, a lost ``set_tree_sha``): restore
      the generated paths to HEAD and re-publish every page the manifest owns -> RESET_GENERATED.
    - Otherwise pending cursors left by a dead run are discarded -> DISCARD_PENDING; after a crash (a runs
      row still 'running') the mirror is verified against the manifest either way.

    A new manifest (no runs, no tree) over a HEAD with a tree is the person's new start, once
    heartbeat.json is aside (``doctor.LOST_MANIFEST_FIX``): its reset says each line at DEBUG, and the orphan
    pages it removes (every existing one) go in ``orphaned`` for the CLI's one plain note, the deletion
    notices among them in ``notices`` too (B13 round 27 P116); the run says each
    it did not write back as a WARNING (B13 round 25 D40: not every one comes back). An existing manifest
    whose tree disagrees with HEAD keeps its WARNINGs (B13 round 24 B37: 28 WARNING lines, 24 of them pages
    the same run wrote back, and no plain line).
    """
    repo = config.docs_repo
    runs = manifest.last_runs(1)
    crashed = runs[0][0] if runs and runs[0][2] == "running" else None
    pending = [
        c
        for s in config.sources
        if (c := manifest.get_cursor(s.id)) is not None and c.pending is not None and c.pending_run_id
    ]
    pending_runs = sorted({c.pending_run_id for c in pending if c.pending_run_id is not None})
    head_tree = gitops.head_tree_sha(repo)
    stored = manifest.tree_sha()
    new_manifest = not runs and stored is None and head_tree is not None
    said = logging.DEBUG if new_manifest else logging.WARNING
    now_iso = _iso(datetime.now(UTC))
    action = RecoveryAction.NONE
    repair = crashed is not None
    # The HEAD trailer only matters when there is a pending cursor or a crashed run to attribute it to.
    head_run = _head_run_id(repo) if head_tree is not None and (pending_runs or crashed) else None
    if head_run is not None and head_run in pending_runs:
        # The commit of the run that staged these cursors landed (crash after commit, before promotion).
        promoted = manifest.promote_cursors(head_run, now_iso)
        log.warning("recover: commit of run %d landed; promoted cursors of %s", head_run, promoted)
        for run in pending_runs:
            if run != head_run:
                manifest.discard_pending(run)
        if head_tree is not None and head_tree != stored:
            manifest.set_tree_sha(head_tree)
        action = RecoveryAction.ADOPT_PENDING
    elif head_tree is not None and head_tree != stored:
        for run in pending_runs:
            manifest.discard_pending(run)
        if head_run is not None and head_run == crashed:
            log.warning("recover: commit of crashed run %d landed; recording its tree", head_run)
            action = RecoveryAction.ADOPT_PENDING
        else:
            log.log(said, "recover: HEAD tree differs from the manifest's; resetting generated paths")
            gitops.restore_generated(repo, quiet=new_manifest)
            action = RecoveryAction.RESET_GENERATED
            repair = True
        manifest.set_tree_sha(head_tree)
    elif pending_runs:
        for run in pending_runs:
            manifest.discard_pending(run)
        log.warning("recover: discarded pending cursors of dead run(s) %s", pending_runs)
        action = RecoveryAction.DISCARD_PENDING
    if crashed is not None:
        landed = gitops.head_sha(repo) if head_run == crashed else None
        manifest.finish_run(crashed, status="aborted", commit_sha=landed, counts={})
    if repair:
        run_for_repair = crashed if crashed is not None else (runs[0][0] if runs else 0)
        changes = _repair_outputs(
            config, manifest, run_for_repair, orphaned=orphaned, notices=notices, quiet=new_manifest
        )
        log.log(said, "recover: verified mirror against the manifest (%d page change(s))", len(changes))
    return action


# ---------------------------------------------------------------------------------------------------------
# the cycle
# ---------------------------------------------------------------------------------------------------------


def _blank_png() -> bytes:
    """A white 64 x 64 PNG: an image any working helper answers for (it holds no text)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    side = 64
    head = chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 0, 0, 0, 0))
    pixels = chunk(b"IDAT", zlib.compress((b"\x00" + b"\xff" * side) * side))
    return b"\x89PNG\r\n\x1a\n" + head + pixels + chunk(b"IEND", b"")


_SOURCE_FOLDER_WORD = "<source folder>"
"""What a configured source's folder, or the cloud provider folder holding it, becomes in a docs-repo commit
body (B13 round 35 C934, ruling 103)."""


def _lexical_spellings(path: Path) -> list[str]:
    """``path`` as written, as ``repr`` prints it and as ``repr`` prints it inside single quotes (the forms of
    ``convert._common.spellings``), and the same for its other ``~/Library/CloudStorage`` prefix
    (:func:`agentsync.paths.cloud_storage_roots`, which resolves only that folder and its ancestors), read
    lexically: nothing inside a File Provider tree is touched, where an lstat may wait on a privacy prompt
    (B13 round 36 C1025)."""
    forms = [path]
    roots = cloud_storage_roots()
    for root in roots:
        if is_under(path, root):
            rel = expand(path).relative_to(root)
            forms += [other / rel for other in roots if other != root]
    found: list[str] = []
    for form in forms:
        plain = str(form)
        for spelling in (repr(plain)[1:-1], repr(plain + '"')[1:-2], plain):
            if spelling not in found:
                found.append(spelling)
    return found


def _source_folder_spellings(sources: Iterable[SourceConfig]) -> list[str]:
    """Every spelling (:func:`_lexical_spellings`) of each configured source's ``path`` and of the cloud
    provider folder holding it (``cloud_provider_root``, lexical too), longest first, so a source's own path
    is cut before the provider folder it sits in (B13 round 35 C934). Lexical, never a resolve inside the
    tree, so a held privacy prompt cannot hold the commit (B13 round 36 C1025)."""
    found: set[str] = set()
    for src in sources:
        if src.path is None:
            continue
        paths = [src.path]
        provider = cloud_provider_root(src.path)
        if provider is not None:
            paths.append(provider)
        found.update(sp for path in paths for sp in _lexical_spellings(path) if len(sp) > 1)
    return sorted(found, key=len, reverse=True)


def _committed_alarm(alarm: str, spellings: Sequence[str]) -> str:
    """``alarm`` as a docs-repo commit body carries it: each source folder spelling as
    :data:`_SOURCE_FOLDER_WORD`, then the home folder as ``~`` (``_homeless``). An alarm names a source's
    absolute path (``source root <path> has zero children``, ``sentinel ... missing under <path>``, ``a walk
    under <provider folder>``), which holds the login and the organisation; the note's ``<id>:`` prefix
    already names the source. Only the commit body is cut: ``acc.alarms``, the terminal, STATE.md and the
    carried alarms keep the full path (B13 round 35 C934, ruling 103). Run before ``commit_body`` collapses
    whitespace, so a path holding two spaces still matches."""
    for spelling in spellings:
        alarm = alarm.replace(spelling, _SOURCE_FOLDER_WORD)
    return convert_common._homeless(alarm)


class _CycleOcr(OcrEngine):
    """The OCR engine of one cycle: the engine found on this Mac, adding up the seconds its helper ran. Every
    converter of the cycle reads through it, so ``spent_s`` is all the OCR the cycle did; a conversion the
    cache served never reaches it.

    A read that fails says nothing yet about whose failure it is.  So the helper is then handed a blank
    image (``_OCR_CANARY``): when it fails on that too (it may not be run, it was removed, it crashes on
    everything), the failure is no file's, ``down`` is set, and the helper is not run again in this cycle.
    The cycle converts without it from there on and counts no file's re-read against the file."""

    spent_s = 0.0
    down = False

    def read(
        self, images: Sequence[Path], *, work_dir: Path, budget_s: float, frames: int = 1
    ) -> list[tuple[OcrImage, ...]]:
        """As ``OcrEngine.read``; the seconds it took, whether or not it worked, are added to ``spent_s``.
        OcrError at once when the helper is ``down``."""
        if self.down:
            raise OcrError("the OCR helper is not run again in this cycle")
        start = _ocr_clock()
        try:
            return super().read(images, work_dir=work_dir, budget_s=budget_s, frames=frames)
        except OcrError:
            self.down = not self._reads_a_blank_image(work_dir)
            if self.down:
                log.warning("%s", _OCR_DOWN, extra={ECHOED_WHEN: "alarm"})
            raise
        finally:
            self.spent_s += _ocr_clock() - start

    def _reads_a_blank_image(self, work_dir: Path) -> bool:
        canary = work_dir / _OCR_CANARY
        try:
            canary.write_bytes(_blank_png())
            super().read([canary], work_dir=work_dir, budget_s=_OCR_CANARY_S)
        except (OcrError, OSError):
            return False
        finally:
            with contextlib.suppress(OSError):
                canary.unlink()
        return True


def _cycle_ocr_state(config: Config) -> tuple[_CycleOcr | None, str]:
    """The engine one cycle converts with, or None (no helper is built, ``[convert] ocr = false`` or
    ``AGENTSYNC_OCR=0``), beside the helper's state from the same one look
    (``ocr.engine_state``, which never compiles and never raises: one ``--version`` run): ``failed`` tells a
    helper that fails (a failed build, an untrusted helper, or one that does not answer ``--version``) from no
    converter at all (B13 round 36 C1101; one wording, round 37 C1271)."""
    looked = ocr.engine_state(config.convert, config.cache_dir)
    found = looked.engine
    if found is None:
        return None, looked.state
    engine = _CycleOcr(
        found.helper, name=found.name, revision=found.revision, helper_version=found.helper_version
    )
    return engine, looked.state


def _cycle_media(config: Config, engine: OcrEngine | None) -> MediaEngine | None:
    """The media helper one cycle reads recordings with, or None.  Looked for only beside an OCR ``engine``
    (spec S0 rule 1: a recording is read by both), through ``media.engine``, which never compiles and never
    raises; it answers None under ``[convert] recordings = false``."""
    if engine is None or not config.convert.recordings:
        return None
    return media.engine(config.convert, config.cache_dir)


def _cycle_speech(config: Config, engine: MediaEngine | None) -> SpeechEngine | None:
    """The speech engine one cycle reads a recording's sound with, or None.  Looked for only beside a media
    ``engine`` (speech is off whenever the media helper is), through ``speech.engine``, which never compiles,
    never raises and is where the model folders' digests are taken, once a cycle."""
    if engine is None:
        return None
    return speech.engine(config.convert, config.cache_dir)


def _cycle_registry(
    config: Config,
    policy: PolicyConfig,
    engine: OcrEngine | None,
    found: MediaEngine | None,
    pieces: PieceStore,
    *,
    speech: SpeechEngine | None = None,
) -> Registry:
    """``Registry.default`` with the cycle's engines.  The media helper, the piece store and the speech
    engine go in only beside a media helper: without one the registry is the one a Mac without recordings
    has."""
    if found is None:
        return Registry.default(config.convert, policy=policy, ocr=engine)
    extra: dict[str, Any] = {"media": found, "pieces": pieces, "speech": speech}
    return Registry.default(config.convert, policy=policy, ocr=engine, **extra)


_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
"""The content hash of a zero-byte file, whose conversion never reads or writes the converter cache
(C1466)."""
_ROW_TALLY_KEYS = (
    "converted",
    "converted_failed",
    "converted_unreadable",
    "converted_seen",
    "converted_again",
    "converter_waiting",
    "rescreened",
    "rescreened_unchanged",
    "rescreened_reader",
    "cache_recorded",
    "cache_served",
)
"""``_Cycle._tally``'s conversion keys one row's conversion moves, kept and put back with
:meth:`_SourceAcc.row_counts`.  Never the OCR tallies (``ocr_*``): a helper failure or an OCR outage seen
during the read is a fact about the run, and putting the whole Counter back would hide it (C2923)."""


@dataclass(frozen=True, slots=True)
class _RowBooks:
    """What one row's conversion moves in the cycle's own books that a manifest savepoint cannot roll back
    (``_Cycle._row_books``; B13 round 45 C2923, ruling 196): ``read again``'s first-read and kept counters,
    the source's :meth:`_SourceAcc.row_counts`, the run tally's :data:`_ROW_TALLY_KEYS`, and whether the row
    was in ``_converted_ok``, ``_waiting_ids`` and ``_credential_counted``."""

    reread: tuple[int, int]
    acc: tuple[int, ...]
    tally: tuple[int, ...]
    member: tuple[bool, ...]


@dataclass(slots=True)
class _SourceAcc:
    """Mutable per-source accumulator for one cycle (becomes a SourceReport)."""

    src: SourceConfig
    pass_kind: PassKind | None = None
    enumeration_complete: bool = False
    counts: Counter[Verdict] = field(default_factory=Counter)
    materialised_bytes: int = 0
    # the stable ids left for a later run, and those of them online-only; counted while still DEFERRED (O50)
    deferred_ids: set[str] = field(default_factory=set)
    deferred_online_ids: set[str] = field(default_factory=set)
    # the stable ids whose fetch raised (each with its error line); counted while still ERROR (C3721)
    unopened_ids: set[str] = field(default_factory=set)
    absent_marked: int = 0
    absent_removed: int = 0
    converted: int = 0
    unreadable: int = 0
    conversion_failed: int = 0
    converter_waiting: int = 0  # a converter that could not start read nothing (B13 round 18 V13)
    refused: int = 0
    withheld_read: int = 0
    label_unreadable: int = 0  # of refused: a label rule refused it, its label unreadable (C326)
    credential_stubbed: int = 0  # of unreadable: a page the secret scan stubbed this run (C145)
    refused_unread: int = 0
    withheld_unread: int = 0
    ocr_unread: int = 0  # of refused_unread's kind: an image waiting on a helper that fails (C1101)
    breaker_tripped: bool = False
    live_rows: int = 0
    staged_cursor: bool = False
    skipped_reason: str | None = None
    alarms: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    auth_required: bool = False
    failed: bool = False
    escalations: Counter[str] = field(default_factory=Counter)  # files, removed, queued: one alarm (G38)
    # stable id -> the verdict it is counted under now: phase 1's, then each later settle's (B13 round 12 N50)
    counted_as: dict[str, Verdict] = field(default_factory=dict)
    created: set[str] = field(default_factory=set)  # the stable ids phase 1 counted as CREATED (N39)

    def row_counts(self) -> tuple[int, ...]:
        """The counts one row's conversion moves (``_Cycle._after_fetch``, ``_count_credential``): what
        ``_Cycle._row_books`` keeps before a row's savepoint and ``_restore_row_books`` puts back, through
        :meth:`set_row_counts`, when it rolls back (B13 round 45 C2923, ruling 196).  Never ``alarms``: an
        alarm raised during the read is a fact about the run.  Attributes, never their names as strings: the
        setup report's hold-word scan reads every literal under src (C502)."""
        return (
            self.converted,
            self.unreadable,
            self.conversion_failed,
            self.refused,
            self.withheld_read,
            self.label_unreadable,
            self.converter_waiting,
            self.credential_stubbed,
        )

    def set_row_counts(self, counts: tuple[int, ...]) -> None:
        """Put back what :meth:`row_counts` returned, in its order."""
        (
            self.converted,
            self.unreadable,
            self.conversion_failed,
            self.refused,
            self.withheld_read,
            self.label_unreadable,
            self.converter_waiting,
            self.credential_stubbed,
        ) = counts

    def settle(self, stable_id: str, verdict: Verdict) -> None:
        """Count a file under its final verdict, once: each settle moves the file's count from the verdict it
        was counted under, phase 1's or an earlier settle's, to ``verdict`` (B13 round 11 M48: a new file read
        ``changed=1, created=1``, as if two). The last settle wins: a new file settled CHANGED and then
        refused, failed or quarantined by ``_publish``, or deferred and then read in the same cycle, counts
        once (round 12 N30, N50). A file no later phase settles keeps phase 1's verdict."""
        prev = self.counted_as.get(stable_id)
        if prev is not None:
            self.counts[prev] -= 1
            if self.counts[prev] <= 0:
                del self.counts[prev]
        self.counts[verdict] += 1
        self.counted_as[stable_id] = verdict

    @property
    def deferred(self) -> int:
        """Files left for a later run: those deferred this cycle that no later settle read (B13 round 13
        O50: a recording deferred and then read in the same cycle still read ``1 deferred``). Keyed by stable
        id, so a file deferred twice counts once."""
        return sum(1 for sid in self.deferred_ids if self.counted_as.get(sid) is Verdict.DEFERRED)

    @property
    def deferred_online_only(self) -> int:
        """Of :attr:`deferred`: the files whose reading needs a download."""
        return sum(1 for sid in self.deferred_online_ids if self.counted_as.get(sid) is Verdict.DEFERRED)

    @property
    def new(self) -> int:
        """Of the CHANGED count: files phase 1 counted as CREATED (B13 round 12 N39: a new file read
        ``changed=1`` and nothing said it was new)."""
        return sum(1 for sid in self.created if self.counted_as.get(sid) is Verdict.CHANGED)

    @property
    def unopened(self) -> int:
        """Files whose fetch raised this run and that no later settle read: not opened, so no page (B13 round
        49 C3721). A vanished file (no error line) and a failed conversion (the split's ``failed``) are not in
        it."""
        return sum(1 for sid in self.unopened_ids if self.counted_as.get(sid) is Verdict.ERROR)

    def report(self, cursor_advanced: bool) -> SourceReport:
        """Freeze into the model's SourceReport."""
        return SourceReport(
            source_id=self.src.id,
            kind=self.src.kind,
            pass_kind=self.pass_kind,
            enumeration_complete=self.enumeration_complete,
            counts=dict(sorted(self.counts.items(), key=lambda kv: kv[0].value)),
            materialised_bytes=self.materialised_bytes,
            deferred=self.deferred,
            breaker_tripped=self.breaker_tripped,
            cursor_advanced=cursor_advanced,
            skipped_reason=self.skipped_reason,
            alarms=tuple(self.alarms),
            errors=tuple(self.errors),
            converted=self.converted,
            deferred_online_only=self.deferred_online_only,
            absent_marked=self.absent_marked,
            absent_removed=self.absent_removed,
            unreadable=self.unreadable,
            conversion_failed=self.conversion_failed,
            refused=self.refused,
            withheld_read=self.withheld_read,
            label_unreadable=self.label_unreadable,
            credential_stubbed=self.credential_stubbed,
            refused_unread=self.refused_unread,
            ocr_unread=self.ocr_unread,
            withheld_unread=self.withheld_unread,
            new=self.new,
            converter_waiting=self.converter_waiting,
            unopened=self.unopened,
        )


class _Cycle:
    """State of one run_cycle call (one instance per cycle)."""

    def __init__(
        self,
        config: Config,
        manifest: Manifest,
        *,
        mode: CycleMode,
        selected: Sequence[SourceConfig],
        clock: Callable[[], datetime],
        lock: SingleWriterLock,
        broke_stale: bool,
        client: GraphClient | None,
        client_problem: str | None,
        budget_bytes: int | None,
        forced_paths: dict[str, set[str]],
        accept_deletions: frozenset[str],
        auth: MsalAuth | None = None,
        stale_backups: Sequence[Path] = (),
        settle_inbox: bool = False,
        recordings: _RecordingRun = "none",
    ) -> None:
        self.config = config
        self.manifest = manifest
        self.mode = mode
        self.selected = selected
        self.clock = clock
        self.lock = lock
        self.broke_stale = broke_stale
        self.client = client
        self.client_problem = client_problem
        self.budget_bytes = budget_bytes
        self.forced_paths = forced_paths
        self.accept_deletions = accept_deletions
        self.repo = config.docs_repo
        self.dry = mode is CycleMode.DRY_RUN
        self.auth = auth
        self.stale_backups = tuple(stale_backups)  # pre-v<N> manifest copies older than this cycle
        self.settle_inbox = settle_inbox  # interactive sync: inboxes wait for settling files (N4)
        # ~/Library/CloudStorage/<provider> folders a walk timed out in this cycle: every other source under
        # one would wait on the same privacy prompt, so they are not read either (field N8)
        self.held_clouds: set[Path] = set()
        # [policy] (sources.toml + policy.toml): a broken policy raises ConfigError (exit 78), never "allow"
        self.publisher = Publisher(config, manifest, clock=clock)
        # The OCR engine is looked for once per cycle, here, and never under a dry run: looking runs the
        # helper's --version. Without one every converter is what it was before OCR existed.
        self.ocr, ocr_state = (None, "") if self.dry else _cycle_ocr_state(config)
        self.publisher.images_readable = self.ocr is not None
        # a helper that fails: an image's stub says so, never "no converter" (C1101, C1271)
        self.publisher.ocr_down = ocr_state == "failed"
        # a pending recording waits on the OCR helper alone only when the media helper is ready: one look
        # (its --version), nothing registered; otherwise its stub keeps "no converter" (B13 round 37 C1268)
        self.publisher.recordings_wait_ocr = (
            self.publisher.ocr_down
            and config.convert.recordings
            and media.probe(config.convert, config.cache_dir)[0] == "ready"
        )
        # The media helper likewise (its --version runs), beside an OCR engine only; the piece store is a
        # folder of the cache, created when a piece is first stored.
        self.media = _cycle_media(config, self.ocr)
        # The speech engine likewise, beside the media helper only; its model digests are taken here.
        self.speech = _cycle_speech(config, self.media)
        self.pieces = PieceStore.under(config.cache_dir)
        self.registry = _cycle_registry(
            config, self.publisher.content_policy, self.ocr, self.media, self.pieces, speech=self.speech
        )
        self.cache = ConverterCache(config.cache_dir)
        # the action keys whose conversion this run stored: a serve of one is no serve across runs, even
        # when an earlier run's row (an uncached rejection) made the cache index row (B13 round 49 C3649)
        self._cache_stored: set[str] = set()
        self.gov = governance.load_governance(config.config_path)
        self.suppressions = governance.load_suppressions(config.state_paths.root)
        # what the audit trail records as purged, kept out though the list lost it (B13 round 29 C172)
        self.audited = governance.audited_suppressions(config.state_paths.root)
        self.staging = config.state_paths.staging
        self.run_id = 0
        self.changes: list[MirrorChange] = []
        self._recorded = 0  # how many of self.changes are durable in run_changes
        self.ok_pages: set[str] = (
            set()
        )  # mirror pages + sidecars written this cycle with content (secret scan)
        self.stub_pages: set[str] = set()  # stub pages written this cycle (metadata only: name, path)
        self.sidecar_page: dict[str, str] = {}  # sidecar path -> its page (a hit there stubs the page)
        self._once: set[tuple[str, str]] | None = None  # ``_once_credential``
        self._published_pages: set[str] = set()  # the pages (not sidecars) that rescan added, as committed
        self._history_hits: set[tuple[str, str]] = set()  # rescan: rewritten items whose HEAD text hits
        self.archive_pages: set[str] = set()  # rescan: archive/ pages and their sidecars (no output rows)
        self._archive_ids: dict[str, tuple[str, str]] = {}  # archive/ page -> its frontmatter's ids
        self.findings: list[LintFinding] = []
        self.heartbeat_refused: PermissionError | None = None  # said once, by the CLI (A1, A34, A84)
        self.new_manifest_pages = 0  # the mirror pages a new manifest started over (B13 round 24 B37)
        self._orphans_gone: list[str] | None = None  # of those, the ones this run did not write back (E10)
        self._fresh_notices: set[str] = set()  # those pages that were deletion notices (P116)
        self._notices_gone: list[str] = []  # of the pages not written back, the deletion notices (P116)
        # earlier blocked runs' changes this run's commit holds, and those runs (B13 round 47 C3228)
        self._carried: list[MirrorChange] = []
        self._carried_runs: list[int] = []
        self._carried_failed_runs: list[int] = []
        # each carried change with the runs it passed through, and each run's cause (C3444, C3445)
        self._carried_through: list[tuple[MirrorChange, frozenset[int]]] = []
        self._carried_causes: dict[int, str] = {}
        self._commit_view: list[MirrorChange] = []  # the subject's changes, netted against HEAD (C3443)
        self._gate_blocked = False  # the land gate held this run's commit (B13 round 47 C3227)
        self._cycle_failed = False  # the cycle raised (B13 round 48 C3416, ruling 222; round 49 C3614)
        self._landed_sha: str | None = None  # this run's commit, the moment it lands (B13 round 49 C3642)
        self._commit_holds_mirror = False  # this run's commit holds a mirror/ path (C3228)
        # per source: the stable ids and paths its walk withheld as still settling, and the pages a new start
        # kept for them (P117)
        self._withheld: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        self._kept_settling: list[str] = []
        self._swept: set[str] = set()  # kept pages this run's complete passes removed, said there (P117)
        # the pages recovery's repair removed (no output row owns them), the committed pages a redaction
        # moved off a credential-bearing name, and the pages put back from HEAD per source (C3534)
        self._recovered_orphans: set[str] = set()
        self._redacted_gone: set[str] = set()
        self._hand_deleted: dict[str, set[str]] = {}
        # the owned pages HEAD never held that the last _unsaid_deletions found missing (B13 round 50 C3912)
        self._unheld_missing: set[str] = set()
        self._rebuilt_unheld: set[str] = set()  # those the put-back rebuilt: the commit adds them (C3912)
        self._fresh_orphans: list[
            str
        ] = []  # those pages, each said at DEBUG: any not written back is a WARNING
        self.accs: dict[str, _SourceAcc] = {}
        self.shard_sources: set[str] = set()  # sources whose committed shard changed this cycle
        self.retention_lines: list[str] = []  # STATE.md "## Retention" (compaction ran / held / failed)
        # KISS K06: the automatic checkpoint's outcome (CycleReport.checkpoint and its companions)
        self.checkpoint: str | None = None
        self.checkpoint_detail = ""
        self.checkpoint_blockers: tuple[LintFinding, ...] = ()
        self.snapshot_tag: str | None = None
        # files converted before a capability this install has, read again once (CONTRACTS.md 16.27)
        self._capability: str | None = None  # what a re-read looks for (``_capabilities``), worked out once
        self._rereads: dict[str, _Rereads] = {}  # per source: its record, read once and kept current
        self._reread_others: dict[str, set[str]] = {}  # per source: the ids its other record holds
        self._queue_targets: dict[str, list[tuple[str, str, str | None, str]]] = {}
        self._reread_waits: set[str] = set()  # sources with a stub whose converter cannot start yet (U3)
        # per source: those stubs' targets, which _reread_source counts as reread_waits (B13 round 18 V57)
        self._reread_wait_targets: dict[str, set[tuple[str, str, str | None, str]]] = {}
        self._reread_waiting = 0  # files whose re-read waits for a converter that cannot start (V57)
        self._reread_streak = 0  # re-reads that failed in a row
        self._reread_s = 0.0  # seconds spent reading files again
        self._cannot_run: dict[int, bool] = {}  # per converter: its version cannot be read this cycle
        self._cannot_run_why: dict[int, BaseException] = {}  # and why not, as this cycle reads it (W51)
        self._waiting_ids: set[tuple[str, str]] = set()  # stubs counted as waiting in this cycle (W2)
        # converted OK and counted in N this cycle; a credential stub of one joins U once (B13 round 29 C145)
        self._converted_ok: set[tuple[str, str]] = set()
        self._credential_counted: set[tuple[str, str]] = set()
        self._rescreen_stubs: dict[str, set[str]] | None = None  # _RESCREEN_STUBS_META, read once (Y73)
        self._rescreen_stubs_moved = False  # a conversion took one out: stored after its source's pass
        self._reader_keys: dict[str, set[str]] | None = None  # _RESCREEN_READER_META, read once (C518)
        self._reader_keys_moved = False  # a conversion took one out: stored after its source's pass
        self._convert_retries: dict[str, dict[str, tuple[str, int]]] = {}  # per source: _RETRY_META
        self._reread_n = 0  # files read again
        self._reread_first = 0  # of those, bytes read for the first time: counted as converted too (Q28)
        self._reread_kept = 0  # of those, the ones whose conversion failed: their page is as it was
        self._reread_left = 0  # files still to read again, over the sources this cycle looked at
        self._reread_options = 0  # of those, files whose pages were built under other options (C2021)
        self._drift: dict[tuple[str, str], frozenset[str]] | None = None  # _drift_hashes, once a cycle
        self._drift_run: int | None = None  # _drift_since, once a cycle
        self._reread_looked = False  # a source's record was brought up to date (``_reread_source``)
        # what this run did, as counts for its run record (``_run_tally``, CONTRACTS.md 16.28): never a name
        self._tally: Counter[str] = Counter()
        # the rows the upgrade's one-time retry moved (``Manifest.retry_settled_failure_rows``): the report
        # counts those this run made current, for the sync's note alone (B13 round 21 Y28)
        self._legacy_moved: list[tuple[str, str]] = []
        self._policy_rescreened = False  # a [policy] change marked the label-capable rows this run
        # the stubs whose reason an older build wrote a path into: those this run queued for their one-shot
        # re-read (``_queue_path_stubs``) and those it read again (``_retries``), counted for the sync's notes
        # and the run record, never named (B13 round 30 C362, C327)
        self._path_queued: set[tuple[str, str]] = set()
        self._path_reread: set[tuple[str, str]] = set()
        # the recording pass (spec S0 rules 3 to 8): who reads, what the queues left it, what it knows
        self.recordings: _RecordingRun = "none" if self.dry else recordings
        self._recording_queue: dict[str, list[str]] = {}  # per source: the recordings its queue deferred
        self._recording_arms: dict[str, SourceArm] = {}  # per source whose queue ran: its arm
        self._recording_records: dict[str, _Recordings] = {}  # per source: its record, read once
        self._in_recording_pass = False  # ``_after_fetch`` converts with the whole registry, never past OCR
        self._whole_registry = False  # so does an empty recording's read in a queue (``_empty_recording``)
        self._media_down = False  # the media helper stopped answering --version in this cycle

    # ---- time ---------------------------------------------------------------------------------------------
    def now(self) -> datetime:
        """Current time (UTC) from the injected clock."""
        return self.clock().astimezone(UTC)

    def today(self) -> str:
        """UTC date for tombstones and the changelog."""
        return self.now().date().isoformat()

    # ---- top level ----------------------------------------------------------------------------------------
    def run(self) -> CycleReport:
        """Run the cycle body; the caller holds the lock."""
        if self.dry:
            return self._run_dry()
        gitops.ensure_repo(self.repo)
        last = self.manifest.last_runs(1)
        crashed = last[0][0] if last and last[0][2] == "running" else None
        fresh = not last and self.manifest.tree_sha() is None  # a new manifest: a quiet reset (B37)
        orphaned: list[str] = []
        notices: set[str] = set()
        recovery = recover(self.config, self.manifest, orphaned=orphaned, notices=notices)
        if recovery is not RecoveryAction.NONE:
            log.log(logging.DEBUG if fresh else logging.WARNING, "recovery: %s", recovery.value)
        self.new_manifest_pages = len(orphaned) if fresh else 0
        self._recovered_orphans = set(orphaned)
        self._fresh_orphans = orphaned if fresh else []
        self._fresh_notices = notices if fresh else set()
        self._refuse_vanished_sources()
        # a new manifest over a repo that names runs continues their numbers (E9), and so does one restored
        # from an older copy (P137); seed_run_sequence never lowers the sequence
        if not last or _recorded_run_hint(self.config) > last[0][0]:
            high = _highest_recorded_run(self.config)
            self.manifest.seed_run_sequence(high)
            if last and high > last[0][0]:  # E9's new start stays quiet (B37); a jump says why (C3540)
                log.warning(
                    "run numbers continue after run %d, %s (the manifest's last run was %d)",
                    high,
                    _where_run_recorded(self.config, high),
                    last[0][0],
                )
        self.run_id = self.manifest.begin_run(self.mode, host=socket.gethostname(), pid=os.getpid())
        if crashed is not None:
            self._carry_crashed_changes(crashed)
        commit_sha: str | None = None
        status = "ok"
        blocked = False
        try:
            fp_changed = set(self.manifest.sync_sources(self.config.sources))
            for sid in sorted(fp_changed):  # until one complete pass, which judges each absent file
                self.manifest.set_meta(_SCOPE_CHANGE_META + sid, str(self.run_id))
            self._note_roots(fp_changed)
            self._check_policy_change()
            self._check_label_reader()
            lints.remember_gitleaks()  # before the identity: a LaunchAgent run then uses this run's gitleaks
            self._check_secret_rules()
            self.publisher.ensure_scaffold()
            self._rerender_stubs()
            self._fold_unavailable_reasons()
            self._legacy_moved = self.manifest.retry_settled_failure_rows(
                CONVERSION_FAILED, retried_meta=_RETRY_META, done_key=_RETRY_LEGACY_META
            )
            if moved := len(self._legacy_moved):  # one line, and a count: never a name
                log.info("%d failed conversion(s) an older build settled are tried again", moved)
                # and the sync's note, and the run record's count the report reads (B13 round 19 W18)
                self._tally["legacy_retried"] = moved
                # of those, the ones whose stored reason named a folder, read before a conversion rewrites it:
                # the legacy retry took them before the path re-read could (B13 round 31 C506)
                self._tally["legacy_pathed"] = sum(
                    1
                    for sid, stable in self._legacy_moved
                    if (row := self.manifest.get_item(sid, stable)) is not None
                    and self._names_a_path(row.state_reason or "")
                )
            self._queue_path_stubs()
            self._fold_escaped_reasons()
            self._fold_pathed_reasons()
            _tighten_own_paths(self.config)  # another umask is not ours: no permissions FAIL of its making
            skill.write_skill(self.repo)  # outside the docs repo; a failure is only a warning
            _clear_staging(self.staging)
            arms = build_arms(self.config, self.manifest, self.client)
            settle = SettleBudget() if self.settle_inbox else None  # one wait bound for the whole sync
            for arm in arms.values():
                if isinstance(arm, InboxArm):
                    arm.settle = settle
            for src in self.selected:
                self.lock.beat(f"source:{src.id}")
                self._run_source(src, arms.get(src.id), fp_changed)
                self._flush_changes()
                self._rescreen_stubs_save()
                self._reader_keys_save()
            self._recording_pass()  # after every source's queue and re-reads: nothing waits behind it
            self._flush_changes()
            self._rescreen_stubs_save()
            self._reader_keys_save()
            if self._reread_n:  # one line a cycle, and a count: never a name
                log.info(
                    "%d file(s) converted before a capability this install has were read again; %d of "
                    "them could not be converted and keep the page they had",
                    self._reread_n,
                    self._reread_kept,
                )
            self.lock.beat(LockStage.SECRETS)
            rescan = bool(self.manifest.get_meta(_SECRET_RESCAN_META))
            if rescan:  # the secret-scan rules moved: every published page is scanned again too
                self._add_published_pages()
            self._quarantine_secrets()
            if rescan:
                self.manifest.set_meta(_SECRET_RESCAN_META, "")
            self._count_orphans_removed()
            self.changes = _one_change_per_page(self.changes)
            self._flush_changes(rewrite=True)
            self.lock.beat(LockStage.CURATE)
            pre_head, session_pages = self._session_topic_pages()  # before this run's banner rewrites
            self._curate()
            self.lock.beat(LockStage.SURFACE)
            statuses = self._statuses(self.config.sources)
            shards = self.publisher.write_manifest_shards([s.id for s in self.config.sources])
            self.shard_sources = {Path(p).stem for p in shards if (self.repo / p).is_file()}
            self.publisher.write_quarantine()
            self.publisher.write_index(statuses)
            if self.changes or self._notices_gone:
                self.publisher.append_changelog(
                    self.run_id,
                    self.today(),
                    self.changes,
                    self._report(None),
                    removed_notices=[(self._page_source(rel), rel) for rel in self._notices_gone],
                    source_ids=self._subject_sources(),
                )
            self.lock.beat(LockStage.LAND_GATE)
            self._put_back_deleted_pages()
            dirty = gitops.has_changes(self.repo)
            if dirty or self.mode is CycleMode.RECONCILE:
                changed_paths = sorted(
                    {c.path for c in self.changes} | {c.prev_path for c in self.changes if c.prev_path}
                )
                self.findings += lints.run_land_gate(
                    self.repo, changed_paths, known_secrets=self._cursor_secrets()
                )
            else:  # nothing would land: the gate guards a commit, and a clean tree makes none
                log.info("clean worktree: nothing to land; land gate skipped (RECONCILE always runs it)")
            blocked = any(f.blocking for f in self.findings)
            self._gate_blocked = blocked  # the gate's own block, never a cycle failure's finding (C3227)
            # this run ends without a cycle failure, blocked or not, unless a step below raises with no commit
            # landed (B13 round 49 C3671, ruling 239: never cleared only by a commit)
            self.manifest.delete_meta(CYCLE_FAILURE_META)
            if blocked:
                log.error("land gate blocked the commit: %d blocking finding(s)", self._blocking_count())
                self.manifest.discard_pending(self.run_id)
                self._keep_land_gate_block()  # after the discard, so it cannot drop it (C3531)
                status = "failed"
            else:
                self.manifest.delete_meta(LAND_GATE_BLOCK_META)  # this run ends unblocked (C3531, ruling 223)
                self.lock.beat(LockStage.COMMIT)
                commit_sha = self._commit(statuses, dirty=dirty)
                self._retag_published()
                self.manifest.clear_run_changes(self.run_id)
                self.manifest.promote_cursors(self.run_id, _iso(self.now()))
                self._drop_stale_backups()
                self._checkpoint(pre_head, session_pages)  # before compaction, which remaps its tags
                if self.mode is CycleMode.RECONCILE:
                    removed = self.cache.gc(self.manifest.live_action_keys())
                    if removed:
                        log.info("converter cache: %d dead key(s) removed", removed)
                    self._prune_pieces()
                    self.lock.beat(LockStage.RETENTION)
                    commit_sha = self._retention(commit_sha)
        except Exception as exc:  # a cycle-level failure: nothing is promoted, the report says why
            if commit_sha is None:  # a commit that landed before the raise is still named (C3642 with C3614)
                commit_sha = self._landed_sha
            if _manifest_unreadable(exc):  # the CLI's state line and exit 65, no stack (B13 round 19 W41)
                log.debug("cycle %d: the manifest cannot be read", self.run_id, exc_info=True)
                try:  # best effort: the same file may refuse these too; the runs row then stays running
                    self.manifest.discard_pending(self.run_id)
                    self._after(self._report(commit_sha, promoted=False), "failed", ok_cycle=False)
                except Exception:
                    log.debug("cycle %d: not recorded", self.run_id, exc_info=True)
                raise
            log.exception("cycle %d failed", self.run_id)
            self.manifest.discard_pending(self.run_id)
            message = f"cycle failed: {_one_line(_failure_words(exc))}"
            self.findings.append(LintFinding("CYCLE", "-", message))
            if commit_sha is None:  # status FAILs it until a run ends without one (C3671, ruling 239)
                self._keep_cycle_failure(message)
            # its one record, never read from the finding (C3416), and apart from the landed sha: a raise
            # after the commit landed is both (B13 round 49 C3614 with C3642, ruling 239)
            self._cycle_failed = True
            status = "failed"
            blocked = True
        if status == "ok" and any(a.failed or a.auth_required for a in self.accs.values()):
            status = "partial"
        report = self._report(commit_sha, promoted=not blocked)
        self._after(report, status, ok_cycle=not blocked)
        self._say_orphans_not_written_back()
        report = self._new_start_unsaid(report)
        if self.new_manifest_pages:
            report = dataclasses.replace(
                report,
                new_manifest_pages=self.new_manifest_pages,
                new_manifest_removed=len(self._orphans_gone or []),
                new_manifest_notices=len(self._notices_gone),
                new_manifest_kept=len(self._kept_settling),
            )
        if self.heartbeat_refused is not None:
            return dataclasses.replace(report, heartbeat_refused=self.heartbeat_refused)
        return report

    def _say_orphans_not_written_back(self) -> None:
        """A WARNING for each page a new manifest's reset removed (at DEBUG, B37) that this run did not write
        back: its file gone, a source waiting for sign-in, an online-only file deferred, a run that failed or
        blocked first, or a page whose path changed. B37's quiet reset assumed every one came back, so a
        deleted page was committed with no line above DEBUG (B13 round 25 D40). No cause is named: the same
        state has each of those. A run that failed or blocked before publishing sets the one list here, so
        its WARNINGs, the background job's saved note and the CLI's note read the same pages (B13 round 27
        P45)."""
        if self._orphans_gone is None:
            self._split_gone()
        for rel in self._orphans_gone or []:
            log.warning("repair: removed orphan mirror page %s (not written back by this run)", rel)
        for rel in self._notices_gone:  # no new deletion: its own words (B13 round 27 P116)
            log.warning("repair: removed deletion notice %s (%s)", rel, notice_gone_why())

    def _new_start_unsaid(self, report: CycleReport) -> CycleReport:
        """A new start the background job ran: its note and WARNINGs went only to the poll log, so the
        manifest keeps them (:data:`NEW_START_UNSAID_META`), in the run's own state, never beside the
        heartbeat the new start moved aside. The next foreground run says them once, by a fresh look at each
        page (one a later poll wrote back is not named), as its own note and WARNINGs, and clears the key
        (B13 round 26 E74)."""
        try:
            if self.new_manifest_pages:
                if started_by_our_job(self.config):
                    gone = self._orphans_gone or []  # set by _say_orphans_not_written_back (P45)
                    saved = {
                        "pages": self.new_manifest_pages,
                        "orphans": sorted(gone),
                        "notices": sorted(self._notices_gone),  # said apart (P116)
                        "kept": sorted(self._kept_settling),  # for files still settling (P117)
                    }
                    self.manifest.set_meta(NEW_START_UNSAID_META, json.dumps(saved, sort_keys=True))
                return report
            if started_by_our_job(self.config):
                return report
            raw = self.manifest.get_meta(NEW_START_UNSAID_META)
            if not raw:
                return report
            saved = json.loads(raw)
            self.manifest.set_meta(NEW_START_UNSAID_META, "")
            pages = int(saved.get("pages", 0))
            missing = [rel for rel in saved.get("orphans", []) if not (self.repo / rel).is_file()]
            notices = [rel for rel in saved.get("notices", []) if not (self.repo / rel).is_file()]
            # a fresh look at the kept pages (P117): one still listed is kept; one a complete pass swept as
            # its file had gone is removed; one it found owned was written back
            listed = _kept_pages(self.config, self.manifest)
            kept = [rel for rel in saved.get("kept", []) if rel in listed]
            swept = [
                rel for rel in saved.get("kept", []) if rel not in listed and not (self.repo / rel).is_file()
            ]
        except (AgentSyncError, sqlite3.Error, ValueError, TypeError, AttributeError) as exc:
            log.debug("new start note: %s", exc)
            return report
        for rel in missing:
            log.warning(
                "repair: removed orphan mirror page %s (not written back by the background sync)", rel
            )
        for rel in swept:  # this run's sweep already said those it removed
            if rel not in self._swept:
                log.warning(
                    "repair: removed orphan mirror page %s (kept at the new start; no file holds it now)", rel
                )
        for rel in notices:
            log.warning(
                "repair: removed deletion notice %s (%s; by the background sync)", rel, notice_gone_why()
            )
        if not pages:
            return report
        return dataclasses.replace(
            report,
            new_manifest_pages=pages,
            new_manifest_removed=len(missing) + len(swept),
            new_manifest_notices=len(notices),
            new_manifest_kept=len(kept),
            new_manifest_by_job=True,
        )

    def _not_written_back(self) -> list[str]:
        """The pages a new manifest's reset removed that this run has not written back."""
        return [rel for rel in self._fresh_orphans if not (self.repo / rel).is_file()]

    def _keep_settling(self) -> None:
        """Put back from HEAD each page a new start's reset removed whose file a walk of its source withheld
        as still settling (``sync --mode poll``, a spent settle budget, a future-dated file): the file is
        there, so its page is no deletion, and the next pass would add it back. Matched by the page's own
        frontmatter in HEAD (its source, and its stable id or path). Each kept page is listed under
        :data:`_NEW_START_KEPT_META`, which the source's next complete pass sweeps (B13 round 27 P117)."""
        if not self._withheld or not self._fresh_orphans:
            return
        kept: dict[str, list[str]] = {}
        for rel in self._not_written_back():
            sid = self._page_source(rel)
            held = self._withheld.get(sid)
            if held is None or rel in self._fresh_notices:
                continue
            ids, paths = held
            try:
                data = gitops.file_at(self.repo, "HEAD", rel)
                front, _body = parse_frontmatter(data.decode("utf-8")) if data is not None else ({}, "")
            except (AgentSyncError, FrontmatterError, UnicodeDecodeError):
                continue
            shown = front.get("source_path")
            if front.get("source_id") != sid or not (
                front.get("stable_id") in ids or shown in paths or shown in {redacted_path(p) for p in paths}
            ):
                continue
            kept.setdefault(sid, []).append(rel)
        for sid, rels in sorted(kept.items()):
            sidecars = [PurePosixPath(rel).with_suffix(".files").as_posix() for rel in rels]
            try:
                gitops.restore_from_head(self.repo, [*rels, *sidecars])
            except AgentSyncError as exc:  # the pages stay removed, and are counted so
                log.warning(
                    "repair: the pages of %s's files still settling could not be put back: %s", sid, exc
                )
                continue
            restored = sorted(rel for rel in rels if (self.repo / rel).is_file())
            self.manifest.set_meta(_NEW_START_KEPT_META + sid, json.dumps(restored))
            self._kept_settling += restored

    def _split_gone(self) -> None:
        """Set the one list from a fresh look at the pages not written back, the deletion notices apart."""
        gone = self._not_written_back()
        self._orphans_gone = [rel for rel in gone if rel not in self._fresh_notices]
        self._notices_gone = [rel for rel in gone if rel in self._fresh_notices]

    def _subject_sources(self) -> list[str]:
        """The sources the commit subject and its CHANGELOG line both name: each with a page change, each
        whose committed shard changed (a file kept settling at a new start, a deferred one: its shard lists
        it, so the subject names it, ``tests/test_e2e.py``), and each whose deletion notice was removed (B13
        round 28 I23: the CHANGELOG left out shard-only sources and the subject notice-only ones)."""
        notices = {self._page_source(rel) for rel in self._notices_gone}
        return sorted({c.source_id for c in self.changes} | self.shard_sources | notices)

    def _page_source(self, rel: str) -> str:
        """The source id a mirror page sits under (``mirror`` for one under no configured source)."""
        parts = rel.split("/")
        return parts[1] if len(parts) > 2 and parts[1] in {s.id for s in self.config.sources} else "mirror"

    def _count_orphans_removed(self) -> None:
        """Count each page a new manifest's reset removed and this run did not write back as a deletion of
        its source, once publishing is done: the commit said 0d and the CHANGELOG nothing while the commit
        deleted it (B13 round 26 E10). One list (``_orphans_gone``) feeds the counts, the WARNING and the
        CLI's note, so they never disagree; the pages written back are no change. A page that was already a
        deletion notice is no new deletion: it goes in ``_notices_gone``, said by its own CHANGELOG line,
        commit-body note, WARNING and note clause, never in the ``d`` count (B13 round 27 P116)."""
        self._keep_settling()
        self._split_gone()
        for rel in self._orphans_gone or []:
            self.changes.append(MirrorChange(ChangeOp.DELETED, rel, self._page_source(rel), ""))

    def _session_topic_pages(self) -> tuple[str | None, set[str]]:
        """KISS K06: the pre-run HEAD and the topic pages a session left dirty (uncommitted or untracked),
        taken before this run's curation step so its STALE/RETIRED banner rewrites are not in it; the
        scaffold's seeds (CLAUDE.md, INDEX.md) never are.  ``(None, set())`` before the first commit or on a
        git error: no checkpoint this run."""
        head = gitops.head_sha(self.repo)
        if head is None:
            return None, set()
        try:
            dirty = gitops.paths_changed_since(self.repo, head, ("topics",))
        except AgentSyncError as exc:
            log.warning("checkpoint: cannot list the session's topic pages: %s", exc)
            return None, set()
        pages = {p for p in dirty if p.endswith(".md") and p.rsplit("/", 1)[-1] not in _SEED_PAGE_NAMES}
        return head, pages

    def _checkpoint(self, pre_head: str | None, session_pages: set[str]) -> None:
        """KISS K06, the automatic checkpoint, after this cycle's commit landed: when the session wrote topic
        pages and ``curate.checkpoint_blockers`` is empty, move ``curated`` to the pre-run HEAD (the mirror
        state the session curated against; what this run brought in stays in the next curate-queue) and, with
        ``[governance] archive``, cut a snapshot tag at the new commit (it holds the session's pages).  Its
        own try/except: a tagging failure is a warning and never fails the landed cycle.

        A held or failed checkpoint is remembered (meta ``checkpoint_pending`` = its base), because that sync
        already committed the session's pages and no later run would see them dirty: every later cycle
        retries it, session pages or not, until it advances.  The refresh verdicts are scoped to topic pages
        changed since the BASE, the pending HEAD or else the pre-run HEAD, so a page from a held session stays
        checked and an older page a sync only bannered never holds it."""
        if pre_head is None:
            return
        pending = self._pending_checkpoint(pre_head)
        if session_pages:
            target = pre_head
        elif pending is not None:
            target = pending
        else:
            return
        base = pending if pending is not None else pre_head
        try:
            blockers = curate.checkpoint_blockers(self.repo, since=base)
            if blockers:
                self.checkpoint, self.checkpoint_blockers = "held", tuple(blockers)
                log.warning(
                    "checkpoint held: %s",
                    plural(len(blockers), "curation error"),
                    extra={ECHOED_WHEN: "checkpoint"},
                )
                self._set_pending_checkpoint(base)
                return
            gitops.tag_curated(self.repo, target)
        except Exception as exc:  # the commit already landed: the checkpoint is only a warning
            log.warning("checkpoint not recorded: %s", exc)
            self.checkpoint, self.checkpoint_detail = "failed", _one_line(str(exc) or repr(exc))
            self._set_pending_checkpoint(base)
            return
        self.checkpoint, self.checkpoint_detail = "advanced", target
        log.info("checkpoint advanced: curated at %s", target[:12])
        if pending is not None:
            self._set_pending_checkpoint("")
        if not self.gov.archive:
            return
        try:
            head = gitops.head_sha(self.repo)
            if head is not None:
                self.snapshot_tag = gitops.tag_snapshot(self.repo, head, self.now())
        except Exception as exc:  # e.g. a second snapshot in the same second; the checkpoint itself moved
            log.warning("archive snapshot tag not cut: %s", exc)

    def _pending_checkpoint(self, pre_head: str) -> str | None:
        """The HEAD a held or failed checkpoint would have tagged, or None.  A commit that history
        compaction or a purge rewrote away is no longer an ancestor: retry at the pre-run HEAD instead."""
        try:
            pending = self.manifest.get_meta(_CHECKPOINT_PENDING_META) or None
            if pending is None or gitops.is_ancestor(self.repo, pending, pre_head):
                return pending
        except Exception as exc:  # unreadable: retry at the pre-run HEAD rather than lose it
            log.warning("checkpoint: cannot read the pending checkpoint: %s", exc)
            return pre_head
        log.info("checkpoint: pending %s was rewritten; retrying at %s", pending[:12], pre_head[:12])
        return pre_head

    def _set_pending_checkpoint(self, sha: str) -> None:
        """Record (``sha``) or clear (``""``) the pending checkpoint; a failure is only a warning."""
        try:
            self.manifest.set_meta(_CHECKPOINT_PENDING_META, sha)
        except Exception as exc:
            log.warning("checkpoint: cannot record the pending checkpoint: %s", exc)

    def _drop_stale_backups(self) -> None:
        """Delete the pre-migration manifest copies that existed before this cycle: it committed on the
        migrated database, so the copy has done its job (a copy taken during this cycle waits one more)."""
        for path in self.stale_backups:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("cannot delete the pre-migration manifest copy %s: %s", path, exc)
            else:
                log.info("deleted the pre-migration manifest copy %s", path.name)

    def _retention(self, commit_sha: str | None) -> str | None:
        """Scheduled compaction (C15 section 9 item 39): in a RECONCILE, squash history older than
        ``[governance] history_days`` once it is due; a hold suspends it (STATE.md says which), and
        ``[governance] archive`` turns it off (history is kept)."""
        if self.gov.archive:
            return commit_sha
        try:
            due = governance.compaction_due(self.repo, self.gov, now=self.now())
        except AgentSyncError as exc:
            self.retention_lines.append(f"- compaction check failed: {_one_line(str(exc))}")
            return commit_sha
        if not due:
            return commit_sha
        holds = governance.blocking_holds(
            governance.active_holds(self.config.state_paths.root, self.gov), None
        )
        if holds:
            self.retention_lines += [
                f"- compaction due (history_days {self.gov.history_days}) but SUSPENDED by hold: "
                f"{h.describe()}"
                for h in holds
            ]
            return commit_sha
        try:
            rep = governance.compact_history(self.config, gov=self.gov, lock=False, now=self.now())
        except AgentSyncError as exc:
            log.error("retention compaction failed: %s", exc)
            self.retention_lines.append(f"- compaction FAILED: {_one_line(str(exc))}")
            return commit_sha
        if not rep.verified:
            self.retention_lines.append(
                f"- compaction NOT verified: {plural(len(rep.survivors), 'object')} of the squashed history "
                "can still be read from the docs repo"
            )
        elif rep.squashed:
            self.retention_lines.append(
                f"- compacted {plural(rep.squashed, 'commit')} older than {rep.cutoff} (history_days "
                f"{self.gov.history_days})"
            )
            log.warning("retention: %d commit(s) squashed (cutoff %s)", rep.squashed, rep.cutoff)
        return gitops.head_sha(self.repo) if commit_sha is not None else commit_sha

    def _check_policy_change(self) -> None:
        """Re-screen label-capable files when the effective ``[policy]`` (sources.toml + policy.toml) moved.

        Tightening must refuse (and queue a purge of) files already published under the old rules;
        loosening must re-publish files refused under them.  The fingerprint lives in the manifest's meta
        table; a manifest without one re-screens once when label rules are active."""
        self._rescreen_stubs_load()  # before this cycle's verdicts: a stub that waits no more leaves
        self._reader_keys_load()  # and the reader's record, before a conversion reads its hash again (C518)
        policy = self.publisher.content_policy
        current = policy.fingerprint()
        stored = self.manifest.get_meta(_POLICY_META)
        if stored == current:
            return
        if stored is not None or policy.labels_active:
            self._policy_rescreened = self._queue_rescreen(
                _LABEL_CAPABLE, sorted(label_withheld_suffixes()), "[policy] changed: %d label-capable %s"
            )
        if self._policy_rescreened and self._reader_keys_load():
            # a [policy] re-screen marks the mail too, and the sync line counts it as the rule's (C518)
            self._reader_keys = {}
            self._reader_keys_moved = True
            self._reader_keys_save()
        self.manifest.set_meta(_POLICY_META, current)

    def _check_label_reader(self) -> None:
        """Re-screen every ``.eml`` and ``.msg`` row once when the mail label reader's revision moved
        (``content_policy.LABEL_READER_REVISION``) while a label rule is on: [policy]'s fingerprint does not
        move with the reader, and an unchanged file is never fetched, so a mail an older reader let through
        stayed published (B13 round 30 C404, C360). The revision is written whatever the rule, so an install
        with no rule never pays; a rule set later re-screens through ``_check_policy_change``. Only mail:
        no other reader changed, and a binary ``.msg`` withheld by its name stays as it is.

        While no [policy] re-screen is pending, the rows it marks join ``_RESCREEN_READER_META``, so each is
        counted as the reader's when it is converted, in this sync or a later one (B13 round 31 C518). A
        [policy] re-screen still pending covers the mail already: its marker stays, never overwritten by the
        reader's, and its line keeps counting every label-capable file (C548, C540)."""
        revision = str(content_policy.LABEL_READER_REVISION)
        if self.manifest.get_meta(_LABEL_READER_META) == revision:
            return
        if self.publisher.content_policy.labels_active and not self._policy_rescreened:
            policy_pending = self._policy_pending()
            marked: set[tuple[str, str]] = set()
            self._queue_rescreen(
                _MAIL_SUFFIXES,
                (),
                "the mail label reader changed: %d mail %s",
                pending=None if policy_pending else _READER_RESCREEN + revision,
                marked=marked,
            )
            if marked and not policy_pending:
                keys = self._reader_keys_load()
                for sid, stable in marked:
                    keys.setdefault(sid, set()).add(stable)
                self._reader_keys_moved = True
                self._reader_keys_save()
        self.manifest.set_meta(_LABEL_READER_META, revision)

    def _policy_pending(self) -> bool:
        """Whether a [policy] re-screen is still pending: ``_RESCREEN_META`` holds a fingerprint, not a
        reader's marker, and a label-capable file still waits (a marker a crashed run left with nothing
        behind it is none; B13 round 31 C540)."""
        stored = self.manifest.get_meta(_RESCREEN_META) or ""
        return (
            bool(stored)
            and not stored.startswith(_READER_RESCREEN)
            and self.manifest.pending_named(_LABEL_CAPABLE) > 0
        )

    def _queue_rescreen(
        self,
        suffixes: Sequence[str],
        withheld: Sequence[str],
        said: str,
        *,
        pending: str | None = None,
        marked: set[tuple[str, str]] | None = None,
    ) -> bool:
        """Mark the rows named with one of ``suffixes`` for a re-screen (``Manifest.mark_for_rescreen``, a
        withheld stub of one of ``withheld`` included), keep the stubs it queues for the sync that converts
        them, and log the count (``said``: a format with ``%d`` and the noun's ``%s``; never a name).
        ``pending`` is what ``_RESCREEN_META`` keeps while the re-screen is incomplete (the [policy]
        fingerprint when None); for the label reader's, None while a [policy] re-screen is pending, whose
        marker then stays (B13 round 31 C548). ``marked`` takes the rows marked. Returns whether any row was
        marked."""
        stubs = self._rescreen_stubs_load()
        policy = self.publisher.content_policy
        queued: set[tuple[str, str]] = set()
        reader = said.startswith("the mail label reader")
        count = self.manifest.mark_for_rescreen(
            suffixes, withheld, unread_only=policy.labels_active, queued=queued, marked=marked
        )
        if queued:  # added to what an earlier change queued and no sync has converted yet
            for sid, stable in queued:
                # with no OCR engine an image's stub is no label rule's, and OCR, not this change,
                # converts it once the engine is there
                row = self.manifest.get_item(sid, stable)
                if self.publisher.images_readable or (row is not None and row.name.lower().endswith(".msg")):
                    stubs.setdefault(sid, set()).add(stable)
            self._rescreen_stubs_moved = True
            self._rescreen_stubs_save()
        if count:
            if not (reader and pending is None):  # a pending [policy] marker stays (C548)
                self.manifest.set_meta(_RESCREEN_META, policy.fingerprint() if pending is None else pending)
            log.warning(
                said + " queued for a re-screen",
                count,
                "file" if count == 1 else "files",
                # the reader's is printed only when the sync line names the reader's share (C518)
                extra={ECHOED_WHEN: "reader-rescreen" if reader else "rescreen"},
            )
        return bool(count)

    def _rerender_stubs(self) -> None:
        """Re-render, once per ``publish.STUB_RENDER``, every stub whose text the stored state alone decides
        (B13 round 4 Q75): an unchanged refused row is never planned again, so a stub published before a
        rendering change (``refused: refused:``, the heading above the banner) kept it for good.

        Only a stub rebuilt without a byte of its file: a refused or unreadable stub from its own page (its
        ``reason:``, which holds the full text, and what it says of the read that made it; the row's cut
        reason when the page has none), a credential or path stub among them (B13 round 5 F94: their page is
        made from the name, the path, the reason and the hashes alone, as any other stub's), and a ``no
        converter`` stub from its name, or from its stored reason and output row once a converter claims the
        name (B13 round 5 F63). A redacted item's stub too (B13 round 6 G76): the publisher redacts the
        re-plan itself (``_shown_name``, ``_shown_path``, ``_alloc_rel``), as it did the first one, and the
        secret scan's "survives redaction" check stands behind it. And every intact tombstone page, from its
        own frontmatter (``_rerender_tombstones``, B13 round 6 G77), a deleted source's too (B13 round 8
        J74), and every waiting recording stub whose page already says the wait, through
        ``Publisher.replan_waiting_recording`` (B13 round 44 C2647). A page is written only where the plan
        differs from the intact page there (as ``_stub_stands`` compares); no verdict or count moves. The
        meta key is written after the last row, so an interrupted run tries again, only on a run that covers
        every live source, and only when no stub was left unrendered: a stub that could not be read, planned
        or written is logged, the run goes on, and the next sync tries again, where writing the key would have
        lost its upgrade for good (B13 round 45 C2918, ruling 195). A refused or quarantined stub whose live
        page cannot be read (:meth:`_stub_again` raises OSError) and a tombstone that could not be read or
        rendered (:meth:`_rerender_tombstones`' second value) hold the key the same way; a page that is
        missing, a link, hand-edited or due for reaping, or that matches its row and still does not parse, is
        no retry and holds nothing (B13 round 46 C3106 with C3092 and C3040, ruling 201)."""
        if self.manifest.get_meta(_STUB_RENDER_META) == str(STUB_RENDER):
            return
        if {s.id for s in self.config.live_sources()} - {s.id for s in self.selected}:
            return  # a run of some sources only: the next full one re-renders them all
        rewritten, pending = 0, False
        for src in self.config.live_sources():
            for row in list(
                self.manifest.iter_items(src.id, states=(RowState.REFUSED, RowState.QUARANTINED))
            ):
                try:  # a page that cannot be read now is a retry, never a skip (C3106 with C3092)
                    result = self._stub_again(src, row)
                except OSError as exc:
                    log.warning("%s: a stub could not be rendered again (%s); it keeps its page", src.id, exc)
                    pending = True
                    continue
                if result is None:
                    continue
                outs = self.manifest.outputs_for(row.source_id, row.stable_id)
                have = [
                    (o.output_path, o.page_sha256) for o in outs if o.status is not OutputStatus.TOMBSTONE
                ]
                try:  # one row that cannot be planned or written keeps its page; no sync stops on it
                    pages = self.publisher.plan_pages(src, row, result, withheld=self._page_withheld(row))
                    if [(p.output_path, p.page_sha256) for p in pages] == have:
                        continue
                    self.changes += self.publisher.write_pages(row, pages, self.run_id)
                except (PublishError, OSError) as exc:
                    log.warning("%s: a stub could not be rendered again (%s); it keeps its page", src.id, exc)
                    pending = True
                    continue
                self.stub_pages.update(p.output_path for p in pages)
                rewritten += 1
            # a recording stub that waits for the recording pass: its row is live or dataless, so the loop
            # above never reached it, and a page written before C2413 kept its REFUSED heading; only a page
            # that already says this wait is planned again, written only where it differs (B13 round 44
            # C2647; STUB_RENDER 8 runs it on a home that ran 7 before it, B13 round 45 C2851, ruling 195).
            # The page read that tells the wait is in the try too: an unreadable page stopped the sync
            # (C2918)
            for row in list(self.manifest.iter_items(src.id, states=(RowState.LIVE, RowState.DATALESS))):
                if row.state_reason != RECORDING_WAITS:
                    continue
                try:
                    if not self.publisher.says_recording_wait(row.source_id, row.stable_id):
                        continue
                    done = self.publisher.replan_waiting_recording(src, row, self.run_id)
                except (PublishError, OSError) as exc:
                    log.warning("%s: a stub could not be rendered again (%s); it keeps its page", src.id, exc)
                    pending = True
                    continue
                if done:
                    self.changes += done
                    rewritten += 1
        # Every source that holds a tombstone, a retired one's and one deleted from sources.toml too
        # (allowed once its rows are all tombstones; they stay until reaped): a tombstone needs nothing of
        # its source (B13 round 8 J74).
        ids = {s.id for s in self.config.sources} | {
            o.source_id for o in self.manifest.iter_outputs() if o.status is OutputStatus.TOMBSTONE
        }
        for sid in sorted(ids):
            count, failed = self._rerender_tombstones(sid)
            rewritten += count
            pending = pending or failed
        if not pending:
            self.manifest.set_meta(_STUB_RENDER_META, str(STUB_RENDER))
        if rewritten:
            log.info("%d stub or tombstone page(s) re-rendered for stub rendering %d", rewritten, STUB_RENDER)

    def _fold_unavailable_reasons(self) -> None:
        """Once per manifest (meta ``_UNAVAILABLE_FOLD_META``): fold the home folder to ``~`` in the stored
        reason of each stub whose converter could not start, as an older build wrote it before every reason
        was folded (B13 round 29 C182), and in its page, which is written only where the plan differs, as
        ``_rerender_stubs`` writes (B13 round 30 C361). Such a stub is never converted while the converter
        still cannot start (``_queue_path_stubs`` skips it) and ``_converter_waits`` keeps it as it is, so its
        page, ``_sync/QUARANTINE.tsv`` and the manifest kept the home folder. Folded in place, never swapped
        for this cycle's reason: the stub keeps its first cause (B13 round 19 W51), and a waiting sync leaves
        its page as it is. No verdict or count moves. The meta key is written only on a run that covers every
        live source, and only when every page it had to rewrite was written: one that could not be keeps the
        key unwritten, so the next full run rewrites it (B13 round 31 C564, C576)."""
        if self.manifest.get_meta(_UNAVAILABLE_FOLD_META) is not None:
            return
        if {s.id for s in self.config.live_sources()} - {s.id for s in self.selected}:
            return  # a run of some sources only: the next full one folds them all
        folded, pending = 0, False
        # a paused source's stub too: QUARANTINE.tsv lists it, and once the key is written nothing folds it
        for src in [s for s in self.config.sources if s.state is not SourceState.RETIRED]:
            for row in list(self.manifest.iter_items(src.id, states=(RowState.QUARANTINED,))):
                reason = row.state_reason or ""
                if row.is_dir or not reason.startswith(CONVERTER_UNAVAILABLE):
                    continue
                result = self._failed_stub_again(row)
                page = (result.reason or "") if result is not None else ""
                if convert_common._homeless(reason) == reason and convert_common._homeless(page) == page:
                    continue
                # from the page's full text when it has it, cut as a stub's reason is stored: the cut an older
                # build made inside the home folder lost what came after it
                full = page if page.startswith(CONVERTER_UNAVAILABLE) else reason
                folded += self._store_folded(src, row, _one_line(convert_common._homeless(full), 200))
                if result is not None:
                    pending |= not self._write_folded(src, row, result, convert_common._homeless(page))
        if not pending:
            self.manifest.set_meta(_UNAVAILABLE_FOLD_META, "1")
        if folded:  # a count, never a name
            log.info("%d stored reason(s) of a converter that could not start folded the home folder", folded)

    def _fold_escaped_reasons(self) -> None:
        """Once per manifest (meta ``_ESCAPED_FOLD_META``): fold, in place as ``_fold_unavailable_reasons``
        does, the stored reason of each failed conversion's stub that holds an escaped spelling of this Mac's
        staging folder or home folder (``_common.spellings``), which a round 29 build wrote before C364 and
        whose one-shot re-read (``_queue_path_stubs``) it had already used, so no conversion ever wrote it
        again (B13 round 31 C546): the staged file's path becomes its name, any other path in its folder
        loses the folder, the folder named alone becomes ``_common._FOLDER_WORD`` (for a Graph source the
        staging folder itself is that folder, B13 round 32 C645), a reason cut inside the
        staging folder loses the cut path, and the home folder becomes ``~``. Not a stub this run queued for
        its re-read, whose conversion writes its reason anew. The page is written only where its plan
        differs; ``_sync/QUARANTINE.tsv`` follows from the row. No verdict or count moves. The key is written
        only on a run that covers every live source and only when every page it had to rewrite was
        written (C564)."""
        if self.manifest.get_meta(_ESCAPED_FOLD_META) is not None:
            return
        if {s.id for s in self.config.live_sources()} - {s.id for s in self.selected}:
            return  # a run of some sources only: the next full one folds them all
        escaped = self._escaped_spellings()
        folded, pending = 0, False
        for src in [s for s in self.config.sources if s.state is not SourceState.RETIRED]:
            for row in list(self.manifest.iter_items(src.id, states=(RowState.QUARANTINED,))):
                reason = row.state_reason or ""
                if (
                    row.is_dir
                    or not reason.startswith(CONVERSION_FAILED)
                    or (src.id, row.stable_id) in self._path_queued
                ):
                    continue
                result = self._failed_stub_again(row)
                page = (result.reason or "") if result is not None else ""
                if not any(e in text for e in escaped for text in (reason, page)) and not any(
                    self._cut_in_staging(text, only_escaped=True) for text in (reason, page)
                ):
                    continue
                full = page if page.startswith(CONVERSION_FAILED) else reason
                folded += self._store_folded(src, row, _one_line(self._fold_staging(full, row.name), 200))
                if result is not None and not self._write_folded(
                    src, row, result, self._fold_staging(page, row.name)
                ):
                    pending = True
        if not pending:
            self.manifest.set_meta(_ESCAPED_FOLD_META, "1")
        if folded:  # a count, never a name
            log.info("%d stored reason(s) of a failed conversion folded an escaped folder path", folded)

    def _fold_pathed_reasons(self) -> None:
        """Once per manifest (meta ``_PATH_FOLD_V2_META``): fold, in place as ``_fold_escaped_reasons``
        does, the stored reason of each failed conversion's stub whose stored reason ``_names_a_path`` reads
        (down to ``_cut_floor``, so a reason an older build cut 8 to 11 characters into a staging folder under
        the home folder, inside the login) or whose page's reason holds any spelling of the staging or home
        folder (a path the 200-character stored cut left out, but the page's 300 kept). The once-per-manifest
        re-read (``_queue_path_stubs``) and escaped fold had already run on a Mac that ran a round 29 or later
        build, so neither reads such a stub again (B13 round 32 C660). In place, not another re-read: a stub
        whose one-shot re-read was used, a dataless one and one whose converter cannot start are folded too.
        Not a stub ``_queue_path_stubs`` queued, in this run or an earlier one that did not read its source,
        whose conversion writes its reason anew. The page
        is written only where its plan differs; ``_sync/QUARANTINE.tsv`` follows from the row. No verdict or
        count moves. The key is written only on a run that covers every live source and only when every page
        it had to rewrite was written (C564)."""
        if self.manifest.get_meta(_PATH_FOLD_V2_META) is not None:
            return
        if {s.id for s in self.config.live_sources()} - {s.id for s in self.selected}:
            return  # a run of some sources only: the next full one folds them all
        folded, pending = 0, False
        for src in [s for s in self.config.sources if s.state is not SourceState.RETIRED]:
            for row in list(self.manifest.iter_items(src.id, states=(RowState.QUARANTINED,))):
                reason = row.state_reason or ""
                if (
                    row.is_dir
                    or not reason.startswith(CONVERSION_FAILED)
                    or (src.id, row.stable_id) in self._path_queued
                    or self._reread_pending(src, row)
                ):
                    continue
                result = self._failed_stub_again(row)
                page = (result.reason or "") if result is not None else ""
                if not self._names_a_path(reason) and not (
                    convert_common._stub_with_a_path(page) or self._names_a_path(page)
                ):
                    continue
                full = page if page.startswith(CONVERSION_FAILED) else reason
                folded += self._store_folded(src, row, _one_line(self._fold_staging(full, row.name), 200))
                if result is not None and not self._write_folded(
                    src, row, result, self._fold_staging(page, row.name)
                ):
                    pending = True
        if not pending:
            self.manifest.set_meta(_PATH_FOLD_V2_META, "1")
        if folded:  # a count, never a name
            log.info(
                "%d stored reason(s) of a failed conversion folded a folder path an older build kept", folded
            )

    def _reread_pending(self, src: SourceConfig, row: ItemRow) -> bool:
        """True for a stub an earlier run queued for its one-shot re-read and did not read (its source not
        in that run): ERROR, fetched, not dataless, its stored reason naming a path and its retry record
        leaving it a conversion (``_retries``), so the conversion writes its reason anew and the sync's note
        says it. One whose re-read is used up, or a dataless one, which ``_queue_path_stubs`` never queues,
        is folded instead (B13 round 32 C660, review)."""
        reason = row.state_reason or ""
        if (
            row.last_verdict is not Verdict.ERROR
            or row.dataless
            or reason.startswith(CONVERTER_UNAVAILABLE)
            or not self._names_a_path(reason)
        ):
            return False
        held = self._retry_load(src.id).get(row.stable_id)
        return held is None or held[1] <= _CONVERT_RETRIES

    def _escaped_spellings(self) -> list[str]:
        """The spellings of this Mac's staging folder and home folder (``_common.spellings``) that differ
        from the plain one: what a round 29 build left in a reason (B13 round 31 C546)."""
        paths = [self.staging]
        with contextlib.suppress(RuntimeError, KeyError, OSError):  # no HOME and no password entry
            paths.append(Path.home())
        plain = {str(form) for path in paths for form in convert_common._forms(path)}
        spelt = [sp for path in paths for sp in convert_common.spellings(path) if len(sp) > 1]
        # and each flattened as a stored reason flattens it (``_one_line``): a U+00A0 becomes a space
        return [sp for sp in dict.fromkeys(spelt + [" ".join(sp.split()) for sp in spelt]) if sp not in plain]

    def _cut_in_staging(self, text: str, *, only_escaped: bool = False) -> int:
        """The length of the cut tail of this Mac's staging folder ``text`` ends with (a reason the manifest
        cut inside it, ``_names_a_path``), 0 for none; with ``only_escaped``, a tail of an escaped spelling
        that the plain one does not share (B13 round 31 C546). A text that ends cut is read down to
        ``_cut_floor`` (B13 round 32 C660), any other down to 12."""
        cut = text.endswith("…")
        text = text.removesuffix("…")
        plain = {str(form) + "/" for form in convert_common._forms(self.staging)}
        for root in self._staging_roots():
            for n in range(len(root) - 1, (self._cut_floor(root) if cut else 12) - 1, -1):
                tail = root[:n]
                if text.endswith(tail) and not (only_escaped and any(p.startswith(tail) for p in plain)):
                    return n
        return 0

    def _fold_staging(self, text: str, name: str) -> str:
        """``text`` with this Mac's staging folder folded, each spelling longest first, as ``_pathless``
        folds a new reason, and the home folder as ``~`` (B13 round 31 C546). The staged file is
        ``<staging>/<16 hex>/<name>`` for a local source (``arm_local._staging_dest``) and
        ``<staging>/<16 hex><suffix>`` for a Graph one (drive, mail, teams): either becomes the row's name.
        Then the staged file's folder named alone becomes ``_common._FOLDER_WORD`` and any other path in it
        loses the folder; for a Graph source that folder is the staging folder itself, which also holds a
        converter's temp folders (B13 round 32 C645). Only a text that ends cut (``…``) loses a cut staging
        path at its end, a staged file cut inside its 16 hex or its suffix included, to ``…`` (B13 round 33
        C751; ``…`` is no suffix character, so the cut mark stays), and one cut exactly at the end of its
        whole 16 hex and the staged suffix the row's name ends with (lower case, ``.teams.json`` whole) to
        ``<name>…`` (B13 round 34 C860)."""
        end, goes_on = convert_common._PATH_END, convert_common._PATH_GOES_ON
        names = [n for n in convert_common.spellings(Path(name)) if "/" not in n] or [name]
        for root in self._staging_roots():
            if len(root) <= 2:
                continue
            folder = re.escape(root) + r"[0-9a-f]{16}"
            if text.endswith("…"):
                # a staged file the cut ended inside: its 16 hex or its Graph suffix, which the root drop
                # below would leave (``0123…``, ``0123456789abcdef.pp…``) or the suffix's lazy match took
                # with the cut mark; the cut path goes as a cut inside the root does (B13 round 33 C751).
                # Cut right after its whole suffix, it is the row's name and the mark (B13 round 34 C860):
                # 16 hex, a suffix, and the name ending with it, as SourceItem.suffix stages it (lower case,
                # ``.teams.json`` whole); a callable, so the name is never read as a template
                text = re.sub(
                    re.escape(root) + r"([0-9a-f]{0,16})(\.[^\s'\":,;)\]>/\\…]*)?…$",
                    lambda m: name + "…" if len(m[1]) == 16 and m[2] and name.lower().endswith(m[2]) else "…",
                    text,
                )
            for spelt in sorted(names, key=len, reverse=True):
                text = re.sub(folder + "/" + re.escape(spelt) + goes_on, lambda _m: name, text)
            # the shortest suffix that ends a path (``_PATH_GOES_ON``), so a sentence's ``.``, a ``>`` or an
            # escaped quote after it stays, and ``.tar.gz`` stays whole (B13 round 32 C646, review)
            text = re.sub(folder + r"\.[^\s'\":,;)\]>/\\…]+?" + goes_on, lambda _m: name, text)
            text = re.sub(folder + "/?" + end, convert_common._FOLDER_WORD, text)
            text = re.sub(folder + "/", "", text)
            # a Graph source's file sits in the staging folder itself (graph/drive.py:883), and a converter's
            # temp folder beside it (``.media-``, ``.ocr-``): that folder named alone, a slash after it or
            # none, then the folder before any other name in it, as _pathless does, after the 16-hex forms
            # (B13 round 32 C645)
            text = re.sub(re.escape(root[:-1]) + "/?" + end, convert_common._FOLDER_WORD, text)
            text = text.replace(root, "")
        if text.endswith("…") and (cut := self._cut_in_staging(text)):
            text = text.removesuffix("…")[:-cut].rstrip() + "…"
        return convert_common._homeless(text)

    def _store_folded(self, src: SourceConfig, row: ItemRow, new: str) -> int:
        """Store ``new`` as ``row``'s quarantine reason when it differs from the stored one; 1 when it did,
        so a run that retries a page it could not write counts no row twice (B13 round 31 C564)."""
        if new == (row.state_reason or ""):
            return 0
        self.manifest.set_state(src.id, row.stable_id, RowState.QUARANTINED, new)
        return 1

    def _write_folded(self, src: SourceConfig, row: ItemRow, result: ConversionResult, page: str) -> bool:
        """Write ``row``'s stub page again with ``page`` as its reason, only where the plan differs; False
        when it could not be planned or written, so the fold's key stays unwritten and the next full run tries
        again (B13 round 31 C564, C576). One row that cannot be planned or written keeps its page; no sync
        stops on it."""
        now = self.manifest.get_item(src.id, row.stable_id)
        if now is None:
            return True
        outs = self.manifest.outputs_for(src.id, row.stable_id)
        have = [(o.output_path, o.page_sha256) for o in outs if o.status is not OutputStatus.TOMBSTONE]
        result = dataclasses.replace(result, reason=page)
        try:
            pages = self.publisher.plan_pages(src, now, result)
            if [(p.output_path, p.page_sha256) for p in pages] == have:
                return True
            self.changes += self.publisher.write_pages(now, pages, self.run_id)
        except (PublishError, OSError) as exc:
            log.warning("%s: a stub could not be rendered again (%s); it keeps its page", src.id, exc)
            return False
        self.stub_pages.update(p.output_path for p in pages)
        return True

    def _failed_stub_again(self, row: ItemRow) -> ConversionResult | None:
        """The failed conversion's result ``row``'s stub was published from, rebuilt from its own intact page
        (its ``reason:`` holds the full text), or None when its page is not one intact failed stub."""
        outs = self.manifest.outputs_for(row.source_id, row.stable_id)
        live = [o for o in outs if o.status is not OutputStatus.TOMBSTONE]
        if len(live) != 1 or live[0].status is not OutputStatus.FAILED or not _pages_intact(self.repo, outs):
            return None
        try:
            fm, _body = parse_mirror_page((self.repo / live[0].output_path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, FrontmatterError):
            return None
        converter_id, _, converter_version = (fm.converter or "").partition("@")
        return ConversionResult(
            status=ConversionStatus.FAILED,
            converter_id=converter_id,
            converter_version=converter_version,
            options_hash=fm.options_hash or "",
            action_key=live[0].action_key or "",
            content_sha256=fm.content_sha256 or "",
            canonical_sha256=fm.canonical_sha256 or "",
            units=(),
            reason=fm.reason or row.state_reason or "",
        )

    def _page_withheld(self, row: ItemRow) -> bool | None:
        """Whether the live stub of an image a label rule may withhold says so, read from the page, or None
        for any other row (B13 round 8 J47, J53). The run that planned the stub decided it by its OCR state
        (H52); the re-render runs once per STUB_RENDER, so taking this run's state instead turned the wording
        for good on a run whose engine missed its ``--version``. The body marker is in every withheld page's
        body since its first wording, before its ``reason:`` said so (G29). A .msg is withheld whatever
        OCR. ``_stub_stands`` takes it too, on a run that cannot read images (round 9 K50): an online-only
        image a label rule refuses is pending work every pass, and planning its stub with this run's missing
        engine flipped the page to "no converter" and back, a commit each way. So it is read from the
        page's own frontmatter lines (``publish._withheld_on_page``), and YAML parses only a page where that
        fails: the parse cost about 1 s per 2000 image stubs on every such poll, J55's cost again (B13 round
        10 L47).
        ``_pages_intact`` has matched the page to its hash before this runs, so skipping the validation the
        parse did loses nothing."""
        suffix = Path(row.name).suffix.lower()
        if suffix == ".msg" or not self.publisher._withheld_eligible(row.state_reason, suffix):
            return None
        for out in self.manifest.outputs_for(row.source_id, row.stable_id):
            if out.status is OutputStatus.TOMBSTONE:
                continue
            try:
                text = (self.repo / out.output_path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return None
            if (said := _withheld_on_page(text)) is not None:
                return said
            try:
                fm, body = parse_mirror_page(text)
            except FrontmatterError:
                return None
            return content_policy.page_says_withheld(fm.reason, fm.summary, body)
        return None

    def _rerender_tombstones(self, source_id: str) -> tuple[int, bool]:
        """Re-render the intact tombstone pages of ``source_id`` in this version's layout (B13 round 6
        G77): one written before Q9 kept its heading above the banner until it was reaped. Each is rebuilt
        from its own frontmatter, so its title, path and redaction stay; a page that is missing or changed
        is the repair path's. Its output row takes the new hashes, or that repair would see drift. The
        count, and whether a tombstone is pending: a regular page whose digest cannot be read, or one
        ``rerender_tombstone`` failed on (PublishError or OSError), is logged and holds the STUB_RENDER key
        (B13 round 46 C3106 with C3092 and C3040, ruling 201); a page that is not a tombstone, has no row or
        no ``page_sha256``, is due for reaping, is a link, is missing, was hand-edited or renders None is a
        silent skip.

        A tombstone row with no ``last_commit`` (compaction squashed it) first takes the newest commit on
        its path whose page is not a tombstone, so the page gets an exact ``git show`` line: the rewrite is
        itself a tombstone commit, and "the commit before this tombstone" would then open the older one
        (B13 round 7 H77). With none in history it is still rewritten, banner first."""
        rewritten, today, pending = 0, self.today(), False
        for out in list(self.manifest.iter_outputs(source_id=source_id)):
            path = self.repo / out.output_path
            tomb = self.manifest.get_tombstone(out.output_path)
            if (
                out.status is not OutputStatus.TOMBSTONE
                or tomb is None
                or tomb.reap_after <= today  # this run reaps it: one D, not an M and a D
                or out.page_sha256 is None
                or path.is_symlink()
                or not path.is_file()
            ):
                continue
            try:  # an unreadable page is a retry, not an edited one (C3092)
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError as exc:
                log.warning(
                    "%s: a tombstone could not be rendered again (%s); it keeps its page", source_id, exc
                )
                pending = True
                continue
            if digest != out.page_sha256:
                continue
            if tomb.last_commit is None and (found := self._content_commit(out.output_path)) is not None:
                self.manifest.add_tombstone(dataclasses.replace(tomb, last_commit=found))
            try:
                new = self.publisher.rerender_tombstone(out)
            except (PublishError, OSError) as exc:
                log.warning(
                    "%s: a tombstone could not be rendered again (%s); it keeps its page", source_id, exc
                )
                pending = True
                continue
            if new is None:
                continue
            self._replace_output(new)
            self.changes.append(
                MirrorChange(ChangeOp.MODIFIED, out.output_path, out.source_id, out.stable_id)
            )
            rewritten += 1
        return rewritten, pending

    def _content_commit(self, output_path: str) -> str | None:
        """The newest commit on ``output_path`` whose page there is not a tombstone (``status: deleted``),
        read-only; None when history holds none (:func:`_content_commit_at`)."""
        return _content_commit_at(self.repo, output_path)

    def _replace_output(self, new: OutputRow) -> None:
        """Store ``new`` in place of its item's output row at the same path."""
        rows = self.manifest.outputs_for(new.source_id, new.stable_id)
        self.manifest.replace_outputs(
            new.source_id, new.stable_id, [new if o.output_path == new.output_path else o for o in rows]
        )

    def _stub_again(self, src: SourceConfig, row: ItemRow) -> ConversionResult | None:
        """The result ``row``'s stub was published from, rebuilt from stored state alone, or None when it
        cannot be (see ``_rerender_stubs``) or its page is not an intact single stub. Raises OSError when the
        single stub page is a regular file, not a link, that cannot be read now, so the caller holds the
        STUB_RENDER key for a retry; a page that matches its row and still does not parse (UnicodeDecodeError,
        FrontmatterError) is None, which no retry changes (B13 round 46 C3106 with C3092, ruling 201)."""
        reason = row.state_reason or ""
        outs = self.manifest.outputs_for(row.source_id, row.stable_id)
        live = [o for o in outs if o.status is not OutputStatus.TOMBSTONE]
        stub = OutputStatus.REFUSED if row.state is RowState.REFUSED else OutputStatus.QUARANTINED
        if len(live) != 1 or live[0].status is not stub:
            return None
        page = self.repo / live[0].output_path
        if page.is_symlink() or not page.is_file():
            return None
        # read once: an OSError (mode 000, an I/O error) holds the key for a retry, and the bytes judged
        # intact are the bytes parsed, so a read that fails or changes between two reads never loses an
        # upgrade (B13 round 47 C3314)
        data = page.read_bytes()
        if not _page_bytes_intact(self.repo, live[0], data):
            return None
        if _no_converter_stub(row):
            named = self._no_converter(src, row)
            if named is not None and named.converter_id == (live[0].converter_id or named.converter_id):
                return named
            # A converter claims the name now (msg-mime claims .msg under a label rule, B13 round 4 Q78), or
            # the stub's row names the one that refused the file itself: rebuilt from the stored reason and
            # the row, never None, so every rendering reaches it (B13 round 5 F63, F74). The row's converter
            # stays: "none" is what the re-read that reads the file looks for, and msg-mime is what settles a
            # binary .msg once that re-read has refused it.
            # The page's own hashes: a stub made from the name has none, though a re-read stored the row's
            # since, and a later rendering must not differ from this one by them alone.
            try:
                fm, _body = parse_mirror_page(data.decode("utf-8"))
            except (UnicodeDecodeError, FrontmatterError):
                return None
            out = live[0]
            return ConversionResult(
                status=ConversionStatus.REFUSED,
                converter_id=out.converter_id or NO_CONVERTER_ID,
                converter_version=out.converter_version or NO_CONVERTER_VERSION,
                options_hash=out.options_hash or "",
                action_key=out.action_key or "",
                content_sha256=fm.content_sha256 or "",
                canonical_sha256=fm.canonical_sha256 or "",
                units=(),
                reason=reason,
            )
        try:
            fm, _body = parse_mirror_page(data.decode("utf-8"))
        except (UnicodeDecodeError, FrontmatterError):
            return None
        # What the page already says about the read that made it (a local label refusal is a converter's,
        # which read the label): carried over as it is, so only the rendering can differ.
        converter_id, _, converter_version = (fm.converter or "").partition("@")
        return ConversionResult(
            status=ConversionStatus.REFUSED if row.state is RowState.REFUSED else ConversionStatus.UNREADABLE,
            converter_id=converter_id,
            converter_version=converter_version,
            options_hash=fm.options_hash or "",
            action_key=live[0].action_key or "",
            content_sha256=fm.content_sha256 or "",
            canonical_sha256=fm.canonical_sha256 or "",
            units=(),
            reason=fm.reason or reason,
        )

    def _rescreen_lines(self) -> list[str]:
        """STATE.md lines while a [policy] re-screen is incomplete (cleared once nothing is left). Under the
        label reader's own marker, only mail counts: it marked nothing else (B13 round 31 C548)."""
        pending = self.manifest.get_meta(_RESCREEN_META)
        if not pending:  # never set, or "" since the last re-screen finished
            return []
        left = self.manifest.pending_named(_rescreen_suffixes(pending))
        if left == 0:
            self.manifest.set_meta(_RESCREEN_META, "")
            return []
        reader = pending.startswith(
            _READER_RESCREEN
        )  # a label reader's revision queued it, not [policy] (C404)
        noun = "mail file" if reader else "label-capable file"
        return [
            "## Content policy",
            "",
            f"- {'the mail label reader changed' if reader else '[policy] changed'}: "
            f"{plural(left, noun)} not yet re-screened (fetched and "
            "screened as the byte budget allows); until then "
            + ("its mirror page reflects" if left == 1 else "their mirror pages reflect")
            + (" the previous label reader" if reader else " the previous policy"),
            "",
        ]

    def _check_secret_rules(self) -> None:
        """Screen again what the secret scan decided under other rules (``lints.secret_rules_identity``).

        When the identity moved since the last re-screen (an update changed a pattern, gitleaks arrived or
        was upgraded; or no re-screen has run on this install yet), every ``contains a credential`` stub of a
        local or inbox source that is on this Mac is converted again (hashes forgotten, as a ``[policy]``
        re-screen does), so the scan decides it anew, and every published page is scanned again in this run
        (``_add_published_pages``).  An online-only stub waits in ``_SECRET_WAITING_META`` until it is on this
        Mac again: a re-screen never downloads.  A stub converted again is screened before it is written,
        by the builtin patterns too (``_still_credential``).  A run that lacks the gitleaks the last
        re-screen had marks nothing, waiting stubs included, and leaves the stored identity: under
        launchd's PATH gitleaks may be missing, and the builtin patterns alone must not publish what
        gitleaks stubbed."""
        local = [
            s.id for s in self.config.sources if not s.kind.is_graph and s.state is not SourceState.RETIRED
        ]
        current = lints.secret_rules_identity()
        try:
            stored = json.loads(self.manifest.get_meta(_SECRET_RULES_META) or "null")
        except ValueError:
            stored = None
        waiting_raw = self.manifest.get_meta(_SECRET_WAITING_META)
        try:
            waiting = {(str(a), str(b)) for a, b in json.loads(waiting_raw or "[]")}
        except (ValueError, TypeError):
            waiting = set()
        if isinstance(stored, dict) and stored.get("gitleaks") and not current["gitleaks"]:
            return  # wait for a run with gitleaks, the waiting stubs too: a scan without it must not decide
        moved = stored != current
        if not moved and not waiting:
            return
        with self.manifest.transaction():
            marked, still = (
                (0, [])
                if not waiting
                else self.manifest.mark_quarantined_rescreen(_CREDENTIAL, local, only=waiting)
            )
            if moved:
                more, online = self.manifest.mark_quarantined_rescreen(_CREDENTIAL, local)
                marked, still = more, sorted(set(still) | set(online))
                self.manifest.set_meta(_SECRET_RESCAN_META, "1")
                self.manifest.set_meta(_SECRET_RULES_META, json.dumps(current, sort_keys=True))
            value = json.dumps([list(p) for p in sorted(still)]) if still else ""
            if (waiting_raw or "") != value:
                self.manifest.set_meta(_SECRET_WAITING_META, value)
        if marked or moved:
            log.info(
                "secret-scan rules changed: %d credential stub(s) queued to be screened again, %d "
                "online-only one(s) wait until they are on this Mac",
                marked,
                len(still),
            )

    def _add_published_pages(self) -> None:
        """Add every page published before this run, its text sidecars and every stub page to what the
        secret scan reads (``_check_secret_rules`` found the rules moved).  A page the scan now matches
        becomes a credential stub, and its earlier text, which is in the docs repo's history, gets a purge;
        a stub it matches carries the credential in the file's name, and its path is redacted
        (``_quarantine_secrets``)."""
        written = self.ok_pages | self.stub_pages
        self._scan_rewritten_history(written)
        for out in self.manifest.iter_outputs():
            page = out.output_path
            if out.status is OutputStatus.TOMBSTONE or page in written or not (self.repo / page).is_file():
                continue
            if out.status is not OutputStatus.OK:  # a stub: a hit there is in the file's name (_redact)
                self.stub_pages.add(page)
                continue
            self.ok_pages.add(page)
            self._published_pages.add(page)
            folder = self.repo / ((page[:-3] if page.endswith(".md") else page) + ".files")
            if folder.is_dir() and not folder.is_symlink():
                for f in sorted(folder.iterdir()):
                    if f.is_file() and f.name.lower().endswith(_TEXT_SIDECARS):
                        rel = f.relative_to(self.repo).as_posix()
                        self.ok_pages.add(rel)
                        self.sidecar_page[rel] = page
        self._add_archive_pages()

    def _add_archive_pages(self) -> None:
        """Add the ``archive/`` copies of deleted pages (``[governance] archive``) to the rescan: every page
        whose frontmatter says ``status: archived``, with the text sidecars under its ``.files/`` folder;
        symlinks are skipped.  They are no output rows, so they stay out of ``ok_pages``: a hit deletes the
        copy and queues a purge (``_archived_credential``), never a stub of an item its source deleted."""
        root = self.config.layout.archive
        if root.is_symlink() or not root.is_dir():
            return
        for top, _dirs, files in os.walk(root):  # a linked folder is listed, never entered
            for name in sorted(files):
                path = Path(top) / name
                if not name.endswith(".md") or path.is_symlink() or not path.is_file():
                    continue
                try:
                    fm = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace"))[0]
                except (OSError, FrontmatterError):
                    continue
                sid, stable = fm.get("source_id"), fm.get("stable_id")
                if fm.get("status") != PageStatus.ARCHIVED.value or not sid or not stable:
                    continue
                page = path.relative_to(self.repo).as_posix()
                self.archive_pages.add(page)
                self._archive_ids[page] = (str(sid), str(stable))
                folder = self.repo / (page[:-3] + ".files")
                if not folder.is_dir() or folder.is_symlink():
                    continue
                for sub, _subdirs, names in os.walk(folder):
                    for f in (Path(sub) / n for n in sorted(names)):
                        if f.is_file() and not f.is_symlink() and f.name.lower().endswith(_TEXT_SIDECARS):
                            rel = f.relative_to(self.repo).as_posix()
                            self.archive_pages.add(rel)
                            self.sidecar_page[rel] = page

    def _scan_rewritten_history(self, written: set[str]) -> None:
        """Scan the committed text of the pages this run rewrote (``written``), as HEAD holds it, under the
        rules that moved: an edit or a re-read in the run the rules moved rewrites the page, and its earlier
        text, read under the earlier rules, is in the docs repo's history.  The paths are the pages written
        and every path this run's changes name (a rename's earlier path included), with the text sidecars
        HEAD holds under each page; the blobs are read into the private staging folder, never the docs
        repo.  An item whose committed text hits is recorded in ``_history_hits`` and gets the purge, whether
        its page is stubbed or not (``_quarantine_secrets``); one whose key the run brought in gets a stub
        alone."""
        if gitops.head_sha(self.repo) is None:
            return
        owner: dict[str, tuple[str, str]] = {}
        for page in sorted(written):
            out = None if page in self.sidecar_page else self.manifest.output_by_path(page)
            if out is not None:
                owner[page] = (out.source_id, out.stable_id)
        for c in self.changes:
            for path in (c.path, c.prev_path):
                if path:
                    owner.setdefault(path, (c.source_id, c.stable_id))
        if not owner:
            return
        tops = sorted({p.split("/", 1)[0] for p in owner})
        listed = gitops.run_git(
            self.repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *(f":(literal){t}" for t in tops)
        ).stdout
        folders = {(p[:-3] if p.endswith(".md") else p) + ".files/": p for p in owner}
        blobs: dict[str, tuple[str, str]] = {}
        for rel in (r for r in listed.split("\0") if r.lower().endswith(_TEXT_SIDECARS)):
            if rel in owner:
                blobs[rel] = owner[rel]
            elif "/" in rel and (of := folders.get(rel.rsplit("/", 1)[0] + "/")) is not None:
                blobs[rel] = owner[of]
        if not blobs:
            return
        with tempfile.TemporaryDirectory(dir=self.staging) as tmp:
            root = Path(tmp)
            for rel in sorted(blobs):
                data = gitops.file_at(self.repo, "HEAD", rel)
                if data is not None:
                    (root / rel).parent.mkdir(parents=True, exist_ok=True)
                    (root / rel).write_bytes(data)
            self._history_hits = {
                blobs[h.path] for h in lints.lint_secrets(root, sorted(blobs)) if h.path in blobs
            }

    def _still_credential(self, pages: Sequence[PlannedPage]) -> bool:
        """Whether the planned ``pages`` of a file held back as a credential once (and their text
        sidecars) hold one, read in the private staging folder before anything reaches the mirror, by the
        builtin patterns and gitleaks alike (``lints.lint_secrets``)."""
        with tempfile.TemporaryDirectory(dir=self.staging) as tmp:
            root = Path(tmp)
            rels: list[str] = []
            for p in pages:
                for rel, data in ((p.output_path, p.text.encode("utf-8")), *p.sidecars):
                    if rel.lower().endswith(_TEXT_SIDECARS):
                        (root / rel).parent.mkdir(parents=True, exist_ok=True)
                        (root / rel).write_bytes(data)
                        rels.append(rel)
            return bool(lints.lint_secrets(root, rels))

    def _once_credential(self) -> set[tuple[str, str]]:
        """The files that were a ``contains a credential`` stub at some time (``_SECRET_ONCE_META``): each
        (source_id, stable_id), read once a cycle."""
        if self._once is None:
            try:
                raw = json.loads(self.manifest.get_meta(_SECRET_ONCE_META) or "[]")
                once = {(str(a), str(b)) for a, b in raw}
            except (ValueError, TypeError) as exc:
                once = self._rebuilt_once(exc)
            # a file the manifest has forgotten leaves the record with the next one that joins it
            self._once = {p for p in once if self.manifest.get_item(*p) is not None}
        return self._once

    def _rebuilt_once(self, exc: Exception) -> set[tuple[str, str]]:
        """The record of ``_SECRET_ONCE_META`` when its stored value cannot be read: rebuilt from what the
        manifest still says (every file row quarantined as a credential, and the online-only stubs waiting
        for the re-screen) and written back at once, so the bad value is replaced on purpose and the log says
        so. Read as empty instead, a file held as a credential once would be screened by gitleaks alone. A
        file whose stub has another reason now (a later conversion failed) is found through the purge its
        credential queued (``DLP_REMEDIATION``) while that purge waits; once it has run, it is not found."""
        log.warning(
            "manifest meta %s is unreadable (%s); the once-a-credential record is rebuilt from the manifest",
            _SECRET_ONCE_META,
            exc,
        )
        once = {
            (row.source_id, row.stable_id)
            for src in self.config.sources
            for row in self.manifest.iter_items(src.id, states=(RowState.QUARANTINED,))
            if not row.is_dir and row.state_reason == _CREDENTIAL
        }
        with contextlib.suppress(ValueError, TypeError):
            once |= {
                (str(a), str(b)) for a, b in json.loads(self.manifest.get_meta(_SECRET_WAITING_META) or "[]")
            }
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            once |= {
                (q.selector.source_id, q.selector.stable_id)
                for q in governance.pending_purges(self.config.state_paths.root)
                if q.reason is governance.PurgeReason.DLP_REMEDIATION
                and q.selector.source_id
                and q.selector.stable_id
            }
        self.manifest.set_meta(_SECRET_ONCE_META, json.dumps([list(p) for p in sorted(once)]))
        return once

    def _remember_credential(self, sid: str, stable: str) -> None:
        """Record that this file is, or was until now, a credential stub.  The record outlives the stub's
        reason: a run that cannot read the file (a failed conversion, no OCR helper) writes another stub
        or part of its text, and the run that reads the rest must still screen it as ``_still_credential``
        does."""
        once = self._once_credential()
        if (sid, stable) in once:
            return
        once.add((sid, stable))
        self.manifest.set_meta(_SECRET_ONCE_META, json.dumps([list(p) for p in sorted(once)]))

    def _rekey_credential(self, sid: str, old: str, new: str) -> None:
        """A safe-save gave the file a new id (``Manifest.rekey``): its place in the record moves with it.
        The record is read while the old id still has its row, or the read would drop it as forgotten, and
        the run that next reads the file would screen it with gitleaks alone."""
        once = self._once_credential()
        if (sid, old) not in once:
            return
        once.discard((sid, old))
        once.add((sid, new))
        self.manifest.set_meta(_SECRET_ONCE_META, json.dumps([list(p) for p in sorted(once)]))

    def _published_credential(
        self, sid: str, stable: str, prior: Sequence[OutputRow], *, now_is: str = _NOW_A_STUB
    ) -> None:
        """A page published under earlier secret-scan rules is a credential stub now (``now_is`` says what
        it is when that is not so): drop its cached conversions and queue a purge of its history, as a label
        escalation does."""
        removed = self.cache.delete({o.action_key for o in prior if o.action_key})
        queued = governance.enqueue_purge(
            self.config.state_paths.root,
            governance.PurgeSelector(source_id=sid, stable_id=stable),
            governance.PurgeReason.DLP_REMEDIATION,
            aliases=self.manifest.aliases_of(sid, stable),
            now=self.now(),
        )
        with contextlib.suppress(ConfigError):  # an archive copy can outlive its source's block
            self._acc(self.config.source(sid)).alarms.append(
                f"a published page matches the secret scan's new rules: {now_is}; "
                f"{plural(removed, 'cached conversion')} deleted{', purge queued' if queued else ''} "
                f"{_PURGE_QUEUE_STEPS}"
            )
        log.warning(
            "%s: a published page of %s matches the secret scan's new rules; purge queued", sid, stable
        )

    def _archived_credential(self, page: str) -> None:
        """The ``archive/`` copy ``page`` of a deleted page matches the secret scan's new rules: delete it
        and its sidecars, stop its tombstone naming it, and queue a purge of the item's history, named by
        the copy's own ids (the tombstone row may be reaped already; an archive copy never is)."""
        sid, durable = self._archive_ids[page]
        stable = self.manifest.resolve_alias(sid, durable) or durable
        if self.publisher.remove_archive_copy(page):
            self.changes.append(MirrorChange(ChangeOp.DELETED, page, sid, stable))
        mirror = "mirror/" + page[len(ARCHIVE_DIR) + 1 :]
        out = self.manifest.output_by_path(mirror)
        if out is not None and out.status is OutputStatus.TOMBSTONE:
            new = self.publisher.unarchive_tombstone(out)
            if new is not None:
                self._replace_output(new)
                self.changes.append(MirrorChange(ChangeOp.MODIFIED, mirror, out.source_id, out.stable_id))
        rows = self.manifest.outputs_for(sid, stable)
        self._published_credential(sid, durable, rows, now_is="its archive/ copy is deleted")

    def _refuse_vanished_sources(self) -> None:
        """Retirement is an explicit verb, not an absence: a source whose [[source]] block was deleted while
        its pages are still mirrored would keep them ``status: current`` forever.  Refuse (exit 78) and name
        the fix, before anything is written (:func:`vanished_sources`, which doctor's check reads too)."""
        vanished = vanished_sources(self.config, self.manifest)
        if vanished:
            back = vanished_add_backs(self.config, self.manifest.get_meta, vanished)
            # doctor's tail (B13 round 18 V7)
            tail = vanished_add_back_tail(back, every=len(back) == len(vanished))
            raise ConfigError(f"{vanished_detail(vanished)}; {VANISHED_ADVICE}{tail}")

    def _retag_published(self) -> None:
        """Keep ``published`` on HEAD when HEAD is an agentsync commit: a crash between commit_cycle and
        tag_published (or a no-op cycle after it) must not leave readers and pushes on the previous tree. HEAD
        is one by its ``Agentsync-Run`` trailer alone, a hand commit that keeps one too, so the WARNING names
        the trailer (B13 round 48 C3540, ruling 224: the rule stays, the reason is said)."""
        head = gitops.head_sha(self.repo)
        run = _head_run_id(self.repo) if head is not None else None
        if head is None or run is None:
            return
        tagged = gitops.run_git(
            self.repo,
            "rev-parse",
            "--verify",
            "-q",
            f"refs/tags/{gitops.PUBLISHED_TAG}^{{commit}}",
            check=False,
        ).stdout.strip()
        if tagged != head:
            gitops.tag_published(self.repo, head)
            # the reason named: a hand commit that keeps a trailer counts as agentsync's (B13 round 48 C3540)
            log.warning(
                "published tag moved to HEAD %s (it lagged at %s): HEAD's message carries Agentsync-Run: %d",
                head[:12],
                tagged[:12] or "none",
                run,
            )

    def _carry_blocked_changes(self) -> None:
        """The changes of earlier failed runs that this commit holds: their ``run_changes`` rows outlive a run
        the land gate blocked, or one that failed after it (only a landed commit clears them; round 48 C3444,
        ruling 222: each said by its cause, ``blocked`` or ``failed``), so a later run's commit held their
        pages under ``sync: 0a 0m 0r 0d`` and a console line saying no source changed a mirror page (B13
        round 47 C3228, ruling 212). Net per page in run order (an add then a change is an add, an add then a
        delete nothing), only pages this run did not change and that are still uncommitted, the filter
        :meth:`_carry_crashed_changes` applies, so a change undone by ``git checkout`` is not counted.

        The subject counts against HEAD: ``_commit_view`` nets the kept blocked rows, those of the pages this
        run changed too, with this run's changes, so a page a blocked run added and this run edited is an add,
        never an ``m`` over an ``A`` (B13 round 48 C3443, ruling 224); the report, the body and the CHANGELOG
        stay per run. The runs named are every run each kept net change passed through, a rename chain's
        middle runs included (C3445). A net change HEAD already holds (an add whose page HEAD has, a delete
        whose page it lacks, a rename it has made) is dropped first: rows outlive a run killed after its
        commit landed, and a stale add netted with this run's edit read ``1a`` over an ``M`` (B13 round 48
        C3443)."""
        self._commit_view = list(self.changes)
        causes = dict(self.manifest.failed_runs_by_cause(self.run_id))
        if not causes:
            return
        own = _paths_of(self.changes)
        pairs = _net_changes_runs([(run, c) for run in causes for c in self.manifest.run_changes(run)])
        head = _head_paths(self.repo, sorted(_paths_of(c for c, _ in pairs)))
        pairs = [(c, through) for c, through in pairs if not _head_holds(c, head)]
        loose = [(c, through) for c, through in pairs if not _touches(c, own)]
        dirty = _dirty_paths(self.repo, sorted(_paths_of(c for c, _ in loose)))
        kept = [(c, through) for c, through in loose if _touches(c, dirty)]
        self._carried = [c for c, _ in kept]
        self._carried_runs = sorted({run for _, through in kept for run in through})
        # each run under its own cause (C3444); the pages stay in _carried, counted once (C3445, C3615)
        self._carried_failed_runs = [run for run in self._carried_runs if causes[run] == "failed"]
        self._carried_through = kept
        self._carried_causes = causes
        held = [c for c, _ in pairs if _touches(c, own) or _touches(c, dirty)]
        self._commit_view = _net_changes([*held, *self.changes])

    def _carry_crashed_changes(self, crashed: int) -> None:
        """A crashed run's recorded changes whose pages are still uncommitted become part of this cycle's
        change set, so its commit subject, body and CHANGELOG describe them (design 4.7: never commit a
        dirty tree anonymously).  Changes of a run whose commit landed are simply forgotten. Only the crashed
        run's own rows are forgotten here: an earlier run the land gate blocked keeps its rows until a commit
        lands, so this run's commit still counts and names it (B13 round 48 C3411, ruling 224)."""
        carried = self.manifest.run_changes(crashed)
        if not carried:
            return
        dirty = _dirty_paths(
            self.repo, sorted({c.path for c in carried} | {c.prev_path for c in carried if c.prev_path})
        )
        keep = [c for c in carried if c.path in dirty or (c.prev_path is not None and c.prev_path in dirty)]
        if keep:
            log.warning(
                "recovery: %d change(s) of crashed run %d carried into run %d",
                len(keep),
                crashed,
                self.run_id,
            )
            self.changes = [*keep, *self.changes]
            self._flush_changes()
        self.manifest.clear_run_changes_of(crashed)

    def _flush_changes(self, *, rewrite: bool = False) -> None:
        """Record the changes produced since the last flush (all of them with ``rewrite``) in the manifest."""
        if self.dry:
            return
        if rewrite:
            self.manifest.record_run_changes(self.run_id, self.changes, replace=True)
        elif len(self.changes) > self._recorded:
            self.manifest.record_run_changes(self.run_id, self.changes[self._recorded :])
        self._recorded = len(self.changes)

    def _cursor_secrets(self) -> list[str]:
        """The live cursor values (and their token parameters): no committed file may contain one."""
        out: set[str] = set()
        for src in self.config.sources:
            row = self.manifest.get_cursor(src.id)
            if row is None:
                continue
            for value in (row.current, row.pending, row.page_link):
                if not value or value.startswith("hwm:"):
                    continue
                out.add(value)
                out.update(m.group(1) for m in re.finditer(r"token=([^&\s]{16,})", value))
        return sorted(out)

    def _blocking_count(self) -> int:
        return sum(1 for f in self.findings if f.blocking)

    def _kept_land_gate_block(self, report: CycleReport) -> KeptBlock | None:
        """An earlier run's block that still stands when this run was not blocked by the gate: it raised
        before its gate, so STATE.md shows that run's BLOCKING lines apart from its own (B13 round 49 C3640,
        ruling 239: status pointed at ``## Lint findings``, which by then held only this run's CYCLE line).
        None when this run was blocked (its own lines are the findings) or nothing is kept; an unreadable row
        is none."""
        if report.land_gate_blocked:
            return None
        try:
            block = LandGateBlock.from_meta(self.manifest.get_meta(LAND_GATE_BLOCK_META))
        except Exception:  # STATE.md is best effort: never a second error over the cycle's own
            log.debug("cycle %d: the kept land gate block cannot be read", self.run_id, exc_info=True)
            return None
        return None if block is None else KeptBlock(block.run, block.count, block.named())

    def _ordered_findings(self) -> list[LintFinding]:
        """This run's findings in the report's order, blocking ones first, then by code and path: the one
        order :meth:`_report` and :meth:`_keep_land_gate_block` read, so the finding status names is the one
        the sync's NEXT named (B13 round 49 C3643, ruling 239: the record kept the first in collection
        order, a symlink ahead of a hand-edited page the screen led with)."""
        return sorted(self.findings, key=lambda f: (not f.blocking, f.code, f.path))

    def _keep_land_gate_block(self) -> None:
        """Write :data:`LAND_GATE_BLOCK_META` for this run, which the land gate blocked: the run, the blocking
        count and the first blocking finding in the report's order (:meth:`_ordered_findings`), so status
        names the block after this sync's screen is gone (B13 round 48 C3531 with C3457, ruling 223; round 49
        C3643, ruling 239)."""
        block = LandGateBlock.of(self.run_id, self._ordered_findings())
        self.manifest.set_meta(LAND_GATE_BLOCK_META, block.to_meta())

    def _keep_cycle_failure(self, message: str) -> None:
        """Write :data:`CYCLE_FAILURE_META` for this run, whose cycle raised with no commit landed (B13 round
        49 C3671, ruling 239). Best effort, as the failure is already the run's: a manifest that refuses the
        write leaves the last record as it was."""
        try:
            self.manifest.set_meta(CYCLE_FAILURE_META, CycleFailure(self.run_id, message).to_meta())
        except Exception:
            log.debug("cycle %d: its failure not kept for status", self.run_id, exc_info=True)

    def _report(self, commit_sha: str | None, *, promoted: bool = False) -> CycleReport:
        """Freeze the run.  A source this run did not select has an acc only for an alarm about a page of it
        (the published-page rescan); its report says ``not in this run``, which neither ``_acc`` nor
        ``run_sources`` records (§16.45 R51)."""
        selected = {src.id for src in self.selected}
        reports: list[SourceReport] = []
        for acc in self.accs.values():
            rep = acc.report(cursor_advanced=promoted and acc.staged_cursor and not acc.failed)
            if acc.src.id not in selected and rep.skipped_reason is None:
                rep = dataclasses.replace(rep, skipped_reason="not in this run")
            reports.append(rep)
        sources = tuple(reports)
        auth_required = any(a.auth_required for a in self.accs.values())
        failed = self._blocking_count() > 0 or any(a.failed for a in self.accs.values())
        exit_code = 77 if auth_required else (1 if failed else 0)
        cleared, settled, waiting = self._legacy_outcomes()
        path_current, path_failed, path_unreadable, path_refused, path_waiting, path_held = (
            self._path_outcomes()
        )
        return CycleReport(
            run_id=self.run_id,
            mode=self.mode,
            sources=sources,
            changes=tuple(sorted(self.changes, key=lambda c: (c.path, c.op.value))),
            commit_sha=commit_sha,
            lint_findings=tuple(self._ordered_findings()),
            broke_stale_lock=self.broke_stale,
            auth_required=auth_required,
            exit_code=exit_code,
            checkpoint=self.checkpoint,
            checkpoint_detail=self.checkpoint_detail,
            checkpoint_blockers=self.checkpoint_blockers,
            snapshot_tag=self.snapshot_tag,
            read_again=self._reread_n,
            read_first=self._reread_first,
            rescreened=self._tally["rescreened"],
            rescreened_unchanged=self._tally["rescreened_unchanged"],
            rescreened_reader=self._tally["rescreened_reader"],
            rescreen_left=self._rescreen_left(),
            converter_down=any(self._cannot_run.values()),
            legacy_retried=self._tally["legacy_retried"],
            legacy_pathed=self._tally["legacy_pathed"],
            legacy_cleared=cleared,
            legacy_settled=settled,
            legacy_waiting=waiting,
            path_reread=path_current + path_failed + path_unreadable + path_refused + path_held,
            path_reread_current=path_current,
            path_reread_failed=path_failed + path_unreadable + path_refused + path_held,
            path_reread_unreadable=path_unreadable,
            path_reread_refused=path_refused,
            path_reread_waiting=path_waiting,
            path_reread_held=path_held,
            carried=tuple(sorted(self._carried, key=lambda c: (c.path, c.op.value))),
            carried_runs=tuple(self._carried_runs),
            carried_failed_runs=tuple(self._carried_failed_runs),
            land_gate_blocked=self._gate_blocked,
            cycle_failed=self._cycle_failed,
            commit_holds_mirror=self._commit_holds_mirror,
        )

    def _path_outcomes(self) -> tuple[int, int, int, int, int, int]:
        """Of the stubs whose reason an older build wrote a path into, ``(current, failed, unreadable,
        refused, waiting, held)`` after this run: current is one read again in this run and live (or
        dataless) now; failed, unreadable, refused and held are one read again that is still a stub, which
        is not read again, by its row: a failed conversion's stub, a quarantined one the conversion found
        unreadable (encrypted, not the type its name says, no text, a credential: the sync line's U, C145), a
        refused one, and one the cycle itself stubbed after a conversion that worked (:data:`_SIDECAR_PATH`,
        a ``duplicate-of`` copy: the sync line counts it converted, not unreadable), so the sync's note says
        which (B13 round 32 C626, round 33 C754); waiting is one
        this run queued for the re-read but did not read (--source, paused, out of time), which the next sync
        of its source reads; a row read again and gone since counts in none. All 0 when the manifest cannot
        say (B13 round 30 C362)."""
        try:
            rows = [self._path_row(sid, stable) for sid, stable in sorted(self._path_reread)]
            read = {(r.source_id, r.stable_id) for r in rows if r is not None} | self._path_reread
            queued = [self._path_row(sid, stable) for sid, stable in sorted(self._path_queued)]
        except Exception:  # the report never fails over a count
            return 0, 0, 0, 0, 0, 0
        current = sum(1 for r in rows if r is not None and r.state in (RowState.LIVE, RowState.DATALESS))
        stubs = [r for r in rows if r is not None and r.state is RowState.QUARANTINED]
        failed = sum(1 for r in stubs if (r.state_reason or "").startswith(CONVERSION_FAILED))
        held = sum(
            1
            for r in stubs
            if (r.state_reason or "") == _SIDECAR_PATH or (r.state_reason or "").startswith(_DUPLICATE_OF)
        )
        refused = sum(1 for r in rows if r is not None and r.state is RowState.REFUSED)
        # still the stub, still queued: not one this run converted some other way (new bytes), removed or
        # re-keyed into a re-read (B13 round 23 A62's alias rule)
        waiting = sum(
            1
            for r in queued
            if r is not None
            and (r.source_id, r.stable_id) not in read
            and r.state is RowState.QUARANTINED
            and (r.state_reason or "").startswith(CONVERSION_FAILED)
            and r.last_verdict is Verdict.ERROR
        )
        return current, failed, len(stubs) - failed - held, refused, waiting, held

    def _path_row(self, source_id: str, stable: str) -> ItemRow | None:
        """The row ``stable`` names, read under its new id when a safe-save re-keyed it in this run."""
        row = self.manifest.get_item(source_id, stable)
        if row is None and (now := self.manifest.resolve_alias(source_id, stable)) is not None:
            row = self.manifest.get_item(source_id, now)
        return row

    def _legacy_outcomes(self) -> tuple[int, int, int]:
        """Of the rows the upgrade's retry moved, ``(current, settled, waiting)`` after this run, in one
        manifest read: current is live (or dataless) again; settled is a row this sync tried or removed with
        no retry left, that is gone, a tombstone, or held for a reason other than a failed conversion (an
        unreadable or refused stub); waiting is a ``no converter`` stub a later sync reads again once a
        converter for its type is ready, an engine built or the switch turned back on (``_stub_settled``: not
        one a label rule withholds, nor an image or a recording only a download would read; B13 round 24 B73,
        B75), which no try counts and the re-read reads, so it is neither
        settled nor retried (B13 round 23 A63: an image the upgrade's sync stubbed with no OCR engine, or
        after the helper stopped, was called settled and "not tried again", and the next sync with the engine
        read it again). The sync's note gives each its own words and keeps the retry words for the rest,
        which failed again or were not read (--source, paused, out of time); (0, 0, 0) when the manifest
        cannot say
        (B13 round 21 Y28: the note told of an error that "may show again" over a file the same sync had
        converted; round 22 Z55: and over a file it had settled as unreadable or refused, never tried
        again). A row a safe-save re-keyed in this run is read under its new id, through the alias the rekey
        recorded: its old id reads as gone, which counted a file converted, or still to retry, as settled (B13
        round 23 A62)."""
        try:
            rows = []
            for sid, stable in self._legacy_moved:
                row = self.manifest.get_item(sid, stable)
                if row is None and (now := self.manifest.resolve_alias(sid, stable)) is not None:
                    row = self.manifest.get_item(sid, now)
                rows.append(row)
        except Exception:  # the report never fails over a count
            return 0, 0, 0
        current = settled = waiting = 0
        for row in rows:
            if row is not None and row.state in (RowState.LIVE, RowState.DATALESS):
                current += 1
            elif row is not None and _no_converter_stub(row) and not self._stub_settled(row):
                waiting += 1
            elif (
                row is None
                or row.state is RowState.TOMBSTONE
                or not (row.state_reason or "").startswith(CONVERSION_FAILED)
            ):
                settled += 1
        return current, settled, waiting

    def _stub_settled(self, row: ItemRow) -> bool:
        """True when ``row``'s ``no converter`` stub is one a later sync never reads again, whatever converter
        it has: a label rule withholds its suffix (an image, a .msg, msg-mime's own refusal of a binary .msg
        among them), or it is an image or a recording that reading means a download for (a Graph item, an
        online-only file), which a re-read never fetches (``_no_converter``; ``_reread`` refuses a Graph
        source and ``_recording_candidates`` reads stubs through a LocalArm only). The suffixes are the
        converters' own, not this run's registry, which claims no recording when there is no media helper,
        the case that stubs one (B13 round 24 B73). Any other is read again by the first sync with a
        converter for its type: the OCR engine for an image (built, and ``[convert] ocr`` / ``AGENTSYNC_OCR``
        not switched off; ``[convert] recordings`` for a recording), so a stub left while a switch is off
        waits too (``_lacks``, ``_reread_targets``; B13 round 23 A63, round 24 B75)."""
        suffix = Path(row.name).suffix.lower()
        if self.registry.policy.labels_active and suffix in label_withheld_suffixes():
            return True
        graph = any(s.kind.is_graph for s in self.config.sources if s.id == row.source_id)
        engine_only = suffix in ImageConverter.extensions or suffix in RecordingConverter.extensions
        return engine_only and read_needs_download(graph=graph, dataless=row.dataless)  # C1257

    def _rescreen_left(self) -> int:
        """The [policy] re-screen's backlog after this run, as STATE.md's line counts it (mail only under
        the label reader's marker, C548); 0 when none is pending or the manifest cannot say (B13 round 16
        T33)."""
        try:
            pending = self.manifest.get_meta(_RESCREEN_META)
            return self.manifest.pending_named(_rescreen_suffixes(pending)) if pending else 0
        except sqlite3.Error:
            return 0

    def _after(self, report: CycleReport, status: str, *, ok_cycle: bool) -> None:
        """Step 12-13: last-success, heartbeats, finish_run, STATE.md (every cycle, failures included)."""
        now_iso = _iso(self.now())
        hb = self.config.state_paths.heartbeat
        selected = {src.id for src in self.selected}
        attempted = False  # a heartbeat write was tried this cycle
        for acc in self.accs.values():
            ok = ok_cycle and not acc.failed and not acc.auth_required and acc.pass_kind is not None
            if ok:
                self.manifest.set_last_success(acc.src.id, self.run_id)
            if acc.skipped_reason in ("paused", "retired"):
                continue
            if acc.src.id not in selected:
                continue  # only an alarm about a page of it (the published-page rescan): never attempted
            # the files it could not open, once every item is done: status repeats the count (C3721)
            self.manifest.record_source_errors(self.run_id, acc.src.id, acc.unopened)
            row = self.manifest.get_source(acc.src.id)
            # A Graph DELTA pass never claims a full listing, and holds nothing back for it: the deletions
            # Graph reports apply on it, and only a FULL pass checks absences. So, for the heartbeat's count
            # of incomplete passes alone (never the manifest's flag, nor the heartbeat's: round 6 G53), it
            # counts as listed; else every healthy Graph source would warn after three deltas with no command
            # to clear it (B13 round 5 F69).
            listed = acc.enumeration_complete or (acc.src.kind.is_graph and acc.pass_kind is PassKind.DELTA)
            if self.heartbeat_refused is not None:
                continue  # one refusal, not one per source (A84)
            attempted = True
            try:
                write_heartbeat(
                    hb,
                    acc.src.id,
                    run_id=self.run_id,
                    pass_kind=acc.pass_kind,
                    enumeration_complete=acc.enumeration_complete,
                    counts_as_listed=listed,
                    ok=ok,
                    auth_state=row.auth_state if row is not None else "ok",
                    now_iso=now_iso,
                )
            except PermissionError as exc:
                # this account cannot open it (its mode, another account's file): the CLI says it once, with
                # status's fix for it (round 23 ruling 5); a corrupt or full-disk heartbeat keeps the warning
                log.debug("heartbeat for %s not written: %s", acc.src.id, exc)
                self.heartbeat_refused = exc
            except (OSError, ValueError) as exc:
                log.warning("heartbeat for %s not written: %s", acc.src.id, exc)
        if self.heartbeat_refused is None and not attempted:
            # no source wrote one (every one paused, retired or unselected): its read is the only test, and a
            # refused read is a refused write (write_heartbeat reads first), said once by the CLI as when a
            # write is refused (B13 round 24 B71: the sync exited 0 and said nothing, status FAILed it). A
            # corrupt file is this pass's one warning, since the statuses' read of it is DEBUG and no
            # write_heartbeat says it (B13 round 46 C3004); another error keeps the statuses' WARNING
            try:
                read_heartbeat(hb)
            except PermissionError as exc:
                self.heartbeat_refused = exc
            except ValueError as exc:
                # exc names the path, so the line says it once (B13 round 47 C3216)
                log.warning("heartbeat is corrupt (%s); the next sync of a live source rewrites it", exc)
            except OSError:
                pass
        # hold-record.json keeps the state hold scopes, outside governance/ and apart from heartbeat.json, so
        # neither move aside lifts a hold; with every lost hold kept (B13 round 28 I89; round 29 C199, C170)
        with contextlib.suppress(Exception):
            governance.record_holds(self.config.state_paths.root)
        # purge-record.json keeps the purge lines the same way, from the audit trail at every pass's end, so
        # an install that purged before it existed has it too (B13 round 30 C381; ruling 34)
        with contextlib.suppress(Exception):
            governance.record_purges(self.config.state_paths.root)
        counts = Counter(counted_op(c).value for c in self.changes)  # a unit removed is no d (C2205)
        if retried := self._tally[
            "legacy_retried"
        ]:  # B13 round 22 Z35: the record says what this run made of them
            cleared = min(report.legacy_cleared, retried)
            self._tally["legacy_cleared"] = cleared
            settled = self._tally["legacy_settled"] = min(report.legacy_settled, retried - cleared)
            self._tally["legacy_waiting"] = min(report.legacy_waiting, retried - cleared - settled)  # A63
        # the one-shot re-read of a stub with a path, by outcome: the report says it too (B13 round 30 C362)
        self._tally["path_reread"] = report.path_reread
        self._tally["path_reread_current"] = report.path_reread_current
        self._tally["path_reread_failed"] = report.path_reread_failed
        self._tally["path_reread_unreadable"] = report.path_reread_unreadable  # of the failed (C626)
        self._tally["path_reread_refused"] = report.path_reread_refused
        self._tally["path_reread_waiting"] = report.path_reread_waiting
        self._tally["path_reread_held"] = report.path_reread_held  # of the failed (C754)
        counts.update(self._run_tally())
        if self._gate_blocked:  # the cause, read back by the next commit's carried note (C3444, ruling 222)
            counts["land_gate_blocked"] = 1
        self.manifest.finish_run(self.run_id, status=status, commit_sha=report.commit_sha, counts=counts)
        try:
            self.publisher.write_state(
                report,
                self._statuses(self.config.sources),
                carried=self._carried_state(report),
                kept_block=self._kept_land_gate_block(report),
            )
            self._append_state(self._state_extras())
        except (OSError, AgentSyncError) as exc:
            log.warning("STATE.md not written: %s", exc)

    def _carried_state(self, report: CycleReport) -> dict[str, CarriedLines]:
        """The alarm and error lines STATE.md shows for each configured source this run did not reach, from
        the last run that did (B13 round 7 H73): STATE.md is rewritten by every cycle, so a ``reconcile
        --source`` or ``accept-deletions`` of one source dropped another's alarm, which the waits say STATE.md
        keeps. Each source this run reached has its lines from this run stored first, as raw text with the
        run id, in the manifest meta :data:`_STATE_LINES_META`; a selected source a failed cycle never reached
        keeps its stored lines, and a source no longer configured is dropped. An unreadable store carries
        nothing and never fails the cycle."""
        selected = {src.id for src in self.selected}
        reports = {r.source_id: r for r in report.sources}
        try:
            raw = self.manifest.get_meta(_STATE_LINES_META)
            loaded = json.loads(raw) if raw else {}
        except (ValueError, sqlite3.Error) as exc:
            log.info("STATE.md: the carried alarm lines could not be read: %s", exc)
            loaded = {}
        stored: dict[str, CarriedLines] = {}
        for sid, raw_entry in loaded.items() if isinstance(loaded, dict) else ():
            if (entry := _carried_entry(raw_entry)) is not None:
                stored[sid] = entry
        kept: dict[str, CarriedLines] = {}
        ran = {sid for sid in selected if sid in self.accs}  # a cycle that failed first never reached some
        for src in self.config.sources:
            if src.id in ran:
                r = reports.get(src.id)
                kept[src.id] = CarriedLines(
                    report.run_id, tuple(r.alarms) if r else (), tuple(r.errors) if r else ()
                )
            elif src.id in stored:
                kept[src.id] = stored[src.id]
        try:
            self.manifest.set_meta(
                _STATE_LINES_META,
                json.dumps({sid: [c.run_id, list(c.alarms), list(c.errors)] for sid, c in kept.items()}),
            )
        except sqlite3.Error as exc:
            log.info("STATE.md: the alarm lines to carry could not be stored: %s", exc)
        return {sid: c for sid, c in kept.items() if sid not in ran and (c.alarms or c.errors)}

    def _run_tally(self) -> Counter[str]:
        """What this run adds to its ``runs.counts_json`` beside the change counts (CONTRACTS.md 16.28):
        integers only, so the setup report can say later what OCR did and whether the same files are
        converted run after run.  ``converted`` is always there, so a record without it is one from before
        these counts; ``ocr_ms`` and ``ocr_budget_s`` are there whenever the cycle had an engine.  Any
        other key that would be 0 is left out.

        ``converted``: files converted (the sum of ``SourceReport.converted``); ``converter_waiting``:
        files whose converter could not start, so nothing read them, never in ``converted``, counted in
        each run in which it still cannot (B13 round 18 V13, round 19 W2); ``converted_failed``: of
        those, conversions that failed (counted in each run it failed in: the file keeps its stub, and the
        same bytes are converted again in up to ``_CONVERT_RETRIES`` later runs (``_RETRY_META``); one whose
        converter could not start is not converted while it still cannot, and is converted, uncounted against
        the retries, in the first run where it starts; so a later run with none converted the file, gave it
        up or, while its converter still cannot start, left it unread, a wait that run counts in
        ``converter_waiting``; B13 round 18 V62, V67, V75, round 19 W53); ``legacy_retried``: failures an
        older build had settled for good that this run gave the bounded retries again (round 19 W18);
        ``legacy_cleared`` and ``legacy_settled``: of those, the ones this run made current and the ones it
        settled with no retry left (``_legacy_outcomes``), so the report, read days later, says so and keeps
        the retry words for the rest (B13 round 22 Z35, after Z55's note; together never more than
        ``legacy_retried``); ``legacy_waiting``: of those, the ``no converter`` stubs a later run reads again
        once a converter for them is ready, neither settled nor retried (B13 round 23 A63; with the two
        before it never more than ``legacy_retried``); ``legacy_pathed``: of the ``legacy_retried``, those
        whose stored reason named a folder on this Mac (``_names_a_path``), which the path re-read then never
        counts (B13 round 31 C506); ``path_reread``: stubs whose reason an older build
        wrote a path into that this run converted once more past their retries (``_retries``' one-shot, B13
        round 29 C181), ``path_reread_current`` and ``path_reread_failed`` the ones of them live now and still
        a stub, ``path_reread_unreadable`` and ``path_reread_refused`` the ones of the still a stub that
        are an unreadable or a refused stub (B13 round 32 C626), ``path_reread_held`` the ones of the still a
        stub that the cycle stubbed itself after a conversion that worked (a path too long for the sidecar, a
        duplicate; B13 round 33 C754), and ``path_reread_waiting`` the ones this run
        queued for it and did not read, which a later sync of their source reads (``_path_outcomes``, B13
        round 30 C362);
        ``converted_unreadable``: of those, conversions whose
        result is an UNREADABLE stub (encrypted, not the type its name says, no text).  An Office name's
        container rejection (bytes not a ZIP at offset 0: ``convert._container_screen``, B13 round 45 C2924)
        and a zero-byte file (C1466) are never stored, and the cycle decides when to convert them again
        (``_container_moved``, C3046, C3096); any other UNREADABLE result is cached and not converted again
        under the same action key, except that ``_reread_family_stubs`` reads a family-mismatch stub once
        more (C2925) and ``_reread_zero_byte_stubs`` an older build's zero-byte mismatch once (C2219; B13
        round 47 C3265).  Never in ``converted_failed`` (§16.45 R2); ``converted_seen``:
        of those, files whose own pages were made from the same bytes by an earlier run
        (``_converted_before``; a copy of a file is not one); ``converted_again``: of those, when the bytes
        were last converted in the run just before.  ``rescreened``: of the converted (not of the
        ``converted_seen``: a label-rule change gives a new action key, B13 round 8 J30), files converted
        again because a [policy] or secret-rule change forgot their hashes (B13 round 5 F35);
        ``rescreened_unchanged``: of those, the ones whose pages came out the same; ``rescreened_reader``: of
        ``rescreened``, the mail the label reader's re-screen marked (``_RESCREEN_READER_META``), never in
        ``converted_seen``: the reader's revision is no converter option (B13 round 31 C517, C518).
        ``cache_served``: conversions served from the converter cache (``ConversionResult.from_cache``): a
        serve of an entry no earlier conversion in this run stored, and whose row an earlier run made
        (``Manifest.record_cache``; B13 round 49 C3649), there, 0 included, whenever the run
        recorded a cache row: an Office container rejection or a zero-byte file reads no cache, though its row
        is recorded, so the setup report counts serves from this key and, for a run without it, from the cache
        index as before (B13 round 48 C3450, lead call 12).
        ``reread`` and ``reread_kept``: files read again for what their converter has gained, and those
        of them that kept their page.  ``reread_first``: of the ``reread``, those whose bytes were read for
        the first time (a no-converter stub's re-read is the first read of its bytes), so they are in
        ``converted`` too.  ``reread_left``: files on this Mac still to read again when the
        cycle stopped looking, over the sources it looked at (``_reread_source``); ``loop.next_step`` words
        its "sync again" note from it.  ``reread_waits``: files on this Mac whose re-read waits for a
        converter that could not start in this cycle, never in ``reread_left``: another sync does not read
        them while it cannot, so ``loop.next_step`` says so instead of "sync again" (B13 round 18 V57).
        ``ocr_ms``: milliseconds the helper ran; ``ocr_budget_s``: the cycle's OCR time; ``ocr_over``: 1
        when it was used up; ``ocr_down``: 1 when the helper stopped working; ``ocr_deferred``: files left
        for a later cycle's OCR (``_ocr_waits``); ``ocr_without_budget`` and ``ocr_without_down``: files
        converted without the engine for either reason; ``ocr_failed``: files the engine failed on (a
        helper failure, or the file's own time limit); ``ocr_page_cap`` and ``ocr_picture_cap``:
        conversions that say a count limit left pages or pictures unread.  ``ocr_helper_failed``: 1 when the
        OCR helper was not working, found so at the cycle's start or stopping in it (``ocr_down`` is only the
        latter): no recording is read then, in any mode, so ``loop.next_step`` words every recording that
        waits as waiting for the OCR helper (B13 round 40 C1841).

        ``reread_for`` is the one key that is no count: what this run's re-read looked for
        (``_reread_number`` of ``_capabilities``), there when the run brought a source's re-read record
        up to date (``_reread_source``).  The report holds each source's stored record against the newest
        one, and so knows a record an earlier build or another engine left from one this build wrote."""
        tally = Counter({key: count for key, count in self._tally.items() if count})
        tally["converted"] = self._tally["converted"]
        # there whenever the run recorded a cache row, so a record without it beside a moved row is an earlier
        # build's (B13 round 48 C3450)
        tally.pop("cache_recorded", None)
        if self._tally["cache_recorded"]:
            tally["cache_served"] = self._tally["cache_served"]
        if self._reread_n:
            tally["reread"] = self._reread_n
        if self._reread_first:
            tally["reread_first"] = self._reread_first
        if self._reread_kept:
            tally["reread_kept"] = self._reread_kept
        if self._reread_left:
            tally["reread_left"] = self._reread_left
        if self._reread_options:
            tally["reread_options"] = self._reread_options
        if self._reread_waiting:
            tally["reread_waits"] = self._reread_waiting
        if self._reread_looked:
            tally["reread_for"] = _reread_number(self._capabilities())
        if self.ocr is not None:
            tally["ocr_ms"] = round(self.ocr.spent_s * 1000)
            tally["ocr_budget_s"] = round(_OCR_BUDGET_S)
            if self.ocr.spent_s >= _OCR_BUDGET_S:
                tally["ocr_over"] = 1
            if self.ocr.down:
                tally["ocr_down"] = 1
        if self.publisher.ocr_down or (self.ocr is not None and self.ocr.down):
            tally["ocr_helper_failed"] = 1  # no recording is read while it fails (C1841)
        return tally

    def _tally_ocr(self, result: ConversionResult, *, lacks: bool, plain: bool) -> None:
        """Count what OCR left unread of one conversion (``_run_tally``).  ``lacks``: the result is one
        this cycle's registry would read the file again for (``_lacks``); ``plain``: it was converted with
        the registry that has no engine (``_converting``)."""
        if self.ocr is None:
            return
        said = " ".join([result.reason or "", *(unit.summary for unit in result.units)])
        if _PAGE_CAP_MARK in said:
            self._tally["ocr_page_cap"] += 1
        if _PICTURE_CAP_MARK in said:
            self._tally["ocr_picture_cap"] += 1
        if not lacks or result.converter_version == _UNAVAILABLE:
            # a converter that could not start read nothing, so OCR left nothing unread; ``lacks`` is True of
            # it once the converter answers, which may be this cycle's next call (B13 round 18 V64)
            return
        if not plain:
            self._tally["ocr_failed"] += 1
        else:
            self._tally["ocr_without_down" if self.ocr.down else "ocr_without_budget"] += 1

    def _converted_before(self, outs: Sequence[OutputRow], key: str) -> int | None:
        """The run that last converted under ``key`` (the bytes and the converter), for a file whose own
        pages were made under it; None for any other file.  ``outs``: the file's output rows from before
        this conversion.

        ``Manifest.cache_last_used`` goes by the key alone.  Asked for every file, it called a second file
        with the bytes of one the run before had converted (a copy, a re-export, one attachment saved
        twice) a file converted again, and the setup report read that as a loop."""
        if not key or all(o.action_key != key for o in outs):
            return None
        return self.manifest.cache_last_used(key)

    @staticmethod
    def _stored_conversion(name: str, staged: Path, result: ConversionResult) -> bool:
        """Whether ``convert_file`` stored ``result`` in the converter cache, so the cache index row describes
        it: not served from the cache, and neither a zero-byte file (C1466) nor an Office name's container
        rejection (bytes not a ZIP at offset 0, ``convert._container_screen``, C2924), which are answered
        before the cache and never stored (B13 round 48 C3450, lead call 12)."""
        if result.from_cache or result.content_sha256 == _EMPTY_SHA256:
            return False
        if result.status is ConversionStatus.UNREADABLE and name.lower().endswith(
            content_policy.OOXML_SUFFIXES
        ):
            try:
                return content_policy.zip_at_offset_0(staged)
            except OSError:
                return False
        return True

    def _tally_converted(self, result: ConversionResult, prior: int | None) -> None:
        """Count one conversion (``_run_tally``).  ``prior``: the run that last converted the file's bytes
        when its own pages were made from them (``_converted_before``), None otherwise."""
        self._tally["converted"] += 1
        if result.status is ConversionStatus.FAILED:
            self._tally["converted_failed"] += 1
        elif result.status is ConversionStatus.UNREADABLE:
            self._tally["converted_unreadable"] += 1
        if prior is not None and prior < self.run_id:
            self._tally["converted_seen"] += 1
            if prior == self.run_id - 1:
                self._tally["converted_again"] += 1

    def _state_extras(self) -> list[str]:
        """STATE.md sections the publisher does not render: Graph sign-in and token source (C15 section 9
        item 4), the network gate, legal/records holds (item 40) and queued purges (item 38)."""
        lines: list[str] = []
        graph_live = [s.id for s in self.selected if s.kind.is_graph and s.is_live]
        if graph_live:
            lines += ["## Graph sign-in", ""]
            if self.auth is not None:
                try:
                    method = self.auth.status().sign_in_method or "unknown"
                except Exception as exc:  # the cache may be unreadable; STATE.md still says so
                    method = f"unknown ({type(exc).__name__})"
                lines.append(f"sign_in_method: {method}")
                lines.append(f"token_source: {self.auth.last_token_source or 'none this run'}")
                if self.auth.last_token_source not in (None, "broker", "cache") and method == "broker":
                    lines.append("alarm: the broker account's token did not come from the broker")
            lines.append(f"network: {self.client_problem or 'online'}")
            lines.append("")
        lines += self._rescreen_lines()
        retention = list(self.retention_lines)
        if not retention and self.gov.archive:
            retention.append(f"- {governance.ARCHIVE_KEEPS_HISTORY}")
        elif not retention:
            try:
                state, detail = governance.compaction_state(self.repo, self.gov, now=self.now())
            except AgentSyncError:
                state, detail = "ok", ""
            if state != "ok":
                retention.append(f"- {state}: {detail}")
        if retention:
            lines += ["## Retention", "", *retention, ""]
        try:
            lines += governance.hold_state_lines(self.config.state_paths.root, self.gov)
        except governance.GovernanceError:
            # a hold list that cannot be read is no empty one; the other extras stay (B13 round 29 C204), one
            # this account cannot open too, and a hold record is named as itself (B13 round 30 C348, C349)
            root = self.config.state_paths.root
            record = governance.hold_list_state(root) == "record"
            what = governance.HOLD_RECORD_ROLE if record else "the hold list"
            # the holds that read, above it, as status lists them: the config's, the list's and those only
            # the audit trail keeps, read without the record (B13 round 30 C349's review)
            shown = list(governance.config_holds(self.gov))
            with contextlib.suppress(AgentSyncError):
                listed = governance.state_holds(root)
                shown += [*listed, *governance.audit_lost_holds(root, listed)]
            lines += [
                "## Legal / records holds",
                "",
                *(governance.hold_line(h) for h in shown),
                f"- {what} cannot be read; purge and compaction stay suspended: status's "
                "governance.hold line says why",
                "",
            ]
        try:
            queued, kept = governance.partition_purges(self.config.state_paths, config=self.config)
        except governance.GovernanceError:  # its own FAIL in status; no queue invited (C348)
            queued, kept = [], []
        if queued or kept:
            lines += ["## Queued purges", ""]
        root = self.config.state_paths.root
        if queued and governance.hold_list_unread(root):
            # split as status and the loop split it: no purge invited over a hold list that lost a hold or
            # cannot be read, nor under a hold (B13 round 29 C204; ruling 32)
            lines.append(
                f"- {plural(len(queued), 'purge request')} waiting; {governance.hold_list_wait(root)}: "
                "status's governance.hold line says why"
            )
            queued = []
        held: list[tuple[governance.QueuedPurge, list[governance.Hold]]] = []
        if queued:
            with contextlib.suppress(Exception):  # holds that cannot be read: each runnable, as status
                queued, held = governance.held_purges(root, self.gov, queued)
        if held:
            lines.append(f"- {governance.held_words(held)}")
        if queued:
            exits = "; it exits 1 with the held ones still queued" if held else ""
            lines.append(
                f"- {plural(len(queued), 'purge request')} waiting; preview with "
                f"`{skill.AGENTSYNC_BIN} purge --queue --dry-run`, then run "
                f"`{skill.AGENTSYNC_BIN} purge --queue` (rewrites history){exits}"
            )
        lines += [f"- {line}" for line in governance.kept_lines(kept)]
        if queued or kept:
            lines.append("")
        return lines

    def _append_state(self, lines: Sequence[str]) -> None:
        if not lines:
            return
        path = self.config.layout.state_md
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        _write_atomic(path, text.rstrip("\n") + "\n\n" + "\n".join(lines).rstrip("\n") + "\n")

    # ---- pages deleted by hand (B13 round 48 C3534, ruling 224) ------------------------------------------
    def _said_removals(self) -> set[str]:
        """The mirror paths this run's own bookkeeping removes, each page's ``.files/`` sidecar folder with
        it: a delete's page and a rename's old path among its changes (and the changes of the earlier failed
        runs (blocked or not), which this commit holds), the deletion notices and orphans a new start removed,
        the kept pages a complete pass swept, the pages recovery's repair removed, and the committed pages a
        redaction moved off a credential-bearing name. An add's or a change's page is never one: a page a
        blocked run rewrote and the person deleted is put back, not committed as gone under an ``m`` (B13
        round 48 C3534, ruling 224); only its sidecar folder is, which a rewrite prunes, while the page is
        there."""
        blocked = [
            c
            for run in self.manifest.failed_runs_with_changes(self.run_id)
            for c in self.manifest.run_changes(run)
        ]
        rows = [*self._carried, *self.changes, *blocked]
        said = _removed_paths(rows)
        said |= {*self._notices_gone, *(self._orphans_gone or []), *self._swept}
        said |= self._recovered_orphans | self._redacted_gone
        rewritten = {c.path for c in rows if c.op is not ChangeOp.DELETED and (self.repo / c.path).is_file()}
        return _with_sidecar_folders(said) | (_with_sidecar_folders(rewritten) - rewritten)

    def _unsaid_deletions(self) -> tuple[list[str], list[str]]:
        """``(owned, unowned)``: the mirror files deleted since HEAD that no removal of this run accounts for
        (:meth:`_said_removals`, a page's ``.files/`` sidecars with it), split by whether a page an output row
        owns (or a new start keeps, P117) holds them: an owned one was deleted by hand, an unowned one is an
        orphan, which recovery's repair would remove all the same.

        ``owned`` also takes each page HEAD never held that a current non-tombstone output row of a live item
        owns and that is not on disk (:meth:`_unheld_missing_pages`): a blocked run's new page, moved out by
        hand, left no ``D`` for git to report, so it was never put back and the next commit read ``0a``
        (B13 round 50 C3912, ruling 256)."""
        gone = gitops.deleted_since_head(self.repo)
        unheld = self._unheld_missing_pages()
        self._unheld_missing = set(unheld)
        if not gone and not unheld:
            return [], []
        said = _with_sidecar_folders(self._said_removals())
        kept = _kept_pages(self.config, self.manifest)
        owned: list[str] = []
        unowned: list[str] = []
        for rel in gone:
            if gitops.covered(rel, said):
                continue
            page = _page_of(rel, lambda p: self.manifest.output_by_path(p) is not None or p in kept)
            (owned if page is not None else unowned).append(rel)
        listed = set(owned)
        owned += [page for page in unheld if page not in listed and not gitops.covered(page, said)]
        return owned, unowned

    def _unheld_missing_pages(self) -> list[str]:
        """The mirror pages HEAD does not hold, with no file at their path, that a current non-tombstone
        output row of a live item owns (B13 round 50 C3912, ruling 256): the earlier failed runs' recorded
        non-``DELETED`` change paths, a small set, every run, and in RECONCILE every output row too, which
        heals a home whose blocked rows a ``0 changes`` commit already cleared."""
        paths = {
            c.path
            for run in self.manifest.failed_runs_with_changes(self.run_id)
            for c in self.manifest.run_changes(run)
            if c.op is not ChangeOp.DELETED
        }
        if self.mode is CycleMode.RECONCILE:
            paths |= {o.output_path for o in self.manifest.iter_outputs()}
        missing: set[str] = set()
        for path in sorted(paths):
            if os.path.lexists(self.repo / path):
                continue
            out = self.manifest.output_by_path(path)
            if out is None or out.status is OutputStatus.TOMBSTONE or out.output_path != path:
                continue
            item = self.manifest.get_item(out.source_id, out.stable_id)
            if item is None or item.state not in (RowState.LIVE, RowState.DATALESS):
                continue
            missing.add(path)
        if not missing:
            return []
        # Batched (C3613's argv limit: a RECONCILE over thousands of missing pages), and an unreadable HEAD
        # takes no page for one HEAD never held, so the HEAD restore runs as before (release candidate
        # 2026-11-29).
        try:
            held = gitops.head_files(self.repo, sorted(missing))
        except AgentSyncError:
            return []
        return sorted(missing - held)

    def _put_back_deleted_pages(self) -> None:
        """Put back, just before the land gate, every mirror page (or sidecar) deleted in the worktree that no
        removal of this run accounts for: a page moved away by hand while its source is unchanged was
        committed as a deletion under ``sync: 0a 0m 0r 0d`` and never written back, as an unchanged row is
        settled without a fetch (B13 round 48 C3534, ruling 224). A page is put back as its row's current
        output: HEAD's copy when HEAD's bytes hash to the row's ``page_sha256``; else (a blocked or failed run
        rebuilt it) its item is rebuilt from the converter cache, and the commit carries that run's change;
        with no cache copy, HEAD's copy, the item set MAYBE_CHANGED so the next sync fetches it again, and a
        WARNING saying the page is the last commit's version (B13 round 49 C3655, ruling 236). Each is made
        owner-only, said by a WARNING, and counted per source for the commit body's note."""
        owned, _unowned = self._unsaid_deletions()
        if not owned:
            return
        unheld = self._unheld_missing
        made = sorted({d for rel in owned for d in _missing_folders(self.repo, rel)})
        rebuilt, behind = self._rebuild_moved_pages(owned)
        self._rebuilt_unheld = {page for page in unheld if page in rebuilt}
        # a page HEAD never held has no copy to restore: rebuilt from the cache or left for the next sync
        rest = [rel for rel in owned if _page_of(rel, lambda p: p in rebuilt) is None and rel not in unheld]
        try:
            back = gitops.restore_from_head(self.repo, rest)
        except AgentSyncError as exc:  # left deleted: commit_cycle refuses to commit them
            # a count and the first line, never the argv: a GitError's message joins every pathspec (C3613)
            why = (
                f"git {exc.argv[0] if exc.argv else ''} failed ({exc.returncode}): {_first_line(exc.stderr)}"
                if isinstance(exc, GitError)
                else _first_line(str(exc))
            )
            log.warning(
                "%s deleted by hand could not be put back from the last commit (first: %s): %s; the next "
                "sync tries again",
                plural(len(rest), "mirror file"),
                rest[0],
                why,
            )
            back = []
        for folder in made:
            with contextlib.suppress(OSError):
                folder.chmod(0o700)
        restored: list[tuple[str, str]] = []
        asked = set(rest)  # a set: a list's membership test is quadratic over thousands of pages (C3613)
        for rel in [*back, *(r for r in owned if r not in asked)]:
            path = self.repo / rel
            with contextlib.suppress(OSError):
                if path.is_file() and not path.is_symlink():
                    path.chmod(0o600)
            page = _sidecar_page(rel, lambda p: (self.repo / p).is_file()) or rel
            sid = self._page_source(page)
            if rel in unheld and page not in rebuilt:  # no committed copy and no cache copy (C3912)
                out = self.manifest.output_by_path(page)
                if out is not None:
                    self.manifest.set_verdict(out.source_id, out.stable_id, Verdict.MAYBE_CHANGED)
                log.warning(
                    "%s: %s was deleted by hand and has no committed copy; it could not be rebuilt from the "
                    "converter cache, so the next sync converts its source again",
                    sid,
                    rel,
                )
                continue
            self._hand_deleted.setdefault(sid, set()).add(page)
            restored.append((sid, page))
            if page in rebuilt:
                how = "rebuilt as its source's current version from the converter cache"
            elif page in behind:
                how = (
                    "restored from the last commit, which is not yet its source's latest version; the next "
                    "sync fetches it again"
                )
            else:
                how = "restored from the last commit"
            log.warning(
                "%s: %s was deleted by hand; %s (to drop a page, exclude its source file)", sid, rel, how
            )
        # durable, so the commit that lands a blocked or failed run names its restores too (C3714)
        self.manifest.record_run_restores(self.run_id, restored)

    def _rebuild_moved_pages(self, owned: Sequence[str]) -> tuple[set[str], set[str]]:
        """``(rebuilt, behind)`` among the pages ``owned`` (files deleted by hand) belong to: a page whose
        row's ``page_sha256`` is not what HEAD holds (a blocked or failed run rebuilt it, C3655) has its item
        rebuilt from the converter cache (``rebuilt``); one the cache cannot serve is left for HEAD's copy,
        its item set MAYBE_CHANGED (``behind``). A row with no hash leaves the page to HEAD's copy. HEAD's
        hashes unreadable: every page is HEAD's copy, which may be older than its row, so each is ``behind``,
        its item MAYBE_CHANGED (B13 round 49 C3655 review)."""
        rows: dict[str, OutputRow] = {}
        for rel in owned:
            page = _page_of(rel, lambda p: self.manifest.output_by_path(p) is not None)
            out = self.manifest.output_by_path(page) if page is not None else None
            if page is not None and out is not None and out.page_sha256:
                rows[page] = out
        if not rows:
            return set(), set()
        try:
            head = gitops.head_blob_sha256s(self.repo, sorted(rows))
        except AgentSyncError as exc:
            log.warning(
                "could not read the last commit's copy of the pages deleted by hand: %s",
                _first_line(str(exc)),
            )
            for out in rows.values():  # HEAD's copy may be older than the row: fetch it again
                self.manifest.set_verdict(out.source_id, out.stable_id, Verdict.MAYBE_CHANGED)
            return set(), set(rows)
        moved: dict[tuple[str, str], list[str]] = {}
        for page, out in sorted(rows.items()):
            if head.get(page) != out.page_sha256:
                moved.setdefault((out.source_id, out.stable_id), []).append(page)
        rebuilt: set[str] = set()
        behind: set[str] = set()
        for (sid, stable_id), pages in sorted(moved.items()):
            item = self.manifest.get_item(sid, stable_id)
            try:
                redone = (
                    _republish_from_cache(
                        self.config, self.manifest, self.publisher, self.cache, item=item, run_id=self.run_id
                    )
                    if item is not None
                    else None
                )
            except (AgentSyncError, OSError) as exc:
                log.warning("%s/%s: rebuild from cache failed: %s", sid, stable_id, _first_line(str(exc)))
                redone = None
            if redone is None or not all((self.repo / p).is_file() for p in pages):
                self.manifest.set_verdict(sid, stable_id, Verdict.MAYBE_CHANGED)
                behind.update(pages)
            else:  # its change is the blocked run's, which the commit carries
                rebuilt.update(pages)
        return rebuilt, behind

    def _accounted_deletions(self) -> tuple[set[str], list[MirrorChange]]:
        """For the commit: the mirror paths its deletions may hold (:meth:`_said_removals`, each page's
        sidecar folder, and the orphans no output row owns), and a ``DELETED`` change for each deleted page
        none of this run's changes names and that is no deletion notice (an orphan, a page recovery's repair
        removed, a name a redaction moved off), so the subject's ``d`` counts every page the commit deletes:
        it said ``0d`` over a ``D`` (C3534, ruling 224). A page deleted by hand and not put back is in
        neither, so ``commit_cycle`` refuses it. A path the subject's netted changes (``_commit_view``) name
        is counted there already: a blocked rename a→b this run's edit of b continues read ``1r 1d`` (B13
        round 48 C3534 with C3443)."""
        said = self._said_removals()
        _owned, unowned = self._unsaid_deletions()
        accounted = _with_sidecar_folders(said | set(unowned))
        named = _paths_of([*self._commit_view, *self._carried, *self.changes]) | set(self._notices_gone)
        gone = gitops.deleted_since_head(self.repo)
        present = set(gone)
        pages = [
            rel
            for rel in gone
            if rel not in named
            and gitops.covered(rel, accounted)
            and rel.endswith(".md")
            and _sidecar_page(rel, lambda p: p in present or (self.repo / p).is_file()) is None
        ]
        return accounted, [MirrorChange(ChangeOp.DELETED, rel, self._page_source(rel), "") for rel in pages]

    # ---- commit -------------------------------------------------------------------------------------------
    def _commit(self, statuses: Sequence[SourceStatus], *, dirty: bool | None = None) -> str | None:
        if not (gitops.has_changes(self.repo) if dirty is None else dirty):
            log.info("no content change: no commit")
            return None
        self.publisher.write_state_snapshot(statuses)
        self._carry_blocked_changes()
        self._commit_view = _adds_against_head(self.repo, self._commit_view)
        source_ids = [*self._subject_sources(), *(c.source_id for c in self._carried)]
        # built only when an alarm needs it: no read of any source's path on a commit with none (C1025)
        alarmed = any(a.alarms for a in self.accs.values())
        cut = _source_folder_spellings(self.config.sources) if alarmed else []
        notes = [
            f"{a.src.id}: {_committed_alarm(alarm, cut)}" for a in self.accs.values() for alarm in a.alarms
        ]
        by_source = Counter(self._page_source(rel) for rel in self._notices_gone)
        notes += [
            f"{sid}: {plural(n, 'deletion notice')} removed ({notice_gone_why(n)})"
            for sid, n in sorted(by_source.items())
        ]
        notes += _carried_notes(self._carried_through, self._carried_causes)
        notes += _carried_restore_notes(
            {run: self.manifest.run_restores(run) for run in self._carried_causes}, self._carried_causes
        )
        notes += [
            f"{sid}: {plural(len(pages), 'mirror page')} deleted by hand "
            f"{'was' if len(pages) == 1 else 'were'} restored; to drop a page, exclude its source file"
            for sid, pages in sorted(self._hand_deleted.items())
        ]
        accounted, uncounted = self._accounted_deletions()
        # a page HEAD never held that the put-back rebuilt and no carried row names is an add (C3912)
        named = _paths_of([*self._commit_view, *self._carried, *self.changes])
        uncounted += [
            MirrorChange(ChangeOp.ADDED, page, self._page_source(page), out.stable_id if out else "")
            for page in sorted(self._rebuilt_unheld)
            if page not in named and (self.repo / page).is_file()
            for out in [self.manifest.output_by_path(page)]
        ]
        source_ids += [c.source_id for c in uncounted]
        body = gitops.commit_body(
            [*self.changes, *uncounted], run_id=self.run_id, mode=self.mode.value, notes=notes
        )
        subject = gitops.commit_subject([*self._commit_view, *uncounted], source_ids)
        sha = gitops.commit_cycle(self.repo, subject, body, accounted=accounted)
        if sha is not None:
            self._landed_sha = sha  # before any step below can raise (B13 round 49 C3642)
            self._commit_holds_mirror = _commit_holds_mirror(self.repo, sha)
            tree = gitops.head_tree_sha(self.repo)
            if tree is not None:
                self.manifest.set_tree_sha(tree)
            gitops.tag_published(self.repo, sha)
        return sha

    # ---- dry run ------------------------------------------------------------------------------------------
    def _run_dry(self) -> CycleReport:
        runs = self.manifest.last_runs(1)
        # the number the real run takes: a new manifest continues the repo's (E9), a restored one too (P137)
        last = runs[0][0] if runs else 0
        if not runs or _recorded_run_hint(self.config) > last:
            last = max(last, _highest_recorded_run(self.config))
        self.run_id = last + 1
        arms = build_arms(self.config, self.manifest, self.client, persist_page_links=False)
        for src in self.selected:
            acc = self._acc(src)
            arm = arms.get(src.id)
            if not src.is_live or arm is None:
                acc.skipped_reason = src.state.value if not src.is_live else (self.client_problem or "no arm")
                continue
            try:
                with _gc_paused():
                    scan, pc, _rows, _fast, _restamp = self._scan_and_classify(src, arm, set())
            except AuthRequiredError as exc:
                acc.auth_required = True
                acc.errors.append(f"auth: {exc}")
                continue
            except Exception as exc:
                if _manifest_unreadable(exc):  # no source's failure: the CLI's state line and exit 65
                    raise
                acc.failed = True
                acc.errors.append(_one_line(f"{type(exc).__name__}: {exc}"))
                continue
            del scan, pc
        return self._report(None)

    # ---- per source ---------------------------------------------------------------------------------------
    def _acc(self, src: SourceConfig) -> _SourceAcc:
        acc = self.accs.get(src.id)
        if acc is None:
            acc = self.accs[src.id] = _SourceAcc(src)
        return acc

    def _run_source(self, src: SourceConfig, arm: SourceArm | None, fp_changed: set[str]) -> None:
        acc = self._acc(src)
        if src.state is SourceState.PAUSED:
            acc.skipped_reason = "paused"
            self.manifest.record_source_pass(
                self.run_id, src.id, pass_kind=None, enumeration_complete=False, cursor_reset=False,
                counts={}, skipped_reason="paused",
            )  # fmt: skip
            return
        if src.state is SourceState.RETIRED:
            self._retire(src, acc)
            return
        if arm is None:
            acc.skipped_reason = self.client_problem or "no Graph client this cycle"
            acc.alarms.append(acc.skipped_reason)
            if acc.skipped_reason.startswith(NETWORK_POLICY_FAILED):  # TLS / proxy / PAC: failed, not skipped
                acc.failed = True
                acc.errors.append(acc.skipped_reason)
            self.manifest.record_source_pass(
                self.run_id, src.id, pass_kind=None, enumeration_complete=False, cursor_reset=False,
                counts={}, skipped_reason=acc.skipped_reason,
            )  # fmt: skip
            return
        try:
            self._sync_source(src, arm, acc, fp_changed)
            self._retry_load(
                src.id
            )  # read once a cycle, so an entry for a removed file goes (B13 round 18 V63)
            if src.kind.is_graph:
                row = self.manifest.get_source(src.id)
                if row is not None and row.auth_state != "ok":
                    self.manifest.set_auth_state("ok", [src.id])
        except AuthRequiredError as exc:
            log.error("source %s: sign-in required: %s", src.id, exc)
            state = "REAUTH_REQUIRED"
            if isinstance(exc, AuthBlockedError):  # C15 1.5: name the tenant decision, not just "sign in"
                state = f"REAUTH_REQUIRED ({exc.state}{', ' + exc.aadsts if exc.aadsts else ''})"
            acc.auth_required = True
            acc.errors.append(f"auth {state}: {_one_line(str(exc))}")
            self.manifest.stage_cursor(src.id, None, self.run_id)
            self.manifest.set_auth_state("REAUTH_REQUIRED", [src.id])  # the manifest keeps the coarse state
            self._record_error(src, acc, state)
        except GraphThrottled as exc:
            acc.failed = True
            acc.errors.append(f"throttled: retry after {exc.retry_after:.0f}s")
            self.manifest.stage_cursor(src.id, None, self.run_id)
            self._record_error(src, acc, "throttled")
        except Exception as exc:  # isolate: this source fails, the others continue
            if _manifest_unreadable(exc):  # every later write hits the same file (B13 round 19 W41)
                raise
            log.exception("source %s failed", src.id)
            acc.failed = True
            acc.errors.append(_one_line(f"{type(exc).__name__}: {exc}"))
            self.manifest.stage_cursor(src.id, None, self.run_id)
            self._record_error(src, acc, _one_line(f"{type(exc).__name__}: {exc}"))

    def _record_error(self, src: SourceConfig, acc: _SourceAcc, error: str) -> None:
        try:
            self.manifest.record_source_pass(
                self.run_id,
                src.id,
                pass_kind=acc.pass_kind,
                enumeration_complete=acc.enumeration_complete,
                cursor_reset=False,
                counts={k.value: v for k, v in acc.counts.items()},
                error=error,
            )
        except Exception:  # the manifest itself may be the problem; the report still carries the error
            log.exception("run_sources row for %s not written", src.id)

    def _scan_and_classify(
        self, src: SourceConfig, arm: SourceArm, fp_changed: set[str]
    ) -> tuple[ScanResult, PassClassification, dict[str, ItemRow], frozenset[str], frozenset[str]]:
        """Scan, then phase 1 with the H0 fast path.

        Returns (scan, classification, rows read, ids proved unchanged by the fast path, the subset of those
        whose stored last_verdict is not already UNCHANGED).  The source's rows
        are read once as light observation tuples; an observation identical to its row
        (``ClassifyContext.h0_unchanged``) is classified UNCHANGED without decoding its ``ItemRow``, and full
        rows are read only for the other observations and for known ids the pass did not observe (the
        deletion/safe-save candidates ``unseen_live`` used to return).  The local walk reuses the same index
        to skip getattrlist for files whose stat tuple did not move.
        """
        acc = self._acc(src)
        cursor_row = self.manifest.get_cursor(src.id)
        current = cursor_row.current if cursor_row is not None else None
        srow = self.manifest.get_source(src.id)
        full = (
            self.mode is CycleMode.RECONCILE
            or current is None
            or self.broke_stale
            or src.id in fp_changed
            or src.kind in (SourceKind.LOCAL, SourceKind.INBOX)
            # a drive whose first complete enumeration never finished (e.g. a resumed bootstrap) is not
            # baselined: its cursor may skip items, so keep enumerating in full until one pass completes
            or (src.kind is SourceKind.GRAPH_DRIVE and srow is not None and not srow.baseline_complete)
        )
        index = self.manifest.observation_index(src.id)
        cloud = cloud_provider_root(arm.root) if isinstance(arm, LocalArm) else None
        if isinstance(arm, LocalArm) and cloud is not None and cloud in self.held_clouds:
            alarm = (
                f"not read this pass: a walk under {cloud} timed out, so macOS is most likely waiting for "
                "you to click Allow on a privacy prompt: click Allow, then re-run the sync "
                "(nothing is deleted)"
            )
            scan = ScanResult(
                source_id=src.id,
                pass_kind=PassKind.FULL,
                items=(),
                new_cursor=None,
                enumeration_complete=False,
                alarms=(alarm,),
                listing_held=True,
            )
        else:
            if isinstance(arm, LocalArm):
                arm.known_h0 = index
                # the source on the kept inbox whose entry is not a folder, or cannot be read: the walk's
                # alarm names the folder as typed, never the link's target (B13 round 46 C3007, ruling 204),
                # read only by a root branch that fails and bounded there (round 47 C3311, C3211)
                arm.root_probe = functools.partial(_kept_inbox_shown, self.config, src)
                arm.kept_inbox_typed = functools.partial(_kept_inbox_typed, self.config, src)  # C3690
            try:
                scan = arm.scan(current, full=full)
            finally:
                if isinstance(arm, LocalArm):
                    arm.known_h0 = None
        if scan.listing_held and cloud is not None:
            self.held_clouds.add(cloud)
        acc.pass_kind = scan.pass_kind
        acc.enumeration_complete = scan.enumeration_complete
        acc.alarms += list(scan.alarms)
        named = self.forced_paths.get(src.id, set()) if self.forced_paths else set()
        acc.alarms += _withheld_lines(
            scan.withheld_paths,
            named,
            src.quiescence_s,
            # a named path with a row, the test _forced_ids reads (B13 round 47 C3259)
            {p for p in named if self.manifest.item_by_path(src.id, p) is not None},
        )
        if self.suppressions.items or self.suppressions.globs or self.audited:  # never come back (C15 7)
            kept = tuple(
                it
                for it in scan.items
                if not self.suppressions.matches(src.id, it.stable_id, it.rel_path)
                and not self.audited.matches(src.id, it.stable_id, it.rel_path)
            )
            if len(kept) != len(scan.items):
                log.info("%s: %d purged item(s) suppressed", src.id, len(scan.items) - len(kept))
                scan = dataclasses.replace(scan, items=kept)
        ctx = ClassifyContext(
            run_id=self.run_id, pass_kind=scan.pass_kind, written_at_ns=self.manifest.written_at_ns()
        )
        latest: dict[str, SourceItem] = {}
        for it in scan.items:
            latest[it.stable_id] = it
        fast = [it for sid, it in latest.items() if ctx.h0_unchanged(it, index.get(sid))]
        fast_ids = frozenset(it.stable_id for it in fast)
        slow = [it for it in scan.items if it.stable_id not in fast_ids]
        missing = sorted(
            sid for sid, r in index.items() if sid not in latest and not r.is_dir and r.state in _PRESENT
        )
        rows = self.manifest.get_items(src.id, [*(it.stable_id for it in slow), *missing])
        unseen = [rows[sid] for sid in missing if sid in rows]
        accepting = src.id in self.accept_deletions
        active = not accepting and self.manifest.breaker_active(src.id, _iso(self.now()))
        acc.live_rows = self.manifest.live_count(src.id)
        pc = _classify_pass(
            slow,
            rows,
            unseen,
            ctx,
            enumeration_complete=scan.enumeration_complete,
            live_rows=acc.live_rows,
            breaker=_NEVER_TRIPS if accepting else self.config.breaker,
            breaker_active=active,
            unchanged=fast,
        )
        for c in pc.verdicts:
            acc.settle(c.stable_id, c.verdict)
            if c.verdict is Verdict.CREATED:
                acc.created.add(c.stable_id)
        if pc.deletion_candidates:
            acc.counts[Verdict.DELETION_CANDIDATE] += len(pc.deletion_candidates)
        acc.breaker_tripped = pc.breaker_tripped and bool(pc.deletion_candidates or active)
        log.debug("%s: %d observation(s), %d via the H0 fast path", src.id, len(latest), len(fast_ids))
        restamp = frozenset(
            sid
            for sid in fast_ids
            if (r := index.get(sid)) is not None and r.last_verdict is not Verdict.UNCHANGED
        )
        return scan, pc, rows, fast_ids, restamp

    def _note_empty_dirs(
        self,
        source_id: str,
        stats: WalkStats | None,
        sentinel: str | None = None,
        *,
        root_missing: bool = False,
        root_path: Path | None = None,
        root_notdir: bool = False,
    ) -> None:
        """Store this walk's zero-child cloud folders (:data:`_EMPTY_DIRS_META`), whether its root was
        unlisted (:data:`_ROOT_UNLISTED_META`), the other folders it could not list
        (:data:`_UNLISTED_DIRS_META`), the kind of each (:data:`_UNLISTED_KINDS_META`; ``root_missing``, a
        root that does not exist, is ``UNKNOWN_MISSING`` for "." (B13 round 14 Q34), and ``root_notdir``, one
        that is not a folder, ``UNKNOWN_NOTDIR`` (B13 round 45 C2814)), what the provider folder
        of such a ``root_path`` says of its app's sign-in (:data:`_ROOT_MISSING_STATE_META`) and the
        ``sentinel`` it did not find (:data:`_SENTINEL_MISSING_META`), each written only on a change."""
        found = stats.empty_cloud_dirs if stats is not None else ()
        root = stats is None or stats.unknown_dirs == (".",)
        # in the walk's own order (P128), never sorted again
        other = [d for d in stats.unknown_dirs if d not in found and d != "."] if stats is not None else []
        why = stats.unknown_why if stats is not None else ()
        # an empty folder's kind is stored only for the root, which has its own wait (B13 round 36 C1004):
        # the others are empty_cloud_dirs, and their waits never read a kind
        kinds = {u.name: u.kind for u in why if u.kind != UNKNOWN_EMPTY or u.name == "."}
        missing_state = ""
        if stats is None and root_missing:
            kinds = {".": UNKNOWN_MISSING}
            provider = cloud_provider_root(root_path) if root_path is not None else None
            if provider is not None:
                from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module

                missing_state = doctor.provider_state(provider)
        elif stats is None and root_notdir:
            kinds = {".": UNKNOWN_NOTDIR}
        for key, value in (
            (_EMPTY_DIRS_META + source_id, json.dumps(list(found), ensure_ascii=False) if found else ""),
            (_ROOT_UNLISTED_META + source_id, "1" if root else ""),
            (_UNLISTED_DIRS_META + source_id, json.dumps(other, ensure_ascii=False) if other else ""),
            (
                _UNLISTED_KINDS_META + source_id,
                json.dumps(kinds, ensure_ascii=False, sort_keys=True) if kinds else "",
            ),
            (_ROOT_MISSING_STATE_META + source_id, missing_state),
            (
                _SENTINEL_MISSING_META + source_id,
                (sentinel or "") if stats is not None and stats.sentinel_present is False else "",
            ),
        ):
            if (self.manifest.get_meta(key) or "") != value:
                self.manifest.set_meta(key, value)

    @staticmethod
    def _observed_state(item: SourceItem, row: ItemRow | None) -> RowState:
        """State to store for an observation (quarantine/refusal sticks until a re-conversion clears it)."""
        if row is not None and row.state in (RowState.QUARANTINED, RowState.REFUSED):
            return row.state
        return RowState.DATALESS if item.dataless else RowState.LIVE

    def _sync_source(self, src: SourceConfig, arm: SourceArm, acc: _SourceAcc, fp_changed: set[str]) -> None:
        with _gc_paused():
            scan, pc, rows, fast_ids, restamp = self._scan_and_classify(src, arm, fp_changed)
            if scan.withheld or scan.withheld_paths:  # a new start keeps their pages (P117)
                self._withheld[src.id] = (frozenset(scan.withheld), frozenset(scan.withheld_paths))
            items = {it.stable_id: it for it in scan.items}
            slow_verdicts = (
                [c for c in pc.verdicts if c.stable_id not in fast_ids] if fast_ids else pc.verdicts
            )
            rows_before: dict[str, ItemRow | None] = {
                c.stable_id: rows.get(c.stable_id) for c in slow_verdicts
            }
            moved: set[str] = set()
            renamed: set[str] = set()  # the rows of ``moved`` whose path changed
            # ---- one transaction: observations, safe-save rekeys, derived paths, pending cursor -----------
            with self.manifest.transaction():
                self.manifest.touch_observed(src.id, fast_ids, run_id=self.run_id, verdict_changed=restamp)
                self.manifest.touch_withheld(src.id, scan.withheld, run_id=self.run_id)
                observations: list[tuple[SourceItem, Verdict, RowState]] = []
                for c in slow_verdicts:
                    item = items[c.stable_id]
                    row = rows_before[c.stable_id]
                    if c.verdict is Verdict.DELETED:
                        if row is None:
                            continue  # a tombstone for an id we never had
                        state = row.state
                    else:
                        state = self._observed_state(item, row)
                        if row is not None and row.dataless and not item.dataless and not item.is_dir:
                            # downloaded since the last pass: on this Mac now, so it can be read again
                            self._reread_reopen(src)
                    observations.append((item, c.verdict, state))
                    if c.prev_path is not None or c.verdict is Verdict.METADATA_ONLY:
                        moved.add(c.stable_id)
                    if c.prev_path is not None:
                        renamed.add(c.stable_id)
                self.manifest.upsert_observed_many(observations, run_id=self.run_id, existing=rows)
                for new_id, old_id in pc.safe_saves:
                    self._rekey_credential(src.id, old_id, new_id)  # before the old id's row goes
                    self.manifest.rekey(src.id, old_id, new_id)
                scope_root = getattr(arm, "scope_root", None)
                if src.kind is SourceKind.GRAPH_DRIVE and callable(scope_root):
                    root_id = scope_root()
                    for stable_id, _old, _new in self.manifest.rederive_paths(
                        src.id, root_id if isinstance(root_id, str) else None
                    ):
                        moved.add(stable_id)
                        renamed.add(stable_id)
                self.manifest.stage_cursor(src.id, scan.new_cursor, self.run_id)
                acc.staged_cursor = scan.new_cursor is not None
                self.manifest.set_page_link(src.id, None)
                if scan.pass_kind is PassKind.FULL:
                    self.manifest.set_enumeration_complete(src.id, scan.enumeration_complete, self.run_id)
                if isinstance(arm, LocalArm):
                    self._note_empty_dirs(
                        src.id,
                        arm.last_stats,
                        src.sentinel,
                        root_missing=arm.root_missing,
                        root_path=arm.root,
                        root_notdir=arm.root_notdir,
                    )
                self.manifest.record_source_pass(
                    self.run_id,
                    src.id,
                    pass_kind=scan.pass_kind,
                    enumeration_complete=scan.enumeration_complete,
                    cursor_reset=scan.cursor_reset,
                    counts={k.value: v for k, v in acc.counts.items()},
                    skipped_reason=LISTING_HELD + "click Allow on the macOS prompt"
                    if scan.listing_held
                    else None,
                )
        if scan.listing_held:
            # Every fetch would lstat and read under the root macOS is holding, and wait as the walk did: no
            # work queue, rewrites or removals this pass (the pending rows stay queued for the next one).
            return
        # ---- work queue: fetch -> H1 -> convert -> H2 -> publish ------------------------------------------
        self.lock.beat(f"work:{src.id}")
        queue = self.manifest.pending_work(src.id)
        forced = self._forced_ids(src)
        if forced is not None:
            for sid in sorted(forced - {r.stable_id for r in queue}):
                self.manifest.set_verdict(src.id, sid, Verdict.MAYBE_CHANGED)
            queue = [r for r in self.manifest.pending_work(src.id) if r.stable_id in forced]
        complete_full = scan.pass_kind is PassKind.FULL and scan.enumeration_complete
        budget = ByteBudget(
            self.budget_bytes if self.budget_bytes is not None else src.max_materialise_bytes, src.max_files
        )
        queued = {r.stable_id for r in queue}
        # A file the walk withheld as still settling (an inbox's quiescence) is not work this pass, though
        # its row may be pending from an earlier one: no stage reads it inside its window, and the pass
        # after it settles lists it again (B13 round 43 C2509, ruling 165).  ``materialise PATH`` names
        # its own files and is left as it was; ``queued`` stays the whole queue's ids.
        held = set(scan.withheld) if forced is None else set()
        # The local, inbox and drive arms have a path scope (include/exclude) and answer for a row they did
        # not list this pass.  Mail and Teams have none: every queued row of theirs is work.
        in_scope: Callable[[str], bool] | None = getattr(arm, "in_scope", None)
        work = [
            r
            for r in queue
            if r.stable_id not in held
            and not (complete_full and r.last_seen_run < self.run_id)
            and (in_scope is None or in_scope(r.rel_path))
        ]
        # (a row absent from a complete listing is a deletion candidate, not work; a row the source's
        # include/exclude no longer covers is never work, and an incomplete pass does not prune it)
        for start in range(0, len(work), _WORK_BATCH):
            self._process_batch(src, arm, work[start : start + _WORK_BATCH], budget, acc)
        self._recording_arms[src.id] = arm  # the recording pass reads what the queue left it with this arm
        if isinstance(arm, LocalArm) and not self.forced_paths:
            # After the source's own work: new and changed files had the cycle's OCR time first.  Never for
            # a Graph source (every read there is a download) and never while ``materialise PATH`` names
            # the files to read.
            # a file the walk withheld as still settling (an inbox's quiescence) is neither replanned nor
            # read again: its row keeps an earlier pass's unchanged verdict, so only the walk's own set says
            # so (B13 round 42 C2293, ruling 155)
            skip = queued | set(scan.withheld)
            try:
                self._replan_recording_stubs(src, arm, acc, skip)  # reads no recording byte (C2039)
                self._reread_zero_byte_stubs(src, arm, acc, skip)  # reads no byte (C2219)
                self._reread_family_stubs(src, arm, acc, skip)  # each family-mismatch stub once (C2925)
                self._reread_source(src, arm, acc, skip)
            except Exception as exc:
                # Reading files again is extra work on a source that has synced: what stops it is reported
                # and never fails the source, whose renames and removals are still to come.  A damaged
                # manifest is no such stop: _run_source's catch re-raises it for the CLI's exit 65.
                if _manifest_unreadable(exc):
                    raise
                log.exception("%s: reading files again stopped", src.id)
                acc.errors.append(f"reading files again stopped: {type(exc).__name__}")
        acc.materialised_bytes = budget.used
        # ---- renames / metadata-only rows that needed no bytes --------------------------------------------
        for stable_id in sorted(moved - queued):
            row = self.manifest.get_item(src.id, stable_id)
            if row is None or row.is_dir or row.state is RowState.TOMBSTONE:
                continue
            if stable_id in renamed and _stubbed_for_path(row):
                # The stub holds no content to move, and its cause was the old path: read the file again.
                self.manifest.set_verdict(src.id, stable_id, Verdict.MAYBE_CHANGED)
                continue
            self._rewrite(src, row, acc)
        # ---- removals -------------------------------------------------------------------------------------
        outside: list[str] = []
        if isinstance(arm, LocalArm) and not complete_full:
            # The walk stopped short, so a file it did not list is unknown, never gone.  A path the config no
            # longer covers is another matter: no walk lists it again, complete or not.  That holds for a
            # path under the root the source has now; a row last listed under an earlier ``path`` is unknown.
            replaced = {old for _new, old in pc.safe_saves}
            since = self._root_since(src)
            outside = sorted(
                sid
                for sid, row in rows.items()
                if sid not in items
                and sid not in replaced
                and not row.is_dir
                and row.state in _PRESENT
                and row.last_seen_run >= since
                and not arm.in_scope(row.rel_path)
            )
        # A complete pass with a scope change pending judges each absent file the same way, and the other
        # way round for the root: a row last listed under an earlier ``path`` left with that root.  What is
        # still in scope is absent for another reason and is never retired on the config's word.
        judged = False
        if isinstance(arm, LocalArm) and complete_full:
            judged = self.manifest.get_meta(_SCOPE_CHANGE_META + src.id) not in (None, "")
        if isinstance(arm, LocalArm) and judged:
            since = self._root_since(src)
            outside = [
                sid
                for sid in pc.deletion_candidates
                if (row := rows.get(sid)) is not None
                and (row.last_seen_run < since or not arm.in_scope(row.rel_path))
            ]
        self._removals(
            src, pc, rows_before, acc, items, complete_full=complete_full, out_of_scope=outside, judged=judged
        )
        if complete_full:
            self._sweep_kept(src)

    def _sweep_kept(self, src: SourceConfig) -> None:
        """A complete pass of a source a new start kept pages for (:data:`_NEW_START_KEPT_META`): each such
        page no row owns now, whose file this pass did not list either (gone, or converted to another
        page), is removed and counted as a deletion, so no kept page stays unowned for ever. A page whose file
        the pass listed but did not convert yet (a deferred online-only file, a spent byte budget, a recording
        left waiting) stays listed for the next one (B13 round 27 P117)."""
        key = _NEW_START_KEPT_META + src.id
        raw = self.manifest.get_meta(key)
        if not raw:
            return
        try:
            kept = [str(rel) for rel in json.loads(raw)]
        except (ValueError, TypeError):
            kept = []
        outputs = list(self.manifest.iter_outputs(source_id=src.id))
        owned = {o.output_path for o in outputs}
        converted = {o.stable_id for o in outputs}
        listed = [
            row
            for row in self.manifest.iter_items(src.id, states=_PRESENT)
            if row.last_seen_run == self.run_id and not row.is_dir and row.stable_id not in converted
        ]
        ids = {row.stable_id for row in listed} | {
            self.manifest.durable_id(src.id, r.stable_id) for r in listed
        }
        paths = {row.rel_path for row in listed} | {redacted_path(row.rel_path) for row in listed}
        waiting: list[str] = []
        for rel in kept:
            page = self.repo / rel
            if rel in owned or page.is_symlink() or not page.is_file():
                continue
            try:
                front, _body = parse_frontmatter(page.read_text(encoding="utf-8"))
            except (OSError, FrontmatterError, UnicodeDecodeError):
                front = {}
            if front.get("stable_id") in ids or front.get("source_path") in paths:
                waiting.append(rel)  # its file is there, not converted yet: kept for the next pass
                continue
            log.warning(
                "repair: removed orphan mirror page %s (kept at the new start; no file holds it now)", rel
            )
            page.unlink()
            sidecars = page.with_suffix(".files")
            if sidecars.is_dir() and not sidecars.is_symlink():
                shutil.rmtree(sidecars)
            self._swept.add(rel)
            self.changes.append(MirrorChange(ChangeOp.DELETED, rel, src.id, ""))
        self.manifest.set_meta(key, json.dumps(waiting) if waiting else "")

    def _note_roots(self, fp_changed: set[str]) -> None:
        """Record the first run of each local or inbox source under the ``path`` it has now
        (``_SCOPE_ROOT_META``).  A row keeps the ``rel_path`` of the root it was last listed under, so a row
        last seen before that run cannot be tested against the source's globs.

        A source seen here for the first time gets 0: its rows are under this root, unless sources.toml
        changed in this very run and may have moved it."""
        for src in self.config.sources:
            if src.kind not in (SourceKind.LOCAL, SourceKind.INBOX):
                continue
            key, root = _SCOPE_ROOT_META + src.id, str(src.path)
            stored = self.manifest.get_meta(key)
            if stored is not None and stored.partition(":")[2] == root:
                continue
            first = self.run_id if stored is not None or src.id in fp_changed else 0
            self.manifest.set_meta(key, f"{first}:{root}")

    def _root_since(self, src: SourceConfig) -> int:
        """The run ``_note_roots`` recorded for ``src`` (this run when there is no readable record)."""
        since = (self.manifest.get_meta(_SCOPE_ROOT_META + src.id) or "").partition(":")[0]
        return int(since) if since.isascii() and since.isdigit() else self.run_id

    def _process_batch(
        self, src: SourceConfig, arm: SourceArm, rows: Sequence[ItemRow], budget: ByteBudget, acc: _SourceAcc
    ) -> None:
        """Process up to ``_WORK_BATCH`` rows with their manifest writes in ONE transaction.

        Every row used to commit (and fsync, ``synchronous=FULL``) each of its five-odd writes on its own; a
        batch commits once.  Durability is unchanged in kind: the rows finished before an exception are
        committed before it propagates (as they were one statement at a time), and a process death loses at
        most one batch of manifest writes, whose pages ``recover`` verifies against the manifest next cycle
        (the rows are still pending work there, so they are processed again).
        """
        if not rows:
            return
        self.lock.beat(f"work:{src.id}")
        failure: BaseException | None = None
        with self.manifest.transaction():
            for row in rows:
                try:
                    self._process(src, arm, row, budget, acc)
                except BaseException as exc:  # commit what finished, then re-raise outside the transaction
                    failure = exc
                    break
            self._flush_changes()  # the batch's changes are durable with its outputs rows
        if failure is not None:
            raise failure

    # ---- files converted before a capability existed: read again once ------------------------------------
    def _capabilities(self) -> str:
        """Digest of what a re-read looks for: this build (``_build_digest``), the suffixes that have a
        converter, the OCR engine's identity, what each converter's ``outdated`` goes by besides (its
        ``outdated_key``: an emitter and its floor) and the converter libraries' versions
        (``_CONVERTER_DISTS``, ``unknown`` for one not installed).  ``_REREAD_META`` stores it per source.
        The build and the libraries are in it so that an upgrade of either starts over: a file given up
        under one is tried by the next."""
        if self._capability is None:
            keys = {
                (c.converter_id, str(getattr(getattr(c, "inner", c), "outdated_key", "")))
                for c in self.registry.converters()
            }
            doc = {
                "agentsync": _build_digest(_BUILD_ROOT),
                "deps": sorted([dist, convert_common._dist_version(dist)] for dist in _CONVERTER_DISTS),
                "extensions": list(self.registry.extensions()),
                "ocr": self.ocr.identity if self.ocr is not None else "",
                "rules": sorted(list(k) for k in keys if k[1]),
            }
            if self._drift_since():  # a [convert] edit looks again (B13 round 41 C2021)
                doc["convert"] = _convert_fingerprint(self.config)
            self._capability = hashlib.sha256(json.dumps(doc, sort_keys=True).encode("utf-8")).hexdigest()
        return self._capability

    def _lacks(self, name: str, result: ConversionResult) -> bool:
        """True when ``result`` is one this cycle's registry would read ``name`` again for: the file was
        converted without something its converter has (past the OCR time, or after the engine failed), or by
        a converter the one claiming ``name`` now replaces.  For a file only the engine reads, that result is
        the ``no converter`` refusal.  A ``no converter`` refusal the claiming converter gave itself (a binary
        .msg under a label rule, B13 round 4 Q78) is settled, not lacking."""
        conv = self.registry.for_name(name)
        if conv is None:
            return False
        if result.status is ConversionStatus.REFUSED:
            stub = (result.reason or "").startswith(NO_CONVERTER_PREFIX)
            return stub and result.converter_id != conv.converter_id
        if result.status is ConversionStatus.FAILED and result.converter_version == _UNAVAILABLE:
            # its converter could not start, so it read nothing; once it starts it reads the file (U3)
            return conv.converter_id == result.converter_id and self._runs(conv)
        if result.status not in (ConversionStatus.OK, ConversionStatus.UNREADABLE):
            return False
        if result.converter_id in _replaced(conv):
            return True
        if conv.converter_id != result.converter_id:
            return False
        rule = _outdated_rule(conv)
        reason = result.reason if result.status is ConversionStatus.UNREADABLE else None
        return rule is not None and rule(result.converter_version, reason)

    def _reread_targets(
        self, source_id: str, *, recordings: bool = False
    ) -> list[tuple[str, str, str | None, str]]:
        """What to look for among ``source_id``'s files (``Manifest.reread_candidates``): each (converter
        id, version, stub reason or None, suffix) a converter of this cycle's registry calls outdated or
        replaces (for that converter's suffixes only), and each ``no converter`` refusal of a suffix that has
        a converter now, other than the converter that gave it (B13 round 4 Q78: ``msg-mime`` refuses a
        binary .msg so, and reading it again would only fail again).

        The suffixes of the recording converter are left to the recording pass (spec S0 rule 4), which asks
        for them alone with ``recordings``."""
        targets: set[tuple[str, str, str | None, str]] = set()
        converters, extensions = self.registry.converters(), self.registry.extensions()
        produced = self.manifest.produced_by(source_id)
        for converter_id, version, reason in produced:
            if reason is not None and reason.startswith(NO_CONVERTER_PREFIX):
                suffix = reason[len(NO_CONVERTER_PREFIX) :]
                targets.update(
                    (converter_id, version, reason, ext)
                    for ext in extensions
                    if (ext.endswith(suffix) or suffix.endswith(ext)) and self._claims(ext) != converter_id
                )
                continue
            for conv in converters:
                rule = _outdated_rule(conv)
                outdated = conv.converter_id == converter_id and rule is not None and rule(version, reason)
                # a stub made while the converter could not start, once it starts (B13 round 17 U3); until
                # then the source's record is not done, so the first cycle it starts in looks again
                if not outdated and conv.converter_id == converter_id and version == _UNAVAILABLE:
                    outdated = self._runs(conv)
                    if not outdated:
                        self._reread_waits.add(source_id)
                        self._reread_wait_targets.setdefault(source_id, set()).update(
                            (converter_id, version, reason, ext) for ext in conv.extensions
                        )
                if outdated or converter_id in _replaced(conv):
                    targets.update((converter_id, version, reason, ext) for ext in conv.extensions)
        if not recordings:
            live, down = self._drift_targets({cid for cid, _version, _reason in produced})
            targets.update(live)
            # A converter that cannot start keeps its drift targets waiting, as its own stubs wait (V57): the
            # source's record stays open and they are counted in reread_waiting, never "sync again", so the
            # first cycle it starts in reads them; only while some file of the source is one, so a missing
            # pandoc holds no source whose pages it did not make open for good (B13 round 42 C2292)
            waiting = sorted(t for t in down if t[3] not in self._recording_suffixes())
            if waiting and self.manifest.reread_count(
                source_id, waiting, skip=self._reread_load(source_id).tried()
            ):
                self._reread_waits.add(source_id)
                self._reread_wait_targets.setdefault(source_id, set()).update(waiting)
        mine = [t for t in targets if (t[3] in self._recording_suffixes()) == recordings]
        return sorted(mine, key=lambda t: (t[0], t[1], t[2] or "", t[3]))

    def _drift_hashes(self) -> dict[tuple[str, str], frozenset[str]]:
        """Each (converter id, suffix) of this cycle's registry with the options hashes a page that converter
        made of a file with that suffix may carry now (``convert.effective_options_hash``): the full
        registry's (``self.registry``, never the ``without_ocr`` fallback), and, where there is one, its
        converter's without the OCR engine, so a page built past the OCR time is no target for that alone (the
        version rule reads it again for OCR).  Empty, so no options-drift target, while the OCR helper fails
        (a registry without the engine would call every page OCR made drifted), under a dry run and for the
        recording converter, whose pages the recording pass alone reads (B13 round 41 C2021)."""
        if self._drift is None:
            found: dict[tuple[str, str], set[str]] = {}
            if not self.dry and not self.publisher.ocr_down:
                plain = self.registry.without_ocr
                for reg in (self.registry, plain) if plain is not None else (self.registry,):
                    for conv in reg.converters():
                        if conv.converter_id == RecordingConverter.converter_id:
                            continue
                        try:  # a converter whose options cannot be read now gets no drift target
                            hashed = {e: effective_options_hash(conv, f"file{e}") for e in conv.extensions}
                        except Exception:
                            log.debug("%s: options not read; no options-drift target", conv.converter_id)
                            continue
                        for ext, opts in hashed.items():
                            found.setdefault((conv.converter_id, ext), set()).add(opts)
            self._drift = {key: frozenset(h) for key, h in found.items()}
        return self._drift

    def _drift_targets(
        self, made: Collection[str]
    ) -> tuple[set[tuple[str, str, str | None, str]], set[tuple[str, str, str | None, str]]]:
        """The options-drift targets (``manifest.OPTIONS_DRIFT_VERSION``) of a source whose pages the
        converters ``made`` made: for each of them in this cycle's registry and each suffix it reads, the live
        OK pages it made, at any version, converted before the run ``[convert]`` last changed in
        (``_drift_since``; the cache row's ``created_run``, so a rename or a repair from cache, which restamp
        ``built_run``, exempts no page, B13 round 42 C2243), whose options hash is none of
        :meth:`_drift_hashes`' and none that converter gave in the edit's own run (:meth:`_drift_edit_hashes`,
        so a later BANNER_VERSION or SIDECAR_DIGEST_VERSION bump re-reads nothing, C2270). Returned as (the
        targets of converters that start this cycle, those of converters that cannot), the second kept
        waiting by the caller (C2292); a converter is asked whether it starts only when the source has pages
        it made, so a [convert] edit prints no "cannot run" line for a converter the source never used
        (C2246). An edit of ``[convert] max_page_bytes`` (any option a converter hashes) so reads again the
        local and inbox pages converted under the old options, under the re-read's budget and attempts,
        nothing downloaded; a page that comes out the same moves its action key and nothing is committed (B13
        round 41 C2021, ruling 143). Not covered: an edit made before the first sync that recorded the
        section, and recordings and cloud files (C2297)."""
        since = self._drift_since()
        if not since or not made:
            return set(), set()
        hashes = {key: found for key, found in self._drift_hashes().items() if key[0] in made}
        edited = self._drift_edit_hashes(since)
        down = {
            cid
            for cid in {key[0] for key in hashes}
            if not all(self._runs(c) for c in self.registry.converters() if c.converter_id == cid)
        }
        live: set[tuple[str, str, str | None, str]] = set()
        waiting: set[tuple[str, str, str | None, str]] = set()
        for (cid, ext), found in hashes.items():
            allowed = found | edited.get((cid, ext), frozenset())
            target = (cid, OPTIONS_DRIFT_VERSION, f"{since}:," + ",".join(sorted(allowed)) + ",", ext)
            (waiting if cid in down else live).add(target)
        return live, waiting

    def _drift_edit_hashes(self, since: int) -> dict[tuple[str, str], frozenset[str]]:
        """The options hashes each (converter id, suffix) gave in run ``since``, the run ``[convert]`` last
        changed in, as :data:`_CONVERT_EDIT_HASHES_META` stored them then; empty when that record is of
        another run, missing (an edit an older build saw) or does not parse (B13 round 42 C2270)."""
        try:
            stored = json.loads(self.manifest.get_meta(_CONVERT_EDIT_HASHES_META) or "{}")
            if not isinstance(stored, dict) or stored.get("run") != since:
                return {}
            out: dict[tuple[str, str], frozenset[str]] = {}
            for key, found in dict(stored.get("hashes") or {}).items():
                cid, _, ext = str(key).partition("\t")
                out[(cid, ext)] = frozenset(str(h) for h in found)
            return out
        except (ValueError, TypeError, AttributeError):
            return {}

    def _drift_since(self) -> int:
        """The run in which ``[convert]`` last changed (manifest meta :data:`_CONVERT_OPTIONS_META`, ``"<its
        fingerprint> <run id>"``), 0 for none seen: only a page built before it is an options-drift target.
        Options also move without an edit (the label rule's fingerprint after a ``[policy]`` edit, which the
        re-screen covers; pandoc's binary while it cannot start; the OCR engine), and a page is never read
        again for those.  The first cycle of a manifest with no record stores the fingerprint and opens
        nothing; a dry run writes nothing (B13 round 41 C2021)."""
        if self._drift_run is None:
            mine = _convert_fingerprint(self.config)
            # read as the cycle writes it, by the one parser the report reads too: any other value (a third
            # field, a fingerprint that is not hex, a run id that is not 1 to 18 ASCII digits) is unrecorded
            # and written again, never a ValueError in the sync (B13 round 43 C2504 with C2522, ruling 169;
            # B13 round 44 C2714)
            stored = parse_convert_options(self.manifest.get_meta(_CONVERT_OPTIONS_META))
            if stored is not None and stored[0] == mine:
                self._drift_run = stored[1]
                # the edit's own hashes, refilled by a later cycle with the same fingerprint when the edit's
                # run could not take them (the OCR helper failing then) or the record is another run's: they
                # equal what the edit's run would have stored (B13 round 43 C2447, ruling 169)
                if self._drift_run and not self.dry and not self.publisher.ocr_down:
                    have = self._drift_edit_hashes(self._drift_run)
                    if not any(have.values()) and any(self._drift_hashes().values()):
                        self._store_edit_hashes(self._drift_run)
            else:
                self._drift_run = self.run_id if stored is not None else 0
                if not self.dry:
                    self.manifest.set_meta(_CONVERT_OPTIONS_META, f"{mine} {self._drift_run}")
                    if self._drift_run:  # the edit's own hashes, stored with it (C2270)
                        self._store_edit_hashes(self._drift_run)
        return self._drift_run

    def _store_edit_hashes(self, run: int) -> None:
        """Store :meth:`_drift_hashes` as the :data:`_CONVERT_EDIT_HASHES_META` record of ``run``."""
        edit = {f"{cid}\t{ext}": sorted(h) for (cid, ext), h in self._drift_hashes().items()}
        record = {"run": run, "hashes": edit}
        self.manifest.set_meta(_CONVERT_EDIT_HASHES_META, json.dumps(record, sort_keys=True))

    def _claims(self, suffix: str) -> str:
        """The id of the converter this cycle's registry gives a file ending in ``suffix``, "" for none."""
        conv = self.registry.for_name(f"file{suffix}")
        return conv.converter_id if conv is not None else ""

    def _reread_over(self) -> bool:
        """True once this cycle starts no more re-reads: their time is used up, the cycle's OCR time is,
        the helper stopped working, or ``_REREAD_STREAK`` of them failed in a row."""
        return self._reread_s >= _REREAD_BUDGET_S or self._reread_streak >= _REREAD_STREAK or self._ocr_over()

    def _ocr_over(self) -> bool:
        """True once this cycle reads nothing more with its engine: its OCR time (``_OCR_BUDGET_S``) is
        used up, or the helper stopped working (``_CycleOcr.down``)."""
        return self.ocr is not None and (self.ocr.spent_s >= _OCR_BUDGET_S or self.ocr.down)

    def _reread_load(self, source_id: str) -> _Rereads:
        """The source's record for this cycle's capabilities, read once a cycle and kept current here.

        A record that says a file was being read was left by a cycle that died in that read (a hang the
        launcher's watchdog ended, a crash in a native library, a kill that had nothing to do with it).
        That counts as one failed read of the file: without it the next cycle would start with the same
        file, and one that kills the process would stop every sync at that source.

        An id whose file is gone (its row deleted by a purge or a rekey, or a tombstone: a file deleted
        upstream keeps its row) leaves both records, which are stored again when one did; else a deleted
        file's failed count stayed until a second change of capabilities (B13 round 19 W75). A restored file
        keeps its id and so is read again, up to ``_REREAD_ATTEMPTS`` more times."""
        state = self._rereads.get(source_id)
        if state is None:
            mine = self._capabilities()
            state, others = _Rereads(), set[str]()
            for n, (wanted, done, failed, reading) in enumerate(
                _reread_records(self.manifest.get_meta(_REREAD_META + source_id))
            ):
                if wanted != mine:
                    others.update(failed)
                    continue
                state = _Rereads(done and n == 0, dict(failed))
                if reading is not None:
                    state.done = False
                    state.failed[reading] = state.failed.get(reading, 0) + 1
            ids = set(state.failed) | others
            rows = self.manifest.get_items(source_id, ids) if ids else {}
            gone = {s for s in ids if s not in rows or rows[s].state is RowState.TOMBSTONE}
            for stable in gone:
                state.failed.pop(stable, None)
            self._rereads[source_id], self._reread_others[source_id] = state, others - gone
            if gone:
                self._save_reread(source_id, forget=gone)
        return state

    def _save_reread(self, source_id: str, *, reading: str | None = None, forget: Iterable[str] = ()) -> None:
        """Store the source's ``_REREAD_META`` value, when it is not the one stored: this cycle's record,
        then the newest one written for other capabilities.  ``reading``: the file about to be read.
        ``forget``: the ids to take out of the other record as well."""
        key, mine, state = _REREAD_META + source_id, self._capabilities(), self._reread_load(source_id)
        stored = self.manifest.get_meta(key)
        records: list[_RereadRecord] = [(mine, state.done and reading is None, state.failed, reading)]
        for wanted, done, failed, _reading in _reread_records(stored):
            if wanted != mine:
                for stable in forget:
                    failed.pop(stable, None)
                records.append((wanted, done, failed, None))
                break
        value = _reread_value(records)
        if stored != value:
            self.manifest.set_meta(key, value)

    def _reread_reopen(self, src: SourceConfig) -> None:
        """``src`` has a file to read again that it did not have when its record said ``done``: a file
        converted just now without something its converter has, or one that is on this Mac again.  The
        record says so at once, so the look happens even when this cycle does not get to it (a
        ``materialise PATH`` run, a source that fails further on)."""
        if src.kind.is_graph:
            return
        state = self._reread_load(src.id)
        if state.done:
            state.done = False
            self._save_reread(src.id)

    def _reread_forget(self, src: SourceConfig, stable: str) -> None:
        """The work queue converted ``stable`` anew, so what its re-reads did says nothing about the file
        any more: its bytes are others.  Without this a file given up once stayed given up through every
        later change, and one converted without OCR after such a change was never read again."""
        if src.kind.is_graph:
            return
        state = self._reread_load(src.id)
        if stable in state.failed or stable in self._reread_others[src.id]:
            state.failed.pop(stable, None)
            self._reread_others[src.id].discard(stable)
            self._save_reread(src.id, forget=(stable,))

    def _reread_note(self, source_id: str, stable: str, outcome: bool | None) -> None:
        """Count what one re-read of ``stable`` came to (``_reread``): True clears what it failed before,
        False is one more failed cycle, None (not now) is neither.  A read the helper stopped working in
        was not the file's to lose, and is not counted."""
        state = self._reread_load(source_id)
        if outcome is True:
            state.failed.pop(stable, None)
            self._reread_streak = 0
        elif outcome is False and not (self.ocr is not None and self.ocr.down):
            state.failed[stable] = state.failed.get(stable, 0) + 1
            self._reread_streak += 1

    def _reread_source(self, src: SourceConfig, arm: LocalArm, acc: _SourceAcc, queued: set[str]) -> None:
        """Read again the files of ``src`` whose pages were made before something this cycle's registry has
        (CONTRACTS.md 16.27): a ``no converter`` stub of a type that has a converter now, a page or a ``no
        text layer`` stub written without OCR when there is an engine, a PDF page from before comments were
        kept, a page of the field build of OCR.

        Only a file this pass listed and left unchanged, in scope and on this Mac, is read, and ``queued``
        (the rows the pass's own work held) wait for the next pass.  No row is marked and nothing is
        downloaded: a file is read with its hashes in place, so whatever stops the cycle leaves it as it
        was.  A read either gives the file's pages a version that lacks nothing or is counted against the
        file; after ``_REREAD_ATTEMPTS`` cycles in which it failed, the file is among the source's
        ``tried`` and is not read again for what the registry has."""
        state = self._reread_load(src.id)
        self._reread_looked = True  # from here the source's record is one for this cycle's capabilities
        if state.done:
            return  # nothing was left to read again, and this cycle found nothing either (_reread_reopen)
        targets = self._reread_targets(src.id)
        kept, read, after, more = self._reread_kept, self._reread_n, "", bool(targets)
        while more and not self._reread_over():
            rows = self.manifest.reread_candidates(
                src.id, targets, seen_run=self.run_id, skip=state.tried(), after=after, limit=_REREAD_BATCH
            )
            if not rows:
                break
            after = rows[-1].stable_id
            batch = [r for r in rows if r.stable_id not in queued and arm.in_scope(r.rel_path)]
            more = self._reread_batch(src, arm, batch, acc)
        if self._reread_kept > kept:
            acc.alarms.append(
                f"{plural(self._reread_kept - kept, 'file')} read again for what "
                + (
                    "its converter has gained could not be converted; its page(s) are"
                    if self._reread_kept - kept == 1
                    else "their converter has gained could not be converted; their page(s) are"
                )
                + " kept as they were"
            )
        # Done when no file on this Mac is left to read again: none the cycle's time ran out before, none
        # that is pending, none this pass did not list and none whose read failed fewer times than it may.
        # A read can leave a file under a version the targets taken before it did not name (an older
        # emitter's page that the engine failed on is now this emitter's page without OCR, a field-build
        # image's the ``no converter`` stub): after a read the targets are asked for again (16.39 N3).
        if self._reread_n > read:
            targets = self._reread_targets(src.id)
        left = self.manifest.reread_count(src.id, targets, skip=state.tried()) if targets else 0
        self._reread_left += left
        drift = [t for t in targets if t[1] == OPTIONS_DRIFT_VERSION]
        if left and drift:  # status counts pages built under other options apart (C2021)
            self._reread_options += self.manifest.reread_count(src.id, drift, skip=state.tried())
        # The stubs whose converter cannot start are no targets yet, and no sync clears them while it cannot:
        # counted apart, so loop.next_step does not say "sync again" for them (B13 round 18 V57)
        waits = sorted(
            t for t in self._reread_wait_targets.get(src.id, ()) if t[3] not in self._recording_suffixes()
        )
        if src.id in self._reread_waits and waits:
            self._reread_waiting += self.manifest.reread_count(src.id, waits, skip=state.tried())
        state.done = not left and src.id not in self._reread_waits
        self._save_reread(src.id)

    def _reread_batch(
        self, src: SourceConfig, arm: LocalArm, rows: Sequence[ItemRow], acc: _SourceAcc
    ) -> bool:
        """Read ``rows`` again, each in a manifest transaction of its own.  False when the cycle stopped
        starting re-reads before the last of them.

        Before a row is read the record says so in a write of its own, which is committed on its own
        (``reading``); the row's transaction clears it and stores what the read came to.  So a read that
        raises is counted, and so is one the process died in (``_reread_load``)."""
        self.lock.beat(f"work:{src.id}")
        for row in rows:
            if self._reread_over():
                return False
            self._save_reread(src.id, reading=row.stable_id)
            failure: BaseException | None = None
            outcome: bool | None = False
            started = _reread_clock()
            with self.manifest.transaction():
                try:
                    outcome = self._reread(src, arm, row, acc)
                except BaseException as exc:  # commit what finished, then re-raise outside the transaction
                    failure = exc
                    # Its pages may be half written: as pending work the next pass reads it, checks them
                    # against the manifest and publishes them again when they do not match.
                    with contextlib.suppress(Exception):
                        self.manifest.set_verdict(row.source_id, row.stable_id, Verdict.MAYBE_CHANGED)
                finally:
                    self._reread_s += _reread_clock() - started
                self._reread_note(src.id, row.stable_id, outcome)
                self._flush_changes()
                self._save_reread(src.id)
            if failure is not None:
                raise failure
        return True

    def _runs(self, conv: Converter) -> bool:
        """False when ``conv`` cannot run at all in this cycle (its ``version()`` raises: pandoc is
        missing).  Asked once a cycle per converter; one WARNING names it."""
        if id(conv) not in self._cannot_run:
            try:
                conv.version()
            except Exception as exc:
                self._cannot_run[id(conv)] = True
                self._cannot_run_why[id(conv)] = exc
                log.warning(
                    "%s cannot run (%s): no file is read again for it in this cycle",
                    conv.converter_id,
                    type(exc).__name__,
                    extra={ECHOED_WHEN: "error"},  # the run's error lines say it (B13 round 17 U3)
                )
            else:
                self._cannot_run[id(conv)] = False
        return not self._cannot_run[id(conv)]

    def _reread(self, src: SourceConfig, arm: LocalArm, row: ItemRow, acc: _SourceAcc) -> bool | None:
        """Read ``row`` again and convert it with this cycle's registry.

        True: done with, its pages come from a version that lacks nothing.  False: it still lacks what it
        was read for (its conversion failed and the page was kept, the engine failed on it again), which
        counts against the file.  None: not now, for a reason that is no failure of this file, so a later
        cycle asks again: its converter cannot run at all (pandoc is missing), the file has gone or been
        evicted since the walk listed it, or it could not be read (it never reached a converter).

        Nothing is downloaded: the fetch has a budget of no bytes, so a file evicted since the walk is left
        alone.  A file the work queue refuses unread (an excluded label, an inbox copy of a Graph file) is
        not read here either."""
        conv = self.registry.for_name(row.name)
        if (
            conv is None
            or self.publisher.policy_refusal(row) is not None
            or self._inbox_name_size_duplicate(src, row) is not None
        ):
            return False
        if not self._runs(conv):
            return None
        try:
            fetched = arm.fetch(_item_from_row(row), self.staging, ByteBudget(0, 1))
        except (BudgetExhaustedError, DatalessRefusedError, FileNotFoundError):
            return None  # evicted or gone since the walk: the next pass says what the file is now
        except Exception as exc:  # unreadable for now: the row and its page are as they were
            log.debug("a file could not be read again (%s); its page is as it was", type(exc).__name__)
            return None
        self._reread_n += 1
        try:
            result = self._after_fetch(src, row, fetched, acc, reread=True)
        finally:
            _discard_staged(fetched, self.staging)
        return result is not None and not self._lacks(row.name, result)

    def _outdated_in_queue(self, src: SourceConfig, row: ItemRow) -> bool:
        """True when the work queue holds ``row`` with the bytes its pages were made from and those pages
        are ones to read the file again for (``_reread_targets``).

        ``_reread_source`` reads only a file the pass listed unchanged.  A file the pass calls maybe-changed
        every time (a volume that reports no generation count) is in the work queue every cycle and never
        is one, so it would never gain what its converter has.  The queue has the file in hand: it is
        converted there.  Under the same limits: never for a Graph source or a ``materialise PATH`` run,
        not once the cycle starts no more re-reads, and not a file that was given up."""
        if src.kind.is_graph or self.forced_paths or self._reread_over():
            return False
        state = self._reread_load(src.id)
        if state.done or state.failed.get(row.stable_id, 0) >= _REREAD_ATTEMPTS:
            return False
        if src.id not in self._queue_targets:
            self._queue_targets[src.id] = self._reread_targets(src.id)
        targets = self._queue_targets[src.id]
        if not targets or not self.manifest.reread_left(src.id, targets, only=row.stable_id):
            return False
        conv = self.registry.for_name(row.name)  # asked last: whether it runs can start a process
        return conv is not None and self._runs(conv)

    # ---- recordings: a pass of their own (spec S0 rules 3 to 8, 4.1) -------------------------------------
    def _recording(self, name: str) -> bool:
        """True when this cycle's registry gives ``name`` to the recording converter."""
        conv = self.registry.for_name(name)
        return conv is not None and conv.converter_id == RecordingConverter.converter_id

    def _recording_suffixes(self) -> frozenset[str]:
        """The suffixes this cycle's registry gives the recording converter: none without a media helper."""
        return frozenset(
            ext
            for conv in self.registry.converters()
            if conv.converter_id == RecordingConverter.converter_id
            for ext in conv.extensions
        )

    def _empty_recording(self, src: SourceConfig, arm: SourceArm, row: ItemRow, acc: _SourceAcc) -> bool:
        """True when ``row`` is a recording on this Mac whose copy staged zero bytes, now converted and
        published: the recording converter classes it ``empty`` before any helper runs (B13 round 39 C1647),
        so it never waits for the recording pass or asks for a background sync (B13 round 40 C1820, C1806;
        ruling 141).  Only a row listed at 0 bytes, not dataless and not a Graph item, is probed, through
        ``LocalArm.stage_if_empty`` (an InboxArm's too), which reads no byte of the file: it stages an empty
        file only when the listed inode, opened with no link followed, is a regular file of 0 bytes that is
        not dataless, before and after the empty file is staged (B13 round 41 C2038 with C2086, ruling 144).
        A probe that answers None or raises (the recording grew since the walk, was replaced, went away or
        went online-only) stages nothing and the row waits as before, so no queue reads a recording's bytes
        (spec S0 rules 4 and 5).  The empty copy is converted with the whole registry, never past OCR
        (``_converting``), which has no recording converter and would call it ``no converter``."""
        if row.dataless or row.size != 0 or src.kind.is_graph or not isinstance(arm, LocalArm):
            return False
        try:
            fetched = arm.stage_if_empty(_item_from_row(row), self.staging)
        except Exception as exc:  # it waits, as any recording
            log.info("%s: %s, listed empty, was not staged: %s", row.source_id, row.rel_path, exc)
            return False
        if fetched is None:
            log.info("%s: %s, listed empty, holds bytes now or moved: it waits", row.source_id, row.rel_path)
            return False
        try:
            if fetched.size != 0:  # a backstop: the probe stages only an empty file
                return False
            self._whole_registry = True
            try:
                self._after_fetch(src, row, fetched, acc)
            finally:
                self._whole_registry = False
            return True
        finally:
            _discard_staged(fetched, self.staging)

    def _recording_defer(self, src: SourceConfig, row: ItemRow, acc: _SourceAcc) -> None:
        """Leave a recording of a source's queue to the recording pass, unfetched (spec S0 rule 4).  It
        waits (``RECORDING_WAITS``), or keeps ``HYDRATION_REFUSED`` until its download is tried again.  An
        online-only recording that has the page it was given while it was on this Mac keeps it
        (``_keeps_page``), unless its bytes may be new: a version that waited for the recording pass (its
        reason says so) or one whose verdict says its bytes changed, which waits for the recording download
        (ruling R1).  A ``materialise PATH`` run makes what it names maybe-changed without new bytes."""
        new_bytes = row.state_reason in (RECORDING_WAITS, HYDRATION_REFUSED) or (
            row.last_verdict in _NEW_BYTES and not self.forced_paths
        )
        if row.dataless and not new_bytes and self._keeps_page(row, acc):
            return
        self.manifest.set_verdict(row.source_id, row.stable_id, Verdict.DEFERRED)
        acc.deferred_ids.add(row.stable_id)
        acc.settle(row.stable_id, Verdict.DEFERRED)
        waits = row.state in (RowState.LIVE, RowState.DATALESS) and row.state_reason is None
        if waits:  # never over a quarantine's or a refused download's own reason
            self.manifest.set_state(row.source_id, row.stable_id, row.state, RECORDING_WAITS)
        elif self._recording_stub(row):  # a stub from before the recording converter: readable now (C2039)
            state = RowState.DATALESS if row.dataless else RowState.LIVE
            self.manifest.set_state(row.source_id, row.stable_id, state, RECORDING_WAITS)
            # its page says the wait it is in now, never the OCR-down words or a QUARANTINE.tsv row that is
            # gone with the REFUSED state; no byte read, written only when its reason changes (C2245)
            self.changes += self.publisher.replan_waiting_recording(src, row, self.run_id)
        self._recording_queue.setdefault(src.id, []).append(row.stable_id)

    def _recording_stub(self, row: ItemRow) -> bool:
        """True when ``row`` is a REFUSED recording whose reason is ``no converter for <its suffix>``, and
        this cycle's registry gives it to the recording converter: the stub of a cycle that had none (the OCR
        helper failing, no media helper yet, ``[convert] recordings`` off), readable now (B13 round 41 C2039
        with C2007, ruling 144)."""
        suffix = Path(row.name).suffix.lower()
        return (
            row.state is RowState.REFUSED
            and row.state_reason == NO_CONVERTER_PREFIX + suffix
            and self._recording(row.name)
        )

    def _replan_recording_stubs(
        self, src: SourceConfig, arm: LocalArm, acc: _SourceAcc, queued: set[str]
    ) -> None:
        """Plan again each recording of ``src`` whose row is a ``no converter`` stub (``_recording_stub``)
        once this cycle's registry has the recording converter, in a cycle that runs no recording pass (an
        interactive sync; a background one's pass reads such a stub through its stub path, ``reread``'s
        targets): a file on this Mac, not dataless, that the pass listed unchanged and in scope (one in
        ``queued`` is the queue's own work, which defers it).  A
        file of 0 bytes is probed and classed ``empty`` (``_empty_recording``); any other waits for the
        recording pass (``_recording_defer``, now ``RECORDING_WAITS``), so status counts it and the pass reads
        it.  Without this, a recording first seen while the OCR helper failed kept the OCR-down page and
        dropped out of status after the helper worked, in every interactive sync, since a row listed
        unchanged is in no queue and ``_reread_targets`` leaves recordings to the recording pass, which an
        interactive sync never runs (B13 round 41 C2039 with C2007, ruling 144).  Nothing is read: no byte of
        a recording with bytes, and none of an empty one (``LocalArm.stage_if_empty``).

        ``queued`` also holds the files the walk withheld as still settling, which wait for their window
        (C2293). Each row is planned under a savepoint of its batch's transaction, so a row that raises rolls
        back its own writes alone and the rows before it commit (C2249). In a non-dry cycle whose registry has
        no recording converter, the OCR-down mark of each refused recording is judged again instead
        (``_rejudge_ocr_down``, C2244)."""
        suffixes = self._recording_suffixes()
        if not suffixes and not self.dry:
            self._rejudge_ocr_down(src)
        if not suffixes or self.dry or self.recordings != "none":
            return
        rows = [
            row
            for row in self.manifest.iter_items(src.id, states=(RowState.REFUSED,))
            if not row.is_dir
            and not row.dataless
            and row.last_seen_run == self.run_id
            and row.stable_id not in queued
            and Path(row.name).suffix.lower() in suffixes
            and self._recording_stub(row)
            and arm.in_scope(row.rel_path)
        ]
        for start in range(0, len(rows), _WORK_BATCH):
            self.lock.beat(f"work:{src.id}")
            failure: BaseException | None = None
            with self.manifest.transaction():
                for row in rows[start : start + _WORK_BATCH]:
                    mark = len(self.changes)
                    # what the savepoint cannot roll back: the row's pages on disk and the cycle's own books
                    # (B13 round 43 C2508 with C2443, ruling 165)
                    files = self._page_files(src.id, row.stable_id)
                    books = (
                        row.stable_id in acc.deferred_ids,
                        acc.counted_as.get(row.stable_id),
                        len(self._recording_queue.get(src.id, [])),
                    )
                    counted = self._row_books(row, acc)  # the zero-byte pass's twin (B13 round 45 ruling 196)
                    try:
                        with self.manifest.savepoint():
                            if not self._empty_recording(src, arm, row, acc):
                                self._recording_defer(src, row, acc)
                    except BaseException as exc:
                        # the rows before it commit; this row's own writes roll back, so no row is left with
                        # its content set and no page (a plain catch committed that half, B13 round 42 C2249),
                        # and its pages and books go back with them, so the row's page_sha256 matches its
                        # file and the commit names no page the row no longer has (C2508 with C2443); so do
                        # the counts its first read moved before its publish raised, as in the zero-byte pass
                        # (B13 round 45 C2923, ruling 196: the twin test measured converted 1 for a row that
                        # rolled back)
                        self._put_back(
                            src, row.stable_id, acc, files=files, books=books, changes=self.changes[mark:]
                        )
                        self._restore_row_books(row, acc, counted)
                        del self.changes[mark:]
                        failure = exc
                        break
                self._flush_changes()
            if failure is not None:
                raise failure

    def _page_files(self, source_id: str, stable_id: str) -> dict[str, bytes | None]:
        """The bytes of each page of an item (None: no file there) and of each file in its pages' ``.files``
        folders, keyed by docs-repo-relative path, for :meth:`_put_back` (B13 round 43 C2443)."""
        saved: dict[str, bytes | None] = {}
        for out in self.manifest.outputs_for(source_id, stable_id):
            for rel in (out.output_path, str(PurePosixPath(out.output_path).with_suffix(".files"))):
                path = self.repo / rel
                try:
                    if path.is_dir() and not path.is_symlink():
                        for f in sorted(path.rglob("*")):
                            if f.is_file() and not f.is_symlink():
                                saved[f.relative_to(self.repo).as_posix()] = f.read_bytes()
                    elif rel == out.output_path:
                        saved[rel] = path.read_bytes() if path.is_file() else None
                except OSError as exc:
                    log.warning("%s: %s could not be read to keep: %s", source_id, rel, exc)
        return saved

    def _put_back(
        self,
        src: SourceConfig,
        stable_id: str,
        acc: _SourceAcc,
        *,
        files: dict[str, bytes | None],
        books: tuple[bool, Verdict | None, int],
        changes: Sequence[MirrorChange],
    ) -> None:
        """Undo, after a replanned row's savepoint rolled back, what the savepoint does not hold: the row's
        page files as :meth:`_page_files` kept them (a page the run added, or moved one to, goes), and its
        ``deferred_ids``, settle and recording-queue entries.  Best effort: a failure here is logged and never
        hides the row's own error (B13 round 43 C2508 with C2443, ruling 165).  A page path write_pages wrote
        before it raised, with no change recorded for it yet, is not known here and stays."""
        was_deferred, counted, queued = books
        if not was_deferred:
            acc.deferred_ids.discard(stable_id)
        now = acc.counted_as.get(stable_id)
        if now is not counted:
            if now is not None:
                acc.counts[now] -= 1
                if acc.counts[now] <= 0:
                    del acc.counts[now]
            if counted is None:
                acc.counted_as.pop(stable_id, None)
            else:
                acc.counts[counted] += 1
                acc.counted_as[stable_id] = counted
        del self._recording_queue.get(src.id, [])[queued:]
        made = {c.path for c in changes if c.op in (ChangeOp.ADDED, ChangeOp.RENAMED)} - set(files)
        for rel, data in [*files.items(), *((rel, None) for rel in sorted(made))]:
            path = self.repo / rel
            try:
                if data is None:
                    if path.is_file() or path.is_symlink():
                        path.unlink()
                elif not path.is_file() or path.read_bytes() != data:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.parent / f".agentsync-{secrets.token_hex(6)}.tmp"  # as the publisher writes
                    try:
                        tmp.write_bytes(data)
                        tmp.replace(path)
                    finally:
                        tmp.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("%s: %s could not be put back: %s", src.id, rel, exc)

    def _rejudge_ocr_down(self, src: SourceConfig) -> None:
        """Judge again the OCR-down mark (:data:`RECORDING_OCR_DOWN_META`) of each refused ``no converter``
        recording of ``src`` that carries it, in a cycle whose registry has no recording converter (the media
        helper gone, ``[convert] recordings`` off): such a row is in no queue and no replan, so the mark set
        during an OCR outage outlived the media helper, and status asked for a read nothing could make. Each
        goes through :meth:`_mark_ocr_down_for` (:meth:`_mark_ocr_down`'s rule) with its own refusal reason
        (B13 round 43 C2449), so the rule has one home: the mark stays
        only while the page's words still say the OCR helper is not working. Only here: while the registry
        has the recording converter, the replan or the recording pass's stub path reads the row, and the mark
        holds until then (B13 round 42 C2244, ruling 155; clearing it whenever recordings did not wait on OCR
        dropped a stub the background pass had not reached from status, makes worse True)."""
        for row in self.manifest.iter_items(src.id, states=(RowState.REFUSED,)):
            suffix = Path(row.name).suffix.lower()
            if row.is_dir or suffix not in RecordingConverter.extensions:
                continue
            key = f"{RECORDING_OCR_DOWN_META}{row.source_id}:{row.stable_id}"
            if row.state_reason == NO_CONVERTER_PREFIX + suffix and self.manifest.get_meta(key) == "1":
                # the mark and the page move together: a mark that clears re-plans the stub with this run's
                # words in the same savepoint, so the page never keeps the OCR-down words the mark no longer
                # backs, and a failed write keeps both (B13 round 43 C2511, ruling 165)
                mark = len(self.changes)
                try:
                    with self.manifest.savepoint():  # its own transaction outside one
                        self._mark_ocr_down_for(src, row, row.state_reason)
                        if not self.manifest.get_meta(key):
                            self.changes += self.publisher.replan_ocr_down_recording(src, row, self.run_id)
                except BaseException:
                    del self.changes[mark:]
                    raise
                self._flush_changes()

    def _reread_zero_byte_stubs(
        self, src: SourceConfig, arm: LocalArm, acc: _SourceAcc, skip: set[str]
    ) -> None:
        """Read once more each row of ``src`` an older build settled at 0 bytes with a converter's own type
        mismatch (:func:`_zero_byte_mismatches`), so it ends ``empty`` as a new zero-byte file does (B13
        round 42 C2219, ruling 155's one amendment of ruling 132 for C930's settled rows).  Only a row listed
        at 0 bytes this pass, not dataless, in scope, not in the queue and not withheld as settling (C2293's
        skip set), is probed, through ``LocalArm.stage_if_empty``, which reads no byte and never hydrates; a
        probe that answers None (the
        file holds bytes now, or moved) stages nothing and leaves the row to the queue.  The empty copy is
        converted as a re-read (a conversion that gives what the row has moves only its key) with the whole
        registry, as ``_empty_recording`` does.  Each row probed gets its own mark, whatever the answer, and
        is never probed again (B13 round 43 C2512, ruling 166).  Once no such row of the source is left
        unmarked, out of scope or not listed this pass included, the source's :data:`_ZERO_BYTES_META` token
        is set, the marks go, and no cycle looks again: a re-read is never unbounded, and a row out of scope
        when its source's other rows were read is read when it comes back (a source-wide token set while it
        was out kept its old stub for good).  Each row is read under a savepoint of its batch's
        transaction, so a row that raises rolls back its own writes and mark alone, the rows before it
        commit, and the error goes on to the caller with the token unset (C2442, C2249's shape).  What the
        savepoint does not hold goes back with the row through :meth:`_put_back`, as in the recording replan:
        its page files, its ``deferred_ids``, settle and recording-queue entries, and ``read again``'s two
        counters, so the commit carries no page its manifest row does not name (B13 round 44 C2703 with
        C2650, ruling 175), and the counts a first read moved before its publish raised (:meth:`_row_books`:
        ``converted``, ``read first`` and the run tally's conversion keys; never an alarm or an OCR tally),
        so a row that was never converted is never counted as one (B13 round 45 C2923, ruling 196).
        ``_put_back``'s one residual stays: a page path ``write_pages`` wrote before it
        raised, with no change recorded for it yet, is not known and stays on disk.  Never in a dry run."""
        key = _ZERO_BYTES_META + src.id
        if self.dry or self.manifest.get_meta(key):
            return
        mismatches = _zero_byte_mismatches()
        named = [
            row
            for row in self.manifest.iter_items(src.id, states=(RowState.QUARANTINED,))
            if not row.is_dir and not row.dataless and row.size == 0 and row.state_reason in mismatches
        ]
        unmarked = [r for r in named if not self.manifest.get_meta(_zero_byte_mark(r))]
        rows = [
            r
            for r in unmarked
            if r.last_seen_run == self.run_id and r.stable_id not in skip and arm.in_scope(r.rel_path)
        ]
        self._read_rows_once(src, acc, rows, lambda row: self._zero_byte_reread(src, arm, row, acc))
        if len(rows) == len(unmarked):  # no row left unmarked: the token holds, and the marks go
            with self.manifest.savepoint():
                self.manifest.set_meta(key, "done")
                self.manifest.delete_meta_prefix(key + ":")

    def _read_rows_once(
        self, src: SourceConfig, acc: _SourceAcc, rows: Sequence[ItemRow], read: Callable[[ItemRow], None]
    ) -> None:
        """Read each of ``rows`` with ``read``, for the one-shot re-reads (:meth:`_reread_zero_byte_stubs`,
        :meth:`_reread_family_stubs`), each row under a savepoint of its batch's transaction: a row that
        raises rolls back its own writes and mark alone, the rows before it commit, and the error goes on to
        the caller, whose token stays unset (B13 round 43 C2442, ruling 166).  What the savepoint cannot roll
        back goes back with the row, as the recording replan keeps it: its pages on disk, the cycle's books
        and the re-read counters (:meth:`_put_back`; B13 round 44 C2703 with C2650, ruling 175), and what its
        first read counted (:meth:`_row_books`; B13 round 45 C2923, ruling 196).  One loop for both passes, so
        a twin cannot keep less than the other (C2925)."""
        for start in range(0, len(rows), _WORK_BATCH):
            self.lock.beat(f"work:{src.id}")
            failure: BaseException | None = None
            with self.manifest.transaction():
                for row in rows[start : start + _WORK_BATCH]:
                    mark = len(self.changes)
                    # what the savepoint cannot roll back, as the recording replan keeps it: the row's pages
                    # on disk, the cycle's books and the re-read counters (B13 round 44 C2703 with C2650,
                    # ruling 175)
                    files = self._page_files(src.id, row.stable_id)
                    books = (
                        row.stable_id in acc.deferred_ids,
                        acc.counted_as.get(row.stable_id),
                        len(self._recording_queue.get(src.id, [])),
                    )
                    reread = (self._reread_n, self._reread_s)
                    counted = self._row_books(row, acc)
                    try:
                        with self.manifest.savepoint():
                            read(row)
                    except BaseException as exc:
                        # the rows before it commit; this row's own writes and mark roll back, its pages,
                        # books and re-read counters go back with them, and the token stays unset, so the
                        # next cycle reads it (B13 round 43 C2442, ruling 166; round 44 C2703, ruling 175);
                        # so do the counts a first read moved before its publish raised: converted, read
                        # first and the run tally's conversion keys, never an alarm or an OCR tally (B13
                        # round 45 C2923, ruling 196)
                        self._put_back(
                            src, row.stable_id, acc, files=files, books=books, changes=self.changes[mark:]
                        )
                        self._reread_n, self._reread_s = reread
                        self._restore_row_books(row, acc, counted)
                        del self.changes[mark:]
                        failure = exc
                        break
                self._flush_changes()
            if failure is not None:
                raise failure

    def _reread_family_stubs(self, src: SourceConfig, arm: LocalArm, acc: _SourceAcc, skip: set[str]) -> None:
        """Read once more each Office row of ``src`` settled with a family mismatch, ``not-ooxml: <noun>,
        not <noun> (not the type its name says)`` (``convert._common.FAMILY_MISMATCH_RE``), never the
        not-a-ZIP ``NOT_OOXML_REASON``, which the family rule does not decide (B13 round 45 C2925, ruling
        196).  Round 44's C2708 made the family check parse ``[Content_Types].xml`` first, which tells some
        packages an older build called another family, and moved no version, so such a stub was never read
        again: the Office converters' ``outdated`` rules read no stub by its reason.  The read goes through
        the new key (``convert.effective_options_hash``'s ``family_parse``), so the older answer is not
        served from the cache and a new page is stored.  Modeled on :meth:`_reread_zero_byte_stubs`: only a
        row listed this pass, not dataless, in scope, not in the queue (a row the walk queued this pass,
        such as a file touched or readable again, waits for the first cycle whose walk does not queue it,
        and the token stays unset until it is read: never lost, B13 round 47 C3231) and not withheld as
        settling is read,
        from this Mac and never downloaded (a fetch with a budget of no bytes; a dataless row holds the
        token unset until it is read), as a re-read (a conversion that gives the stub it has moves
        only its key), with each row read marked whatever the answer; a row whose converter cannot run, or
        whose fetch fails, is left unmarked for a cycle that reads it (B13 round 46 C3107 with C3097, ruling
        202).  Once no such row of the source is left unmarked, the source's
        :data:`_FAMILY_PARSE_META` token is set and the marks go, so the read is never repeated. Each row
        is read through :meth:`_read_rows_once`, the zero-byte pass's loop.  Never in a dry run."""
        key = _FAMILY_PARSE_META + src.id
        if self.dry or self.manifest.get_meta(key):
            return
        # a dataless row stays among them, unmarked, so the token waits for it: a token set while it was
        # online-only kept its stub for good, since its H1 is unchanged once it is back (the zero-byte pass's
        # out-of-scope rule, C2512)
        named = [
            row
            for row in self.manifest.iter_items(src.id, states=(RowState.QUARANTINED,))
            if not row.is_dir
            and row.name.lower().endswith(content_policy.OOXML_SUFFIXES)
            and convert_common.FAMILY_MISMATCH_RE.fullmatch(row.state_reason or "") is not None
            and not self._under_family_key(row)
        ]
        rows = [
            r
            for r in named
            if not self.manifest.get_meta(f"{key}:{r.stable_id}")
            and not r.dataless
            and r.last_seen_run == self.run_id
            and r.stable_id not in skip
            and arm.in_scope(r.rel_path)
        ]
        self._read_rows_once(src, acc, rows, lambda row: self._family_reread(src, arm, row, acc))
        if all(self.manifest.get_meta(f"{key}:{r.stable_id}") for r in named):  # none left unmarked
            with self.manifest.savepoint():
                self.manifest.set_meta(key, "done")
                self.manifest.delete_meta_prefix(key + ":")

    def _under_family_key(self, row: ItemRow) -> bool:
        """True when ``row``'s stub was made under this build's options for its name, ``family_parse``
        included (``convert.effective_options_hash``): the family rule that made it is today's, so
        :meth:`_reread_family_stubs` has nothing to read again (a home whose stubs this build made reads
        none). False when its converter's options cannot be read now, so the row is read (B13 round 45
        C2925)."""
        conv = self.registry.for_name(row.name)
        if conv is None:
            return False
        try:
            current = effective_options_hash(conv, row.name)
        except Exception:
            return False
        outs = [o for o in self.manifest.outputs_for(row.source_id, row.stable_id) if o.options_hash]
        return bool(outs) and all(o.options_hash == current for o in outs)

    def _family_reread(self, src: SourceConfig, arm: LocalArm, row: ItemRow, acc: _SourceAcc) -> None:
        """One row of :meth:`_reread_family_stubs`: fetched from this Mac with no download, marked read once
        the fetch returns, and converted again as a re-read, counted in ``read again`` (C2925).  A row whose
        converter cannot run now (pandoc missing for a ``.docx``) or whose fetch fails (evicted, gone or
        unreadable since the walk) is left unmarked, so the token waits for a cycle that reads it (B13 round
        46 C3107 with C3097, ruling 202)."""
        conv = self.registry.for_name(row.name)
        if conv is None or not self._runs(conv):
            return
        try:
            fetched = arm.fetch(_item_from_row(row), self.staging, ByteBudget(0, 1))
        except Exception as exc:  # evicted, gone or unreadable since the walk: it stays as it is, unmarked
            log.info("%s: %s was not read again for the family rule: %s", row.source_id, row.rel_path, exc)
            return
        # marked only once its bytes were read, inside _read_rows_once's savepoint: a failed fetch leaves the
        # row unmarked and the token open, as a dataless row does (B13 round 46 C3107 with C3097, ruling 202)
        self.manifest.set_meta(f"{_FAMILY_PARSE_META}{src.id}:{row.stable_id}", "1")
        try:
            started = _reread_clock()
            self._reread_n += 1
            try:
                self._after_fetch(src, row, fetched, acc, reread=True)
            finally:
                self._reread_s += _reread_clock() - started
        finally:
            _discard_staged(fetched, self.staging)

    def _row_sets(self) -> tuple[set[tuple[str, str]], ...]:
        """The cycle's per-row sets one conversion joins, in :class:`_RowBooks`' ``member`` order."""
        return (self._converted_ok, self._waiting_ids, self._credential_counted)

    def _row_books(self, row: ItemRow, acc: _SourceAcc) -> _RowBooks:
        """The books ``row``'s conversion may move that its savepoint cannot roll back, kept before the
        savepoint for :meth:`_restore_row_books` (B13 round 45 C2923, ruling 196): a first read's
        ``_after_fetch`` counts it converted and read first, and only then publishes, so a publish that raised
        left a row that was never converted counted as one."""
        key = (row.source_id, row.stable_id)
        return _RowBooks(
            reread=(self._reread_first, self._reread_kept),
            acc=acc.row_counts(),
            tally=tuple(self._tally[name] for name in _ROW_TALLY_KEYS),
            member=tuple(key in members for members in self._row_sets()),
        )

    def _restore_row_books(self, row: ItemRow, acc: _SourceAcc, books: _RowBooks) -> None:
        """Put back what :meth:`_row_books` kept, after ``row``'s savepoint rolled back: the counters as they
        were, and ``row`` out of each set it was not in.  ``acc.alarms`` and the OCR tallies stay."""
        self._reread_first, self._reread_kept = books.reread
        acc.set_row_counts(books.acc)
        for name, value in zip(_ROW_TALLY_KEYS, books.tally, strict=True):
            if value:
                self._tally[name] = value
            else:
                self._tally.pop(name, None)
        key = (row.source_id, row.stable_id)
        for members, was in zip(self._row_sets(), books.member, strict=True):
            if not was:
                members.discard(key)

    def _zero_byte_reread(self, src: SourceConfig, arm: LocalArm, row: ItemRow, acc: _SourceAcc) -> None:
        """One row of :meth:`_reread_zero_byte_stubs`: marked probed, staged empty or not at all, then
        converted again, a re-read counted in ``read again`` and never in ``converted`` (B13 round 43 C2422,
        ruling 166: uncounted, a sync that rewrote three such stubs said ``converted 1`` and no re-read),
        unless the old stub's page is gone (the mirror page deleted): :meth:`_after_fetch` then counts it as a
        first read, in ``converted`` and ``read again`` alike, its rule for a page not intact."""
        self.manifest.set_meta(_zero_byte_mark(row), "1")
        try:
            fetched = arm.stage_if_empty(_item_from_row(row), self.staging)
        except Exception as exc:  # it stays as it is
            log.info("%s: %s, listed empty, was not staged: %s", row.source_id, row.rel_path, exc)
            return
        if fetched is None:
            return
        try:
            if fetched.size != 0:  # a backstop: the probe stages only an empty file
                return
            started = _reread_clock()
            self._reread_n += 1
            self._whole_registry = True
            try:
                self._after_fetch(src, row, fetched, acc, reread=True)
            finally:
                self._whole_registry = False
                self._reread_s += _reread_clock() - started
        finally:
            _discard_staged(fetched, self.staging)

    def _recording_load(self, source_id: str) -> _Recordings:
        """The source's recording record, read once a cycle and kept current here.  A ``reading`` mark in it
        was left by a cycle that died in that read (a watchdog, a crash, a shutdown): one failed read of that
        recording, stored at once (spec S0 rule 7)."""
        record = self._recording_records.get(source_id)
        if record is None:
            record = _Recordings.parse(self.manifest.get_meta(_RECORDING_META + source_id))
            self._recording_records[source_id] = record
            if record.reading is not None:
                record.fail(record.reading, self._read_to(record.staged.get(record.reading)))
                self._save_recording(source_id)
        return record

    def _read_to(self, sha: str | None) -> int:
        """The media time (ms) the piece store holds of the recording staged under ``sha``: where its read
        stopped."""
        progress = self.pieces.progress(sha) if sha else None
        return progress[0] if progress is not None else 0

    def _save_recording(self, source_id: str, *, reading: str | None = None) -> None:
        """Store the source's ``_RECORDING_META`` value when it is not the one stored.  ``reading``: the
        recording about to be read; outside a transaction the write is committed on its own."""
        record = self._recording_load(source_id)
        record.reading = reading
        key, value = _RECORDING_META + source_id, record.value()
        stored = self.manifest.get_meta(key)
        if (stored or "") != value:
            self.manifest.set_meta(key, value)

    def _set_progress(self, source_id: str, stable: str, value: str) -> None:
        """Store ``RECORDING_PROGRESS_META`` of one recording (``""``: nothing is read of it now)."""
        key = f"{RECORDING_PROGRESS_META}{source_id}:{stable}"
        stored = self.manifest.get_meta(key)
        if stored != value and (stored is not None or value):
            self.manifest.set_meta(key, value)

    def _recordings_down(self) -> bool:
        """True once no recording is staged in this cycle: the media helper stopped answering, or the OCR
        helper stopped working (``_CycleOcr.down``).  A recording is read by both."""
        return self._media_down or (self.ocr is not None and self.ocr.down)

    def _helper_failed(self, name: str, result: ConversionResult) -> bool:
        """True when ``result`` is the ``no converter`` refusal a recording gets after a MediaError (or an
        OcrError) and the error was a helper's, not the file's (spec S0 rule 8): the OCR helper is down, or
        the media helper does not answer ``--version`` (5 s), which marks it down for the cycle."""
        refused = result.status is ConversionStatus.REFUSED and (result.reason or "").startswith(
            NO_CONVERTER_PREFIX
        )
        if not refused or not self._recording(name):
            return False
        if not self._recordings_down() and self.media is not None and not self.media.alive():
            self._media_down = True
            log.warning("%s", _MEDIA_DOWN, extra={ECHOED_WHEN: "alarm"})
        return self._recordings_down()

    def _recording_pass(self) -> None:
        """Read recordings, once every source has had its queue and its re-reads (spec S0 rule 4).

        A recording with stored pieces first (the one started earliest first), then new and changed ones,
        then online-only ones, then the stubs a re-read would pick (a ``no converter`` stub from before
        recordings were read, a page the converter calls outdated), each group in source order, then stable
        id.  Only a run no tool timeout ends reads one (rule 5): a background cycle works pieces of one
        recording at a time until ``_RECORDING_BUDGET_S`` of recording work is used, the piece in flight
        finishing, and ``agentsync materialise PATH`` reads each recording it names to the end, one after the
        other.  An interactive ``sync`` reads none: its queues left them waiting, save a recording on this
        Mac that holds no bytes, which a queue classes ``empty`` where the recording converter is registered
        (``_empty_recording``, reading none of it), so it never waits here.  No recording is staged once a
        helper stopped working (rule 8)."""
        if self.recordings == "none" or not self._recording_suffixes():
            return
        candidates = self._recording_candidates()
        if not candidates:
            return
        self.lock.beat(LockStage.RECORDINGS)
        self._in_recording_pass = True
        try:
            with recording_mod.work_allowance(
                None if self.recordings == "named" else _RECORDING_BUDGET_S
            ) as allowance:
                fetches = 0
                for src, arm, row, stub in candidates:
                    if allowance.used_up or self._recordings_down():
                        break
                    online = row.dataless or src.kind.is_graph
                    if online and not self._may_download(src, row, fetches):
                        continue
                    fetches += online
                    try:
                        self._read_recording(src, arm, row, stub=stub, online=online, allowance=allowance)
                    except Exception as exc:  # one recording's trouble: reported, never the source's failure
                        if _manifest_unreadable(exc):  # the manifest's damage is no recording's
                            raise
                        log.exception("%s: reading a recording stopped", src.id)
                        self._acc(src).errors.append(f"reading a recording stopped: {type(exc).__name__}")
        finally:
            self._in_recording_pass = False

    def _recording_candidates(self) -> list[tuple[SourceConfig, SourceArm, ItemRow, bool]]:
        """(source, arm, row, stub path) of every recording the pass may read, in the order it reads them
        (``_recording_pass``).  The stub path is taken only for a local or inbox file the pass listed
        unchanged and in scope, on this Mac, and never in a ``materialise PATH`` run."""
        order = {src.id: n for n, src in enumerate(self.selected)}
        ranked: list[tuple[tuple[int, int, int, str], SourceConfig, SourceArm, ItemRow, bool]] = []
        for src in self.selected:
            arm = self._recording_arms.get(src.id)
            if arm is None:
                continue
            record = self._recording_load(src.id)
            # a recording the walk withheld as still settling is read by no stage this pass, queued or a
            # stub to read again (B13 round 43 C2509, ruling 165); ``materialise PATH`` reads the files it
            # names whatever their settle hold, as the source queue does (B13 round 44 C2645 with C2705,
            # ruling 183)
            held = (
                frozenset()
                if self.forced_paths
                else self._withheld.get(src.id, (frozenset(), frozenset()))[0]
            )
            queued = {
                sid: row
                for sid, row in self.manifest.get_items(src.id, self._recording_queue.get(src.id, ())).items()
                if sid not in held
            }
            picked = [(row, False) for row in queued.values()]
            targets = self._reread_targets(src.id, recordings=True) if not self.forced_paths else []
            after = ""
            while isinstance(arm, LocalArm) and targets:
                rows = self.manifest.reread_candidates(
                    src.id, targets, seen_run=self.run_id, skip=held, after=after, limit=_WORK_BATCH
                )
                if not rows:
                    break
                after = rows[-1].stable_id
                picked += [(r, True) for r in rows if r.stable_id not in queued and arm.in_scope(r.rel_path)]
            for row, stub in picked:
                online = row.dataless or src.kind.is_graph
                if online and not self._recording_downloads():
                    continue  # it waits for a run that may download it (rule 3)
                sha = row.canonical_sha256
                if not online and sha and self.pieces.progress(sha) is not None:
                    key = (0, record.started.get(row.stable_id, self.run_id))
                elif online:
                    key = (2, -(row.mtime_ns or 0))  # newest first
                else:
                    key = (3 if stub else 1, 0)
                ranked.append(((*key, order[src.id], row.stable_id), src, arm, row, stub))
        ranked.sort(key=lambda r: r[0])
        return [(src, arm, row, stub) for _key, src, arm, row, stub in ranked]

    def _recording_downloads(self) -> bool:
        """True when this cycle's recording pass may download a recording (spec S0 rule 3, ruling 1): only a
        reconcile job or ``agentsync materialise PATH``; never a poll cycle or an interactive sync."""
        return self.recordings == "named" or (
            self.recordings == "background" and self.mode is CycleMode.RECONCILE
        )

    def _may_download(self, src: SourceConfig, row: ItemRow, fetches: int) -> bool:
        """True when the pass downloads ``row`` now (spec S0 rule 3).  Not past ``_RECORDING_FETCHES`` in a
        background cycle; never one over ``_RECORDING_MAX_BYTES`` (it is counted as one that could not be
        downloaded); not one whose download failed in ``_REREAD_ATTEMPTS`` cycles while its stat and
        online-only flag are as they were then, unless ``materialise PATH`` names it; and only while the
        volume keeps twice its size and ``_RECORDING_SPARE_BYTES`` free."""
        size = max(row.size or 0, 0)
        if size > _RECORDING_MAX_BYTES:
            self._download_refused(src, row, count=False)
            return False
        if self.recordings == "background" and fetches >= _RECORDING_FETCHES:
            return False
        tries, key = self._recording_load(src.id).fetch.get(row.stable_id, (0, ""))
        if not self.forced_paths and tries >= _REREAD_ATTEMPTS and key == _stat_key(row):
            return False
        if _free_bytes(self.staging) < 2 * size + _RECORDING_SPARE_BYTES:
            log.info("%s: a recording waits for free disk space before it is downloaded", src.id)
            return False
        return True

    def _download_refused(self, src: SourceConfig, row: ItemRow, *, count: bool = True) -> None:
        """The OS refused a recording's download (``errno 89``, a policy), it passed its deadline, or it is
        too large: ``HYDRATION_REFUSED``, never rule 3.  ``count``: one more failed download at this stat, so
        it is tried once more in a later reconcile, then only when the stat changes.  A ``materialise PATH``
        run that names it says what to do in Finder."""
        sid, stable = src.id, row.stable_id
        if count:
            record = self._recording_load(sid)
            tries, key = record.fetch.get(stable, (0, ""))
            record.fetch[stable] = (tries + 1 if key == _stat_key(row) else 1, _stat_key(row))
            self._save_recording(sid)
        fresh = self.manifest.get_item(sid, stable) or row
        if fresh.state in (RowState.LIVE, RowState.DATALESS) and fresh.state_reason != HYDRATION_REFUSED:
            self.manifest.set_state(sid, stable, fresh.state, HYDRATION_REFUSED)
        if self.forced_paths:
            self._acc(src).alarms.append(_RECORDING_NOT_DOWNLOADED.format(path=row.rel_path))

    def _read_recording(
        self,
        src: SourceConfig,
        arm: SourceArm,
        row: ItemRow,
        *,
        stub: bool,
        online: bool = False,
        allowance: recording_mod.Allowance | None = None,
    ) -> None:
        """Read one recording in a manifest transaction of its own (spec S0 rule 7).

        Before it is read the source's record says so in a write committed on its own (``reading``); the
        recording's transaction clears it and stores what the read came to.  So a read that raises is
        counted, and so is one the process died in (``_recording_load``).  ``stub``: the stub path, where a
        read that fails keeps the page or stub the recording has (``_after_fetch`` with ``reread``).
        ``online``: reading it is a download, under an allowance of its own (never the source's
        ``ByteBudget``) and a deadline; a refusal or the deadline makes it ``HYDRATION_REFUSED``.
        ``allowance``: the pass's recording allowance, charged for the staging copy and for the work of a
        Graph recording read to the end under an allowance of its own (spec S0 rule 5).

        The canonical hash of the staged bytes goes into the record (``staged``) in a write committed on its
        own, before the read: a kill rolls back the hash the read stores on the row, and the pieces it left
        are found by this one."""
        sid, stable, acc = src.id, row.stable_id, self._acc(src)
        record = self._recording_load(sid)
        if self.forced_paths:
            record.forget(stable)  # ``materialise PATH`` names it: its count starts again (O13)
        elif record.failed.get(stable, 0) >= _REREAD_ATTEMPTS:
            with self.manifest.transaction():
                self._recording_given_up(src, row, acc)
                self._flush_changes()
                self._save_recording(sid)
            return
        self._save_recording(sid, reading=stable)
        item = _item_from_row(row)
        started = _recording_clock()
        try:
            if online:
                deadline = _RECORDING_DEADLINE_S + max(row.size or 0, 0) / _RECORDING_FLOOR_BPS
                budget = ByteBudget(_RECORDING_MAX_BYTES, 1)
                fetched = _fetch_by(deadline, lambda: arm.fetch(item, self.staging, budget))
            else:
                fetched = arm.fetch(item, self.staging, ByteBudget(0, 1))
        except Exception as exc:  # gone, evicted or unreadable since the walk: the next pass says what it is
            self._save_recording(sid)
            if isinstance(exc, AuthRequiredError):
                raise
            refused = (DatalessRefusedError, ProviderTimeoutError, PermissionError, _DownloadDeadline)
            if online and isinstance(exc, refused):
                log.info("%s: an online-only recording could not be downloaded (%s)", sid, type(exc).__name__)
                self._download_refused(src, row)
            else:
                log.debug("a recording could not be read (%s); it waits", type(exc).__name__)
            return
        finally:
            _charge(allowance, started)
        if online:  # on this Mac now: what a refused download left on the row is void
            record.fetch.pop(stable, None)
            if row.state_reason == HYDRATION_REFUSED:
                self.manifest.set_state(sid, stable, row.state, None)
        started = _recording_clock()
        try:
            h1 = canonical_hash(fetched.path, suffix=item.suffix)
        except OSError as exc:  # gone or unreadable since it was staged: the next pass says what it is
            log.debug("a staged recording could not be hashed (%s); it waits", type(exc).__name__)
            _discard_staged(fetched, self.staging)
            self._save_recording(sid)
            return
        finally:
            _charge(allowance, started)
        record.staged[stable] = h1.sha256
        self._save_recording(sid, reading=stable)
        with self.manifest.transaction():
            try:
                # A Graph recording is read to the end in the run that downloaded it: nothing keeps its bytes
                # for a later cycle, which would download it again (one recording is under 900 s of work)
                whole: contextlib.AbstractContextManager[recording_mod.Allowance | None] = (
                    recording_mod.work_allowance(None) if src.kind.is_graph else contextlib.nullcontext()
                )
                with whole as inner:
                    try:
                        result = self._after_fetch(src, row, fetched, acc, reread=stub, h1=h1)
                    finally:
                        if inner is not None and allowance is not None:
                            allowance.spent_s += inner.spent_s
            except RecordingNotFinished as signal:
                self._recording_waits(src, row, acc, signal)
            except _HelperDown:  # no file's failure: the recording waits as it was, its read not counted
                if self._media_down and _MEDIA_DOWN not in acc.alarms:
                    acc.alarms.append(_MEDIA_DOWN)
                # the OCR helper that went down reading this recording's frames: its alarm, which no later
                # file of this pass adds (B13 round 16 T56)
                if self.ocr is not None and self.ocr.down and _OCR_DOWN not in acc.alarms:
                    acc.alarms.append(_OCR_DOWN)
                if self.pieces.progress(h1.sha256) is None:
                    record.staged.pop(stable, None)  # nothing was stored under it
            except Exception as exc:  # its pages may be half written: as pending work they are checked again
                if _manifest_unreadable(exc):  # the manifest's damage is no recording's
                    raise
                log.warning("%s: a recording's read failed (%s)", sid, type(exc).__name__)
                acc.errors.append(_one_line(f"{row.rel_path!r}: {type(exc).__name__}: {exc}"))
                self.manifest.set_verdict(sid, stable, Verdict.MAYBE_CHANGED)
                self._recording_failed(src, row, acc)
            else:
                self._recording_read(src, row, acc, result, stub=stub)
            finally:
                _discard_staged(fetched, self.staging)
            self._flush_changes()
            self._save_recording(sid)

    def _recording_waits(
        self, src: SourceConfig, row: ItemRow, acc: _SourceAcc, signal: RecordingNotFinished
    ) -> None:
        """The read stopped with pieces left (spec 4.1): the recording waits, never failed (ruling 4), with
        how much of it is read in ``RECORDING_PROGRESS_META``.  A piece that passed its deadline is one failed
        read, and a second such cycle gives the recording up (O13)."""
        sid, stable = src.id, row.stable_id
        record = self._recording_load(sid)
        record.started.setdefault(stable, self.run_id)
        if signal.timed_out and self._recording_failed(src, row, acc, at=signal.done_ms):
            return
        fresh = self.manifest.get_item(sid, stable) or row
        if fresh.state in (RowState.LIVE, RowState.DATALESS) and fresh.state_reason is None:
            self.manifest.set_state(sid, stable, fresh.state, RECORDING_WAITS)
        self._set_progress(sid, stable, f"{signal.done_ms} {signal.total_ms}")

    def _recording_read(
        self, src: SourceConfig, row: ItemRow, acc: _SourceAcc, result: ConversionResult | None, *, stub: bool
    ) -> None:
        """Settle what one finished read came to.  A failed read (the converter failed, or the media helper
        failed on this file while it still answers) counts against the recording; a first read that came to
        no conversion (None: its content is a purged item's) settles nothing; any other read is done with:
        it waits no more, and its pieces go now that its page is in the converter cache (4.1)."""
        sid, stable = src.id, row.stable_id
        if stub:  # None: the read failed and the page or stub it had is kept
            failed = result is None or self._lacks(row.name, result)
        elif result is None:
            return
        else:
            failed = result.status is ConversionStatus.FAILED or self._lacks(row.name, result)
        if failed:
            self._recording_failed(src, row, acc)
            return
        record = self._recording_load(sid)
        record.forget(stable)
        staged = record.staged.pop(stable, None)
        fresh = self.manifest.get_item(sid, stable)
        if fresh is not None and fresh.state_reason == RECORDING_WAITS:
            self.manifest.set_state(sid, stable, fresh.state, None)
        self._set_progress(sid, stable, "")
        sha = (result.canonical_sha256 if result is not None else "") or (
            fresh.canonical_sha256 if fresh is not None else None
        )
        for done in {sha, staged}:
            if done:
                self.pieces.remove(done)

    def _recording_failed(
        self, src: SourceConfig, row: ItemRow, acc: _SourceAcc, *, at: int | None = None
    ) -> bool:
        """Count one failed read of a recording at the piece after ``at`` ms (by default where its stored
        pieces end); True when that was the second failure of that piece and it is given up."""
        record = self._recording_load(src.id)
        if at is None:
            at = self._read_to(record.staged.get(row.stable_id))
        if record.fail(row.stable_id, at) < _REREAD_ATTEMPTS:
            return False
        self._recording_given_up(src, row, acc)
        return True

    def _recording_given_up(self, src: SourceConfig, row: ItemRow, acc: _SourceAcc) -> None:
        """Settle a recording whose read stopped or failed in two cycles as the O13 stub, on the first-read
        path and the stub path alike.  Its stored pieces are kept, so ``agentsync materialise PATH`` resumes
        from them; the count starts again with the stub."""
        sid, stable = src.id, row.stable_id
        fresh = self.manifest.get_item(sid, stable) or row
        stub = self._stub(fresh, ConversionStatus.UNREADABLE, _RECORDING_STOPPED)
        self._publish(src, fresh, stub, acc, quarantine_reason=_RECORDING_STOPPED)
        self._recording_load(sid).forget(stable)
        self._set_progress(sid, stable, "")
        log.warning("%s: a recording whose read stopped in two syncs was given up", sid)

    def _prune_pieces(self) -> None:
        """Reconcile's clean-up of the piece store (spec 4.1): a recording's folder goes once no row waits on
        its hash.  A recording that waits, is read in part behind its stub, or was given up (O13) keeps its
        pieces, and so does the hash an unfinished read was staged under (``staged``: a kill rolls back the
        row's), while the row is there; the record forgets the others.  Never in a cycle without the
        recording converter, which cannot tell what is a recording."""
        if not self._recording_suffixes() or not self.pieces.pending():
            return
        keep: set[str] = set()
        for src in self.config.sources:
            record, present = self._recording_load(src.id), set[str]()
            for row in self.manifest.iter_items(src.id, states=_PRESENT):
                if not self._recording(row.name):
                    continue
                present.add(row.stable_id)
                staged, sha = record.staged.get(row.stable_id), row.canonical_sha256
                if staged:
                    keep.add(staged)
                if sha and (
                    row.state_reason in (RECORDING_WAITS, *_RECORDING_STOPPED_REASONS)
                    or _no_converter_stub(row)
                    or row.last_verdict is Verdict.DEFERRED
                ):
                    keep.add(sha)
            for stable in set(record.staged) - present:
                del record.staged[stable]
            self._save_recording(src.id)
        removed = self.pieces.prune(keep)
        if removed:
            log.info("piece store: %d recording folder(s) no row waits on removed", removed)

    def _forced_ids(self, src: SourceConfig) -> set[str] | None:
        """Stable ids named by ``agentsync materialise PATH`` for this source (None = no restriction)."""
        if not self.forced_paths:
            return None
        wanted = self.forced_paths.get(src.id, set())
        out: set[str] = set()
        for rel in sorted(wanted):
            row = self.manifest.item_by_path(src.id, rel)
            if row is None and rel in self._withheld.get(src.id, (frozenset(), frozenset()))[1]:
                # a new inbox file the walk withheld as settling has no row yet: not unknown (C2813)
                self._acc(src).alarms.append(
                    f"materialise: {rel} is still being written (changed within the last "
                    f"{src.quiescence_s}s); run materialise again once it settles"
                )
            elif row is None:
                self._acc(src).alarms.append(f"materialise: {rel} is not a known file of {src.id}")
            elif not row.is_dir:
                out.add(row.stable_id)
        return out

    def _rewrite(self, src: SourceConfig, row: ItemRow, acc: _SourceAcc) -> bool:
        """Re-render ``row``'s pages for the path and metadata it has now, bodies kept (a rename, a
        METADATA_ONLY change).

        False when the pages could not follow the file because a sidecar has no name that fits beside the
        new path: the item is then published as the stub ``_publish`` writes for such a page, and the caller
        must not mark the row unchanged.  Any other failure is logged and the row queued for a re-fetch."""
        outs = self.manifest.outputs_for(row.source_id, row.stable_id)
        if not any(o.status is not OutputStatus.TOMBSTONE for o in outs):
            return True
        try:
            self.changes += self.publisher.rewrite_frontmatter(row, self.run_id)
        except SidecarPathError as exc:
            self._publish_path_stub(src, row, acc, exc)
            return False
        except PublishError as exc:
            log.warning("%s/%s: frontmatter rewrite failed (%s); queued for re-fetch", *_row_ids(row), exc)
            self.manifest.set_verdict(row.source_id, row.stable_id, Verdict.MAYBE_CHANGED)
        return True

    def _removals(
        self,
        src: SourceConfig,
        pc: PassClassification,
        rows_before: dict[str, ItemRow | None],
        acc: _SourceAcc,
        scan_items: dict[str, SourceItem] | None = None,
        *,
        complete_full: bool = False,
        out_of_scope: Sequence[str] = (),
        judged: bool = False,
    ) -> None:
        """Apply the pass's removals.  ``out_of_scope``: present rows of a local or inbox source that an
        incomplete pass did not list and whose path fails the arm's ``in_scope``.  ``judged``: a complete
        pass of such a source with a scope change pending, where ``out_of_scope`` holds the deletion
        candidates the config no longer covers (or that an earlier root listed) and no other."""
        scan_items = scan_items or {}
        today = self.today()
        confirmed_now: list[str] = []  # files _confirmed_absent confirmed this pass
        breaker_held = False  # a tripped breaker these confirmed deletions clear once their purges are queued
        said_now = False  # whether their alarm is this method's (local/inbox, two passes)
        if src.kind in (SourceKind.LOCAL, SourceKind.INBOX):
            self.manifest.clear_absent_marks(src.id, self.run_id)
        scope_key = _SCOPE_CHANGE_META + src.id
        scope_changed = self.manifest.get_meta(scope_key) not in (None, "")
        removals: list[tuple[str, str]] = []
        for c in pc.verdicts:
            if c.verdict is not Verdict.DELETED or c.reason != "provider-tombstone":
                continue
            row = self.manifest.get_item(src.id, c.stable_id)
            if row is None or row.state is RowState.TOMBSTONE or rows_before.get(c.stable_id) is None:
                continue
            item = scan_items.get(c.stable_id)
            extra = {**dict(row.extra), **(dict(item.extra) if item is not None else {})}
            why = str(extra.get("removed") or extra.get("removed_reason") or "")
            reason = _removal_reason(why)
            removals.append((c.stable_id, reason))
            if row.is_dir:
                # A folder moved out of scope (or deleted) arrives as ONE delta record; its descendants
                # produce none.  They left with it: same reason, or they would stay live until a FULL pass
                # read their absence as an upstream deletion and queued purges (review correctness-folder).
                removals += [
                    (d.stable_id, reason)
                    for d in self.manifest.descendants(src.id, c.stable_id)
                    if d.state in _PRESENT and d.stable_id not in scan_items
                ]
        if out_of_scope:
            # These rows are retired on the config alone: exempt from the breaker, no purge.  An incomplete
            # pass has no deletion candidates, and absence from it proves nothing; left alone they would stay
            # pending work for ever on a source whose walk never completes.  A judged complete pass of a local
            # or inbox source hands over the candidates that left scope, and the rest take the ordinary path.
            removals += [(sid, _SCOPE_CHANGE_REASON) for sid in out_of_scope]
            acc.alarms.append(_scope_change_alarm(len(out_of_scope)))
        absent, tripped = pc.deletion_candidates, pc.breaker_tripped
        if judged and out_of_scope:
            # The rows retired above left with the config.  The other absent files are still in scope, so the
            # scope change does not explain them: they meet the breaker, judged again without the retired
            # rows on either side, and the two-pass check, like any absence.  The live count is the one the
            # pass started with: the files it has just added must not raise the limit.
            retired = set(out_of_scope)
            absent = tuple(sid for sid in absent if sid not in retired)
            if tripped:
                active = self.manifest.breaker_active(src.id, _iso(self.now()))
                live = max(0, acc.live_rows - len(retired))
                tripped = active or breaker_trips(len(absent), live, self.config.breaker)
                acc.breaker_tripped = tripped and bool(absent or active)
        if absent and scope_changed and not judged:
            # sources.toml narrowed this source (path/folder, include/exclude): the files still exist
            # upstream, the operator took them out of scope.  Retire their pages (exempt from the breaker, as
            # retirement is), never "deleted upstream", never a purge (review correctness-scope-change).
            removals += [(sid, _SCOPE_CHANGE_REASON) for sid in absent]
            acc.alarms.append(_scope_change_alarm(len(absent)))
        elif absent:
            if tripped:
                now = self.now()
                if not self.manifest.breaker_active(src.id, _iso(now)):
                    until = _iso(now + timedelta(days=self.config.breaker.hold_days))
                    self.manifest.trip_breaker(
                        src.id, candidates=len(absent), tripped_at=_iso(now), until=until
                    )
                acc.breaker_tripped = True
                acc.alarms.append(
                    f"deletion breaker TRIPPED: {plural(len(absent), 'absent file')} held, nothing "
                    f"removed; if the deletion is real run `{skill.AGENTSYNC_BIN} accept-deletions {src.id}` "
                    "or retire the source"
                )
            else:
                confirmed = self._confirmed_absent(src, absent, rows_before, acc)
                removals += [(sid, "deleted-upstream") for sid in confirmed]
                confirmed_now = list(confirmed)
                local = src.kind in (SourceKind.LOCAL, SourceKind.INBOX)
                said_now = local and src.id not in self.accept_deletions
                srow = self.manifest.get_source(src.id)
                # cleared once the purges are queued: a refused queue keeps an operator's accept unspent
                breaker_held = srow is not None and srow.breaker_tripped_at is not None
        elif src.id in self.accept_deletions:
            srow = self.manifest.get_source(src.id)
            held = srow is not None and srow.breaker_tripped_at is not None
            unlisted: set[str] = set()
            if not complete_full:
                unlisted = {r.stable_id for r in self.manifest.unseen_live(src.id, self.run_id)}
                unlisted -= set(out_of_scope)  # retired above on the config's word, not held
            if not unlisted:
                # Nothing absent (a complete pass), or a pass that listed every known file: the breaker holds
                # no file, so clearing it spends no assertion.
                if held:
                    self.manifest.clear_breaker(src.id)
            else:
                # The listing stopped short of known files, so none is confirmed absent and the operator's
                # assertion has nothing to apply. Clearing the breaker here would spend it: the next complete
                # pass trips again on the same files (N15). Keep it, report it, say no deletion applied.
                acc.breaker_tripped = self.manifest.breaker_active(src.id, _iso(self.now()))
                acc.alarms.append(  # an expired hold is not said to hold files
                    _accept_incomplete_alarm(
                        src.id, srow.breaker_candidates if acc.breaker_tripped and srow else None
                    )
                )
        if scope_changed and complete_full:
            self.manifest.set_meta(scope_key, "")
        last_commit = gitops.head_sha(self.repo) if removals else None
        refused: str | None = None  # the purge queue's refusal, in words
        kept: set[str] = set()  # confirmed deletions whose purge was refused
        unaudited = 0  # purges queued whose audit line was refused, said once after the loop (A56)
        unaudited_why = ""
        for stable_id, reason in sorted(set(removals)):
            if reason == "deleted-upstream" and self.gov.purge_on_upstream_delete:
                # C15 req 38: a confirmed deletion (explicit, or absent past the breaker) queues a purge; the
                # history rewrite itself runs only from `agentsync purge --queue` (operator-scheduled). Queued
                # BEFORE the tombstone: a refused queue left the row a tombstone, which no later pass confirms
                # again, so its purge was lost for good; the row stays a deletion candidate, and the next
                # complete pass confirms it and queues it then (B13 round 22 Z54)
                if refused is None:
                    try:
                        governance.enqueue_purge(
                            self.config.state_paths.root,
                            governance.PurgeSelector(source_id=src.id, stable_id=stable_id),
                            governance.PurgeReason.UPSTREAM_DELETED,
                            # the item's retired ids, which a new start or a restored copy loses (I93)
                            aliases=self.manifest.aliases_of(src.id, stable_id),
                            now=self.now(),
                        )
                    except (governance.GovernanceError, OSError) as exc:
                        refused = self._queue_refused(exc)
                        if self._queued(src.id, stable_id):  # written, then its audit line refused
                            # each later purge is still queued (skipping them would lose them), and the
                            # refusal is said once with its count, not once per deletion (B13 round 23 A56)
                            unaudited += 1
                            unaudited_why = refused
                            refused = None
                if refused is not None:
                    kept.add(stable_id)
                    continue
            self.changes += self.publisher.tombstone(
                src.id,
                stable_id,
                reason=reason,
                run_id=self.run_id,
                today=today,
                last_commit=last_commit,
                archive=self.gov.archive,
            )
        self.changes += self.publisher.reap(today)
        if unaudited:
            said = _one_line(
                f"purge audit: {plural(unaudited, 'queued purge')} {'has' if unaudited == 1 else 'have'} no "
                f"audit line: {unaudited_why}"
            )
            log.error("source %s: %s", src.id, said)
            acc.failed = True
            acc.errors.append(said)
        if breaker_held and refused is None:
            self.manifest.clear_breaker(src.id)
        if said_now:
            self._absent_alarm([sid for sid in confirmed_now if sid not in kept], acc)
        if refused is not None:
            # this source fails, in words: no type name, no traceback, and no "purge queued" (Z54). Its cursor
            # is not kept, so a delta that carried a provider's deletion is read again next pass (the generic
            # handler's rule), and the pass's row records the error (the reviewer's)
            log.error("source %s: purge queue: %s", src.id, refused)
            acc.failed = True
            acc.errors.append(_one_line(f"purge queue: {refused}"))
            acc.absent_removed -= len(kept & set(confirmed_now))
            self.manifest.stage_cursor(src.id, None, self.run_id)
            self._record_error(src, acc, _one_line(f"purge queue: {refused}"))
            # the breaker is named only where one is recorded (B13 round 23 A55: an accept with none said it
            # held them); a Graph full pass's absence is checked again only by the next full pass, which a
            # delta poll is not (A52: its kept cursor replays only a delta's own tombstones)
            accept = f"run `{skill.AGENTSYNC_BIN} accept-deletions {src.id}` again once the queue opens"
            if breaker_held:
                again = f"the breaker still holds them: {accept}"
            elif src.id in self.accept_deletions:
                again = accept
            elif src.kind not in (SourceKind.LOCAL, SourceKind.INBOX) and acc.pass_kind is PassKind.FULL:
                again = "retried by the next full pass (the scheduled reconcile)"
            else:
                again = "retried next pass"
            acc.alarms.append(
                f"{plural(len(kept), 'file')} deleted upstream kept {'its' if len(kept) == 1 else 'their'} "
                f"page(s): purge NOT queued; {again}"
            )

    def _queued(self, source_id: str, stable_id: str) -> bool:
        """Whether the purge of ``stable_id`` is in the queue now (never raises: a queue it cannot read is
        no queued purge)."""
        selector = governance.PurgeSelector(source_id=source_id, stable_id=stable_id)
        # the reason too, as enqueue_purge's own match: a label escalation's entry is no such purge (A57)
        try:
            return any(
                q.selector == selector and q.reason is governance.PurgeReason.UPSTREAM_DELETED
                for q in governance.pending_purges(self.config.state_paths.root)
            )
        except Exception:
            return False

    def _queue_refused(self, exc: Exception) -> str:
        """The purge queue's refusal in words: a file this account cannot open, by its name, the system's
        words and the state folder's fix for it (status's, round 21 Y45), else the error's own message."""
        from agentsync.ops import doctor  # noqa: PLC0415 - doctor imports this module

        cause = exc if isinstance(exc, OSError) else exc.__cause__
        access = (
            isinstance(cause, OSError) and cause.errno in ACCESS_ERRNOS
        )  # else no access fix (reviewer's)
        if access and isinstance(cause, OSError) and isinstance(cause.filename, str | bytes | os.PathLike):
            path = Path(os.path.realpath(os.fsdecode(cause.filename)))
            root = Path(os.path.realpath(expand(self.config.state_paths.root)))
            fix = doctor.state_path_fix(root, path)
            return f"{path.name} cannot be opened: {cause.strerror or cause}; fix: {fix}"
        return _one_line(str(exc))

    def _confirmed_absent(
        self,
        src: SourceConfig,
        candidates: Sequence[str],
        rows_before: dict[str, ItemRow | None],
        acc: _SourceAcc,
    ) -> list[str]:
        """Local/inbox: a file must be absent from TWO complete passes before it is tombstoned (and its purge
        queued).  One walk can land inside an Office save sequence (the original renamed to an excluded
        ``~WRL*.tmp``, its replacement not yet in place); the next pass then pairs the new inode with the
        old row as a safe-save instead of splitting the document.  Graph sources delete on one pass (their
        ids are stable; absence there is not a save artefact)."""
        if src.kind not in (SourceKind.LOCAL, SourceKind.INBOX) or src.id in self.accept_deletions:
            acc.absent_removed += len(candidates)  # no alarm here: the source's line is what says so
            return list(candidates)
        rows = self.manifest.get_items(src.id, candidates)
        confirmed: list[str] = []
        first: list[str] = []
        for sid in candidates:
            row = rows.get(sid) or rows_before.get(sid)
            seen_absent = row.extra.get("absent_since_run") if row is not None else None
            if isinstance(seen_absent, int) and seen_absent < self.run_id:
                confirmed.append(sid)
            else:
                first.append(sid)
        if first:
            self.manifest.mark_absent(src.id, first, self.run_id)
            acc.absent_marked += len(first)
            acc.alarms.append(
                f"{plural(len(first), 'file')} absent from this complete pass: "
                f"{'its' if len(first) == 1 else 'their'} page(s) become deletion notice(s) only if still "
                "absent next pass"
            )
        acc.absent_removed += len(confirmed)  # its alarm comes after the purge is queued (_absent_alarm)
        return confirmed

    def _absent_alarm(self, removed: Sequence[str], acc: _SourceAcc) -> None:
        """The alarm of the files :meth:`_confirmed_absent` confirmed whose pages are now deletion notices,
        said after their purge was queued, so "purge queued" is never said of one the queue refused (B13
        round 22 Z54)."""
        if not removed:
            return
        purge = "; purge queued" if self.gov.purge_on_upstream_delete else ""  # off under archive
        acc.alarms.append(
            f"{plural(len(removed), 'file')} still absent from this complete pass: "
            f"{'its' if len(removed) == 1 else 'their'} page(s) are now deletion notice(s) (deleted "
            f"upstream{purge})"
        )

    def _retire(self, src: SourceConfig, acc: _SourceAcc) -> None:
        """Retirement: tombstone the whole source in this (labelled) commit, exempt from the breaker."""
        acc.skipped_reason = "retired"
        reason = f"retired:{_one_line(src.retired_reason or 'retired', 80)}"
        today, last_commit = self.today(), gitops.head_sha(self.repo)
        for row in list(self.manifest.iter_items(src.id, states=_PRESENT)):
            if row.is_dir:
                continue
            self.changes += self.publisher.tombstone(
                src.id, row.stable_id, reason=reason, run_id=self.run_id, today=today, last_commit=last_commit
            )
        self.manifest.drop_cursor(src.id)
        self.changes += self.publisher.reap(today)
        self.manifest.record_source_pass(
            self.run_id, src.id, pass_kind=None, enumeration_complete=False, cursor_reset=False,
            counts={}, skipped_reason="retired",
        )  # fmt: skip

    # ---- one item -----------------------------------------------------------------------------------------
    def _ocr_image(self, row: ItemRow) -> bool:
        """True when ``row`` is an image this cycle's registry reads by OCR."""
        conv = self.registry.for_name(row.name)
        return conv is not None and conv.converter_id == ImageConverter.converter_id

    def _no_converter(self, src: SourceConfig, row: ItemRow) -> ConversionResult | None:
        """The refusal of a file nothing converts, decided from its name: no byte is read for it.

        An image OCR would read is refused the same way while reading it means a download (an online-only
        file, any Graph item). No image was ever downloaded, and hydrating a photo library is the operator's
        choice, never a side effect of OCR: an image that was never read keeps the stub it has without an
        engine, and one that was read while it was on this Mac keeps its page (``_keeps_page``). Only an
        image already on this Mac is read.

        A .msg under a label rule is refused so too while reading it means a download (B13 round 5 F73),
        unless ``materialise PATH`` names it, which asks for that download: msg-mime reads one that holds MIME
        text, but a binary one, the common kind, can never be screened, and the page it had before the rule
        must not stay up until its bytes can be fetched (one the OS refuses to hydrate gets the stub when its
        fetch is refused: ``_process``).  One on this Mac is read."""
        download = read_needs_download(graph=src.kind.is_graph, dataless=row.dataless)  # C1257
        forced = row.rel_path in self.forced_paths.get(src.id, ())
        if self.registry.for_name(row.name) is not None and not (
            (self._ocr_image(row) and download) or (self._msg_withheld(row) and download and not forced)
        ):
            return None
        return convert_file(
            self.staging / "unused",
            name=row.name,
            content_sha256="",
            canonical_sha256="",
            registry=_NO_CONVERTERS,
            cache=self.cache,
        )

    def _msg_withheld(self, row: ItemRow) -> bool:
        """True when ``row`` is a .msg under a label rule: only one that holds MIME text is read then."""
        return self.registry.policy.labels_active and Path(row.name).suffix.lower() == ".msg"

    def _reads_with_ocr(self, name: str) -> bool:
        """True when the converter this cycle's registry routes ``name`` to reads with the engine: an
        image, a PDF, a deck, a Word or OpenDocument file.  Such a converter has the OCR options."""
        conv = self.registry.for_name(name)
        return self.ocr is not None and conv is not None and "ocr_languages" in conv.options()

    def _ocr_waits(self, src: SourceConfig, row: ItemRow) -> bool:
        """True when ``row`` is left for a later cycle's OCR, before a byte of it is read.

        An image on this Mac waits once the cycle's OCR time is used (``_OCR_BUDGET_S``).  So does a Graph
        item whose converter reads with the engine, and also when the helper stopped working: converted
        now it would get the page without OCR, and nothing reads a Graph file again (a re-read never
        downloads), so that page would stay until the file's bytes change.  Waiting costs no download; the
        next cycle converts it with OCR.  A document on this Mac does not wait (``_converting``)."""
        if self.ocr is None or not self._ocr_over():
            return False
        if self._ocr_image(row):
            return self.ocr.spent_s >= _OCR_BUDGET_S
        return src.kind.is_graph and self._reads_with_ocr(row.name)

    def _keeps_page(self, row: ItemRow, acc: _SourceAcc) -> bool:
        """True when ``row`` is an image that is not read because reading it would be a download, and that
        has the page OCR made of it while it was on this Mac: the page is kept.

        The row is settled as the online-only file it is, and nothing is published.  Without this, whatever
        made such a row pending work (a ``materialise PATH`` run that names it, a repair) replaced its page
        with the ``no converter`` stub.  Under a label rule there is no image converter at all, and the
        stub is what the rule asks for, as it is for a .msg (B13 round 5 F73)."""
        if self.registry.for_name(row.name) is None or self._msg_withheld(row):
            return False
        outs = self.manifest.outputs_for(row.source_id, row.stable_id)
        if not any(o.status is OutputStatus.OK for o in outs) or not _pages_intact(self.repo, outs):
            return False
        self._settle_kept_online(row, acc)
        return True

    def _settle_kept_online(self, row: ItemRow, acc: _SourceAcc) -> None:
        """Settle ``row``, an image whose page is kept because reading it would be a download, as the
        online-only file it is (``_keeps_page``, ``_keeps_ocr_page``)."""
        settled = Verdict.DATALESS if row.dataless else _SETTLED_PUBLISHED
        self.manifest.set_verdict(row.source_id, row.stable_id, settled)
        if self.forced_paths and not self._recording(row.name):
            acc.alarms.append(
                f"{row.rel_path!r}: an online-only image is not downloaded for OCR; its page is kept as it "
                "was"
            )

    def _keeps_ocr_page(
        self,
        src: SourceConfig,
        arm: SourceArm,
        row: ItemRow,
        refused: ConversionResult,
        acc: _SourceAcc,
    ) -> bool:
        """True when ``row`` is an image, or a recording while the media helper is ready, whose OCR helper
        fails (``refused`` is its ``no converter`` refusal while :attr:`Publisher.ocr_down`) and whose page
        OCR made of it stands: the page is kept, nothing is published.  Without this, an unchanged image whose
        mtime moved during the outage lost its OCR text to the OCR-down stub until the helper worked again
        (B13 round 37 C1286), and a recording its transcript (B13 round 38 C1442, ruling 127: C1268 gave it
        the OCR-down words, so it is kept under the same gates but the label rule).  A recording whose media
        helper is not ready (``recordings_wait_ocr`` false) gets no OCR-down words and so is never kept here.

        Only while :meth:`Publisher.ocr_waits` holds: for an image, with no label rule on (one withholds an
        image whatever the engine does); for a recording, under a label rule too (one never withholds a
        recording; B13 round 39 C1644, C1679).  Then only with live outputs all OK (or an OCR-made unreadable
        stub: a QUARANTINED output on a QUARANTINED row, B13 round 38 C1403), intact and made by the image or
        the recording converter, and a row that still holds its canonical hash (a row a re-screen forgot is
        never kept).  A recording is kept unread in every mode: it is read only in the recording pass, under
        its own budget, and an interactive sync reads none (spec S0 rules 4 and 5; B13 round 39 C1641).  Its
        row is left waiting for that pass as ``_recording_defer`` leaves one (``DEFERRED``,
        :data:`RECORDING_WAITS`, so ``loop`` counts it with the recordings, never rule 3), so each cycle
        brings it back, and once the helper works the recording pass compares its bytes (settled, the row
        would hold its new stat over the old hash, and a recording changed in the outage would keep a stale
        transcript).  An image whose read needs a download
        keeps the page unread and is settled as ``_keeps_page`` settles it.  An image on this Mac is
        read through ``arm`` with a probe budget of its own (no download, and none of the source's
        ``max_files``: a cycle past its file cap must not cost the image its page, nor this read take a later
        one's place), its canonical hash and the suppression lists checked as ``_after_fetch`` does, and the
        page is kept only when ``classify_content`` says TOUCHED_NOT_CHANGED.  One evicted since the walk is
        never hydrated to compare: its page is kept unread, as a download case.  A drop the inbox duplicate
        rule refuses is left to that rule.  Any other fetch or hash error, or changed bytes, returns False:
        the caller publishes the OCR-down stub, whose stored reason keeps ``no converter for <suffix>``."""
        suffix = Path(row.name).suffix.lower()
        if not self.publisher.ocr_waits(refused.reason, suffix, local=True) or row.canonical_sha256 is None:
            return False
        if self._inbox_name_size_duplicate(src, row) is not None:  # the Graph arm is authoritative
            return False
        outs = self.manifest.outputs_for(row.source_id, row.stable_id)
        live = [o for o in outs if o.status is not OutputStatus.TOMBSTONE]
        if (
            not live
            or any(
                o.status is not OutputStatus.OK
                # an OCR-made unreadable stub stands as a page OCR made does (C1403)
                and not (o.status is OutputStatus.QUARANTINED and row.state is RowState.QUARANTINED)
                for o in live
            )
            or any(o.converter_id not in _OCR_KEPT_CONVERTERS for o in live)
            or not _pages_intact(self.repo, outs)
        ):
            return False
        if any(o.converter_id == RecordingConverter.converter_id for o in live):
            # read only in the recording pass, in no mode here (spec S0 rules 4, 5): kept unread and left
            # waiting for that pass as _recording_defer leaves one (never queued: this cycle's has no
            # converter), so the row comes back each cycle and the pass compares its bytes once the helper
            # works; settled, it would hold its new stat over the old hash and never be read, and pending
            # with no reason, status would send the agent to sync again all outage long (C1641)
            self.manifest.set_verdict(row.source_id, row.stable_id, Verdict.DEFERRED)
            acc.deferred_ids.add(row.stable_id)
            acc.settle(row.stable_id, Verdict.DEFERRED)
            if row.state in (RowState.LIVE, RowState.DATALESS) and row.state_reason is None:
                self.manifest.set_state(row.source_id, row.stable_id, row.state, RECORDING_WAITS)
            return True
        if read_needs_download(graph=src.kind.is_graph, dataless=row.dataless):
            self._settle_kept_online(row, acc)
            return True
        sid, stable = row.source_id, row.stable_id
        item = _item_from_row(row)
        try:
            fetched = arm.fetch(item, self.staging, ByteBudget(0, 1))
        except (BudgetExhaustedError, DatalessRefusedError):  # evicted since the walk: never hydrated for OCR
            self._settle_kept_online(row, acc)
            return True
        except AuthRequiredError:
            raise
        except Exception as exc:  # the stub says the helper fails, as without this path
            log.info("%s: %s not read while the OCR helper fails: %s", sid, row.rel_path, exc)
            return False
        try:
            try:
                h1 = canonical_hash(fetched.path, suffix=item.suffix)
            except Exception as exc:
                log.info("%s: %s not hashed while the OCR helper fails: %s", sid, row.rel_path, exc)
                return False
            listed, audited = self.suppressions.matches_content, self.audited.matches_content
            if any(listed(h) or audited(h) for h in (h1.sha256, fetched.content_sha256)):
                self._suppress_purged_content(src, row, acc)
                return True
            if classify_content(row, h1).verdict is not Verdict.TOUCHED_NOT_CHANGED:
                return False
            self.manifest.set_content(
                sid,
                stable,
                content_sha256=fetched.content_sha256,
                canonical_sha256=h1.sha256,
                canonical_method=h1.method,
                canonical_parts=h1.parts,
            )
            fresh = self.manifest.get_item(sid, stable) or row
            if self._rewrite_if_moved(src, fresh, outs, acc):
                acc.settle(stable, Verdict.TOUCHED_NOT_CHANGED)
                self.manifest.set_verdict(sid, stable, Verdict.TOUCHED_NOT_CHANGED)
            return True
        finally:
            _discard_staged(fetched, self.staging)

    def _stub_stands(self, src: SourceConfig, row: ItemRow, refused: ConversionResult) -> bool:
        """True when ``row`` has the very stub ``refused`` would publish, intact and at the path it has
        now: the row is settled as refused and nothing is published.

        An online-only file nothing converts is pending work in every pass (no byte of it is read, so its row
        never holds a content hash), and each pass published the same stub over itself."""
        outs = self.manifest.outputs_for(row.source_id, row.stable_id)
        if _same_stub(outs, row, refused) is None or not _pages_intact(self.repo, outs):
            return False
        withheld = None if self.publisher.images_readable else self._page_withheld(row)
        try:
            pages = self.publisher.plan_pages(src, row, refused, withheld=withheld)
        except SidecarPathError:
            return False
        have = [(o.output_path, o.page_sha256) for o in outs if o.status is not OutputStatus.TOMBSTONE]
        if [(p.output_path, p.page_sha256) for p in pages] != have:
            return False
        self.manifest.set_verdict(row.source_id, row.stable_id, Verdict.REFUSED)
        self._mark_ocr_down(src, row, refused)  # a page an older build gave the OCR-down words (C2039)
        return True

    def _mark_ocr_down(self, src: SourceConfig, row: ItemRow, result: ConversionResult) -> None:
        """Keep :data:`RECORDING_OCR_DOWN_META` of a recording whose refused stub this cycle plans or keeps:
        ``"1"`` when the page says the OCR helper is not working (:meth:`Publisher.ocr_waits`, the page's own
        test), ``""`` for a stub without those words (no media helper, ``[convert] recordings`` off).  Only a
        ``no converter`` refusal of a recording's suffix is marked; a row with no mark is never written
        (B13 round 41 C2039 with C2007, ruling 144)."""
        self._mark_ocr_down_for(src, row, result.reason)

    def _mark_ocr_down_for(self, src: SourceConfig, row: ItemRow, reason: str | None) -> None:
        """:meth:`_mark_ocr_down` for a refusal ``reason`` (``_rejudge_ocr_down`` has a row's, no result)."""
        suffix = Path(row.name).suffix.lower()
        if suffix not in RecordingConverter.extensions or reason != NO_CONVERTER_PREFIX + suffix:
            return
        local = not read_needs_download(graph=src.kind.is_graph, dataless=row.dataless)
        value = "1" if self.publisher.ocr_waits(reason, suffix, local=local) else ""
        key = f"{RECORDING_OCR_DOWN_META}{row.source_id}:{row.stable_id}"
        stored = self.manifest.get_meta(key)
        if stored != value and (stored is not None or value):
            self.manifest.set_meta(key, value)

    def _stub_unchanged(
        self, src: SourceConfig, row: ItemRow, outs: Sequence[OutputRow], result: ConversionResult
    ) -> bool:
        """True when ``result`` refuses ``row`` as its live refused stub already says, word for word but for
        the page's ``options_hash:`` (B13 round 8 J28). A [policy] edit changes every guarded converter's
        options hash (``label_policy`` in its options), so a rule change that leaves a labelled file refused
        for the same reason republished its stub over a one-line diff, while an unchanged page kept its old
        hash. ``_stub_stands``' comparison, loosened on that line only."""
        live = [o for o in outs if o.status is not OutputStatus.TOMBSTONE]
        if (
            result.status is not ConversionStatus.REFUSED
            or row.state is not RowState.REFUSED
            or row.state_reason != _one_line(result.reason or "", 200)
            or len(live) != 1
            or live[0].status is not OutputStatus.REFUSED
        ):
            return False
        try:
            pages = self.publisher.plan_pages(src, row, result)
        except SidecarPathError:
            return False
        if [p.output_path for p in pages] != [live[0].output_path]:
            return False
        try:
            have = (self.repo / live[0].output_path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        return _without_options_hash(pages[0].text) == _without_options_hash(have)

    def _converting(self) -> Registry:
        """The registry the next file is converted with. Once the cycle reads nothing more with its engine
        (``_ocr_over``: its OCR time is used, or the helper stopped working) it is the one without an engine
        (``Registry.without_ocr``): a document on this Mac that converts without OCR does not wait for the
        next cycle as an image does, and does not hold this one for its own share of helper time. It gets
        the page, the version and the action key of a Mac without an engine, which is how a later re-read
        can tell OCR has not read it. (A Graph document is not converted then: ``_ocr_waits``.)"""
        plain = self.registry.without_ocr
        if self._in_recording_pass or self._whole_registry:  # recordings have time of their own
            return self.registry
        return plain if plain is not None and self._ocr_over() else self.registry

    def _process(
        self, src: SourceConfig, arm: SourceArm, row: ItemRow, budget: ByteBudget, acc: _SourceAcc
    ) -> None:
        sid, stable = row.source_id, row.stable_id
        recording = self._recording(row.name)
        if row.state_reason == HYDRATION_REFUSED and not recording:
            self.manifest.set_state(sid, stable, row.state, None)  # re-decided below: only a new refusal
        refused = self._no_converter(src, row)
        if refused is not None:  # no bytes are needed to refuse a type: never download it
            # an image (or a recording, C1442) whose OCR helper fails keeps the page OCR made of its unchanged
            # bytes (C1286)
            if (
                not self._keeps_ocr_page(src, arm, row, refused, acc)
                and not self._keeps_page(row, acc)
                and not self._stub_stands(src, row, refused)
            ):
                self._publish(src, row, refused, acc, unread=True)
            return
        screening = self.publisher.policy_refusal(row)
        if screening is not None:  # an excluded item label: never download it (C15 section 9 item 27)
            self._publish(
                src, row, self._stub(row, ConversionStatus.REFUSED, screening.reason), acc, unread=True
            )
            return
        duplicate = self._inbox_name_size_duplicate(src, row)
        if duplicate is not None:  # the Graph arm is authoritative: never read the drop's bytes
            stub = ConversionResult(
                status=ConversionStatus.REFUSED,
                converter_id="",
                converter_version="",
                options_hash="",
                action_key="",
                content_sha256=row.content_sha256 or "",
                canonical_sha256=row.canonical_sha256 or "",
                units=(),
                reason=duplicate,
            )
            log.info("%s: %s refused: %s", sid, row.rel_path, duplicate)
            self._publish(src, row, stub, acc, quarantine_reason=duplicate)
            return
        if recording and self._empty_recording(src, arm, row, acc):  # zero bytes: `empty`, never waiting
            return
        if recording:  # read in the recording pass, never in a source's queue (spec S0 rule 4)
            self._recording_defer(src, row, acc)
            return
        if self._converter_waits(row, acc):  # nothing reads its bytes yet: never download them (U3)
            return
        if not budget.can_afford(_download_cost(src, row)):
            self._defer(src, row, budget, acc)
            return
        if self._ocr_waits(src, row):  # it waits for OCR, not for a download: the next sync reads it
            self._tally["ocr_deferred"] += 1
            self._defer(src, row, budget, acc, online_only=False)
            return
        try:
            fetched = arm.fetch(_item_from_row(row), self.staging, budget)
        except BudgetExhaustedError:
            self._defer(src, row, budget, acc, online_only=True)  # the pre-check passed: bytes refused it
            return
        except DatalessRefusedError as exc:
            if self._msg_withheld(row):  # a .msg under a label rule: withheld by its name, not left as it was
                withheld = self._no_converter(src, dataclasses.replace(row, dataless=True))
                if withheld is not None and not self._stub_stands(src, row, withheld):
                    self._publish(src, row, withheld, acc, unread=True)
                if withheld is not None:
                    return
            self.manifest.set_verdict(sid, stable, Verdict.DEFERRED)
            acc.settle(
                stable, Verdict.DEFERRED
            )  # a new file reads deferred=1, not created=1 (B13 round 12 N50)
            if row.state in (RowState.LIVE, RowState.DATALESS):  # never over a quarantine's own reason
                self.manifest.set_state(sid, stable, row.state, HYDRATION_REFUSED)
            acc.deferred_ids.add(stable)
            acc.deferred_online_ids.add(stable)
            acc.alarms.append(f"{row.rel_path!r}: hydration refused by the OS ({exc}); deferred")
            return
        except AuthRequiredError:
            raise
        except FileNotFoundError:
            self.manifest.set_verdict(sid, stable, Verdict.ERROR)
            acc.settle(stable, Verdict.ERROR)
            log.info("%s: %s vanished before it could be read; re-classified next cycle", sid, row.rel_path)
            return
        except Exception as exc:  # per-item failure: a row, never a crash of the source
            self.manifest.set_verdict(sid, stable, Verdict.ERROR)
            acc.settle(stable, Verdict.ERROR)
            acc.unopened_ids.add(stable)
            acc.errors.append(_one_line(f"{row.rel_path!r}: {type(exc).__name__}: {exc}"))
            # the name quoted (%r), so a ": " inside it (a mail subject) is never read as a field break by
            # the report's cut, and a newline in a local name is escaped (B13 round 49 ruling 232, C3634)
            log.warning("%s: fetch of %r failed: %s", sid, row.rel_path, exc)
            return
        try:
            self._after_fetch(src, row, fetched, acc)
        finally:
            _discard_staged(fetched, self.staging)

    @staticmethod
    def _stub(row: ItemRow, status: ConversionStatus, reason: str) -> ConversionResult:
        """A converter-less result (no bytes read) carrying ``reason``."""
        return ConversionResult(
            status=status,
            converter_id="",
            converter_version="",
            options_hash="",
            action_key="",
            content_sha256=row.content_sha256 or "",
            canonical_sha256=row.canonical_sha256 or "",
            units=(),
            reason=reason,
        )

    def _defer(
        self,
        src: SourceConfig,
        row: ItemRow,
        budget: ByteBudget,
        acc: _SourceAcc,
        *,
        online_only: bool | None = None,
    ) -> None:
        """Leave ``row`` for a later run. It is online-only when reading it needs a download (the budget's
        byte side refused it); otherwise the file side (``max_files``) did. ``online_only`` None: decided here
        from the row; a fetch that raised BudgetExhaustedError after the pre-check passed (a file the manifest
        saw local that materialise found dataless) passes True."""
        self.manifest.set_verdict(row.source_id, row.stable_id, Verdict.DEFERRED)
        acc.deferred_ids.add(row.stable_id)
        acc.settle(row.stable_id, Verdict.DEFERRED)
        cost = _download_cost(src, row)
        if online_only is None:
            online_only = cost > 0 and budget.used + cost > budget.max_bytes
        if online_only:
            acc.deferred_online_ids.add(row.stable_id)
        size = max(row.size or 0, 0)
        cap = self.budget_bytes if self.budget_bytes is not None else src.max_materialise_bytes
        if online_only and size > cap:
            acc.alarms.append(
                f"{row.rel_path!r}: online-only, {size} bytes exceeds the per-cycle budget ({cap}); raise "
                f"max_materialise_bytes or run `{skill.AGENTSYNC_BIN} materialise --budget BYTES PATH`"
            )

    def _after_fetch(
        self,
        src: SourceConfig,
        row: ItemRow,
        fetched: FetchResult,
        acc: _SourceAcc,
        *,
        reread: bool = False,
        h1: CanonicalHash | None = None,
        retry: bool = False,
    ) -> ConversionResult | None:
        """H1, convert, H2, publish for one fetched file.  Returns the conversion its pages now stand for;
        None when none took the place of what they stood for before.

        ``reread``: the file is read again for what its converter has gained (``_reread_source``), so bytes
        that are the ones its pages were made from are converted all the same.  Such a re-read never costs
        the file its page: a conversion that fails leaves the page as it is, and one that gives the page or
        the stub it already has leaves it untouched and only moves its action key.  The same holds for a
        ``no converter`` stub, which was made without reading a byte: a failed read of the file leaves the
        stub, where it would otherwise become a failed conversion nothing reads again.

        ``h1``: the canonical hash of the staged bytes, when the caller has it (the recording pass).

        ``retry``: the bytes are the ones a failed conversion's stub was made from, converted again
        (:meth:`_retries`; B13 round 17 U3): the early cutoff would settle the stub as it is."""
        sid, stable = row.source_id, row.stable_id
        if h1 is None:
            h1 = canonical_hash(fetched.path, suffix=_item_from_row(row).suffix)
        # The raw-bytes hash too: a purge recorded the H1 of its day, and a suffix whose H1 method has since
        # changed (B13 round 4 Q76: .potx, .vsdx and .vsdm were bytes@1) must stay suppressed. The audit
        # trail's hashes too, though the list lost them (B13 round 30 C401).
        listed, audited = self.suppressions.matches_content, self.audited.matches_content
        if any(listed(h) or audited(h) for h in (h1.sha256, fetched.content_sha256)):
            self._suppress_purged_content(src, row, acc)
            return None
        c2 = classify_content(row, h1)
        if c2.changed_parts:
            log.info("%s/%s changed parts: %s", sid, row.rel_path, ", ".join(c2.changed_parts))
        self.manifest.set_content(
            sid,
            stable,
            content_sha256=fetched.content_sha256,
            canonical_sha256=h1.sha256,
            canonical_method=h1.method,
            canonical_parts=h1.parts,
        )
        fresh = self.manifest.get_item(sid, stable) or row
        outs = self.manifest.outputs_for(sid, stable)
        # The stub of a page with no room for its sidecar is never the last word on the bytes: its cause is
        # the path, so every read plans the item again at the path it has now.
        intact = _pages_intact(self.repo, outs) and not _stubbed_for_path(fresh)
        same = (
            c2.verdict is Verdict.TOUCHED_NOT_CHANGED
            and intact
            and not self._relabelled(fresh, fetched)
            and not _container_moved(fresh, fetched)
        )
        if same and not reread and not retry and not self._reads_anyway(fresh):
            retried = self._retries(src, fresh, h1.sha256, acc)
            if retried is None:  # its converter still cannot start: the error and its stub stay as they are
                return None
            if retried:
                result = self._after_fetch(src, row, fetched, acc, retry=True, h1=h1)
                self._retried(src.id, stable)
                return result
            result = None
            if self._outdated_in_queue(src, fresh):
                # The same bytes, and pages from before something their converter has: read again here.
                started = _reread_clock()
                self._reread_n += 1
                result = self._after_fetch(src, row, fetched, acc, reread=True)
                self._reread_s += _reread_clock() - started
                self._reread_note(sid, stable, result is not None and not self._lacks(row.name, result))
                self._save_reread(sid)
                now = self.manifest.get_item(sid, stable)
                if now is None or now.last_verdict is not row.last_verdict:
                    return result  # published, or its pages came out the same: the row is settled
                fresh, outs = now, self.manifest.outputs_for(sid, stable)  # kept as it was: settle it below
            if self._rewrite_if_moved(src, fresh, outs, acc):
                acc.settle(stable, Verdict.TOUCHED_NOT_CHANGED)
                self.manifest.set_verdict(sid, stable, Verdict.TOUCHED_NOT_CHANGED)
            return result
        if not reread:
            self._reread_forget(src, stable)  # new bytes: what a re-read of the old ones did is void
        if not reread and not retry:
            self._retry_forget(sid, stable)  # and so is what a retry of them did
        # The bytes its pages were made from, converted once more; but a stub made while its converter could
        # not start was made from no byte read, so its first conversion is a first read, in N, as the queue
        # path counts it (B13 round 18 V61)
        again = reread and same and not _unavailable_stub(fresh)
        # A re-screen (B13 round 5 F35): a [policy] or secret-rule change forgot the hashes of a file whose
        # pages were made from its bytes (``mark_for_rescreen``, ``mark_quarantined_rescreen``), so it is
        # converted again. Only a page made from read bytes counts: an online-only placeholder's and a
        # tombstone's were made with no byte read, and a re-read is counted apart. A no-converter stub counts
        # when its pages were made from its bytes (a binary .msg read, then withheld by a label rule) or when
        # a label rule withheld it by its name and a rule change queued it (``mark_for_rescreen``'s withheld
        # arm), in this sync or an earlier one: it is converted for that change, so the sync line names it
        # (B13 round 20 X34, round 21 Y73)
        # A page made with no byte read (a ``no converter`` stub, still REFUSED or a recording a replan set
        # waiting) counts only through the persisted re-screen queue (B13 round 43 C2407, ruling 165): its
        # hash was never there to forget, so a materialised waiting recording is no re-screen.
        rescreen = (
            not reread
            and row.content_sha256 is None
            and (not (_no_converter_stub(row) or _no_byte_page(outs)) or self._rescreened_stub(row, outs))
            and any(o.status not in (OutputStatus.SKIPPED_DATALESS, OutputStatus.TOMBSTONE) for o in outs)
        )
        # ...or bytes never read before, behind a stub made from the name: the stub is what there is to keep
        keeps = again or (reread and intact and (_no_converter_stub(fresh) or _unavailable_stub(fresh)))
        registry = self._converting()
        result = convert_file(
            fetched.path,
            name=row.name,
            content_sha256=fetched.content_sha256,
            canonical_sha256=h1.sha256,
            registry=registry,
            cache=self.cache,
        )
        if self._in_recording_pass and self._helper_failed(row.name, result):
            raise _HelperDown
        self._rescreen_stub_done(sid, stable)  # converted: a rule change's queue holds it no more (Y73)
        reader = self._reader_key_done(sid, stable) and rescreen  # the label reader's re-screen (C518)
        # the run that last converted this file from these bytes, asked before this one is recorded (the
        # run record): a copy of a file another run converted is no file converted again; nor is a mail the
        # label reader's re-screen converted, which keeps its action key (B13 round 31 C517, C544)
        prior = None if reader else self._converted_before(outs, result.action_key)
        if result.action_key and result.status in (ConversionStatus.OK, ConversionStatus.UNREADABLE):
            # every keyed result still recorded (C1821); a serve counted from from_cache (B13 round 48 C3450)
            self._tally["cache_recorded"] += 1
            stored = self._stored_conversion(row.name, fetched.path, result)
            self._tally["cache_served"] += self.manifest.record_cache(
                result.action_key,
                converter_id=result.converter_id,
                converter_version=result.converter_version,
                options_hash=result.options_hash,
                canonical_sha256=result.canonical_sha256,
                status=result.status.value,
                unit_count=len(result.units),
                size=sum(len(u.body.encode("utf-8")) for u in result.units),
                run_id=self.run_id,
                served=result.from_cache and result.action_key not in self._cache_stored,
                stored=stored,
            )
            if stored:
                self._cache_stored.add(result.action_key)
        lacks = self._lacks(row.name, result)
        self._tally_ocr(result, lacks=lacks, plain=registry is not self.registry)
        if not reread and lacks:
            # Converted without something its converter has (past the OCR time, or the engine failed on
            # it): the source has a file to read again, so a later cycle looks.
            self._reread_reopen(src)
        duplicate = self._inbox_duplicate(src, h1.sha256)
        if duplicate is not None:
            result = dataclasses.replace(result, status=ConversionStatus.REFUSED, units=(), reason=duplicate)
        if self.ocr is not None and self.ocr.down and _OCR_DOWN not in acc.alarms:
            acc.alarms.append(_OCR_DOWN)
        if keeps and result.status is ConversionStatus.FAILED:
            # A re-read that fails keeps the page: nothing is published and no verdict moves.
            self._reread_kept += 1
            return None
        stub = _same_stub(outs, fresh, result) if keeps else None
        if stub is not None:  # the stub it has says what this conversion says
            self._move_key(sid, stable, outs, result.action_key, stub, made_by=result)
            return result
        if (
            not again
            and result.status is ConversionStatus.FAILED
            and result.converter_version == _UNAVAILABLE
        ):
            # its converter could not start, so nothing read the bytes: no conversion to count in N or F,
            # but a file the sync line names apart; its error, stub and QUARANTINE row are as before, and the
            # first cycle its converter starts in counts its conversion (B13 round 18 V13); once a cycle, as
            # _converter_waits counts it (B13 round 19 W2)
            self._waiting_ids.add((sid, stable))
            acc.converter_waiting += 1
            self._tally["converter_waiting"] += 1
        elif not again:
            acc.converted += 1
            if reread:  # a no-converter stub's first read (or new bytes): in N and in R alike
                self._reread_first += 1
            if result.status is ConversionStatus.UNREADABLE:
                acc.unreadable += 1
            elif result.status is ConversionStatus.OK:
                self._converted_ok.add((sid, stable))
            elif result.status is ConversionStatus.FAILED:
                acc.conversion_failed += 1
            # still in N: S counts re-screens of it (G35). An inbox duplicate is quarantined, as its row, its
            # source line and STATE.md say, so it is not in R (B13 round 7 H49)
            elif result.status is ConversionStatus.REFUSED and duplicate is None:
                acc.refused += 1
                # of R, a stub that says a label rule withheld it, by the page's own test (B13 round 10 L33)
                if self.publisher.withheld(result.reason, Path(row.name).suffix.lower()):
                    acc.withheld_read += 1
                elif (result.reason or "").startswith(_LABEL_UNREADABLE_HEAD):
                    # a label rule's refusal of a label it cannot read (a mail's unparseable header, a
                    # damaged PDF's info under refuse_unlabelled): its own clause, never in K, whose stubs
                    # say "withheld by label rule" (B13 round 30 C326)
                    acc.label_unreadable += 1
            self._tally_converted(result, prior)
            if rescreen:
                self._tally["rescreened"] += 1
                if reader:
                    self._tally["rescreened_reader"] += 1
        if rescreen and intact and duplicate is None and self._stub_unchanged(src, fresh, outs, result):
            # A re-screened refusal that gives the stub it has (B13 round 8 J28): settled as the H2 cutoff
            # settles a page, but its rows keep their old options_hash (``made_by`` takes the converter, not
            # the options), where an unchanged page's rows take the new one (B13 round 41 C2021; B13 round 42
            # C2248). Either page keeps the ``options_hash:`` line it shows.
            self._tally["rescreened_unchanged"] += 1
            self._move_key(sid, stable, outs, result.action_key, OutputStatus.REFUSED, made_by=result)
            if self._rewrite_if_moved(src, fresh, outs, acc):
                acc.settle(stable, Verdict.REFUSED)
                self.manifest.set_verdict(sid, stable, Verdict.REFUSED)
            return result
        c3 = classify_output(outs, result) if intact else Verdict.CHANGED
        if c3 is Verdict.OUTPUT_UNCHANGED:  # H2 early cutoff: bodies identical, the pages stay as they are
            if rescreen:  # a re-screen is never a re-read, so never `again` (G58)
                self._tally["rescreened_unchanged"] += 1
            self._move_key(sid, stable, outs, result.action_key, OutputStatus.OK, options=result.options_hash)
            if self._rewrite_if_moved(src, fresh, outs, acc):
                acc.settle(stable, Verdict.OUTPUT_UNCHANGED)
                self.manifest.set_verdict(sid, stable, Verdict.OUTPUT_UNCHANGED)
            return result
        acc.settle(stable, Verdict.CHANGED)
        self._publish(src, fresh, result, acc, quarantine_reason=None if duplicate is None else result.reason)
        return result

    def _relabelled(self, row: ItemRow, fetched: FetchResult) -> bool:
        """True when, under a label rule, the label screen decides the staged bytes otherwise than ``row``'s
        pages stand for: refused by a label where they are a page, a page where they are a label refusal, or
        refused for another label (B13 round 5 F72).  H1 leaves a file's label parts out (canonical
        VOLATILE_PARTS), so a save that only relabels it is TOUCHED_NOT_CHANGED, which publishes nothing:
        an exclusion it gained left its page up.  Such bytes are converted, where the screen runs.  H1 stays
        as it is (a purge keys on it, and a relabelled copy of purged content must stay purged)."""
        policy = self.registry.policy
        if not policy.labels_active or not row.name.lower().endswith(_LABEL_CAPABLE):
            return False
        try:
            screening = content_policy.screen_file(fetched.path, name=row.name, policy=policy)
        except OSError:
            return False  # the conversion would fail on it the same way
        refused = (
            _one_line(screening.reason, 200)
            if screening is not None and screening.status is content_policy.ScreenStatus.REFUSED
            else None
        )
        stands = row.state_reason if row.state is RowState.REFUSED else None
        return refused != (stands if content_policy.is_refusal_reason(stands) else None)

    def _reads_anyway(self, row: ItemRow) -> bool:
        """True when the recording pass converts ``row`` from the bytes its stored hash names all the same:
        the hash may be one a read stored without publishing (a recording that waits, one given up (O13), a
        ``no converter`` stub the stub path read in part), and ``materialise PATH`` reads what it names."""
        return self._in_recording_pass and (
            bool(self.forced_paths)
            or row.state_reason in (RECORDING_WAITS, *_RECORDING_STOPPED_REASONS)
            or _no_converter_stub(row)
        )

    def _rescreened_stub(self, row: ItemRow, outs: Sequence[OutputRow]) -> bool:
        """Whether the no-converter stub of ``row``, its hashes forgotten, is converted for a rule change
        (B13 round 20 X34): its pages were made from read bytes (a converter's id, not ``NO_CONVERTER_ID``),
        or it is a stub a label rule withheld by its name with no byte read, which a [policy] change queued
        (``_RESCREEN_STUBS_META``), in this sync or in an earlier one that did not convert it: out of time,
        or a .msg left online-only (B13 round 21 Y73). Not by ``_RESCREEN_META``, which stays set while any
        label-capable file is still pending, for many syncs: an image stubbed while OCR was missing and later
        edited would count as a re-screen then. A stub of a file no converter claims is not one either."""
        if any(o.converter_id != NO_CONVERTER_ID for o in outs if o.status is not OutputStatus.TOMBSTONE):
            return True
        withheld = {NO_CONVERTER_PREFIX + s.lower() for s in label_withheld_suffixes()}
        return row.state_reason in withheld and row.stable_id in self._rescreen_stubs_load().get(
            row.source_id, ()
        )

    def _rescreen_stubs_load(self) -> dict[str, set[str]]:
        """The ``_RESCREEN_STUBS_META`` record, read once a cycle; a value it cannot read counts as none. A
        stub that waits no more is dropped: its row gone, no withheld stub now, or no verdict that is still
        work (converted, or settled with no read under a rule still on), or its source removed."""
        if self._rescreen_stubs is None:
            stored: dict[str, set[str]] = {}
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                for sid, ids in json.loads(self.manifest.get_meta(_RESCREEN_STUBS_META) or "{}").items():
                    stored[str(sid)] = {str(stable) for stable in ids}
            withheld = {NO_CONVERTER_PREFIX + s.lower() for s in label_withheld_suffixes()}
            waiting = _NEW_BYTES | {Verdict.DEFERRED, Verdict.ERROR}
            sources = {s.id for s in self.config.sources}
            kept = {
                sid: live
                for sid, ids in stored.items()
                if sid in sources
                and (
                    live := {
                        stable
                        for stable in ids
                        if (row := self.manifest.get_item(sid, stable)) is not None
                        and row.state is RowState.REFUSED
                        and row.state_reason in withheld
                        and row.last_verdict in waiting
                    }
                )
            }
            self._rescreen_stubs = kept
            self._rescreen_stubs_moved = kept != stored
            self._rescreen_stubs_save()
        return self._rescreen_stubs

    def _rescreen_stub_done(self, source_id: str, stable: str) -> None:
        """``stable`` was converted: it leaves the record, stored after its source's pass."""
        ids = self._rescreen_stubs_load().get(source_id)
        if ids is not None and stable in ids:
            ids.discard(stable)
            if not ids:
                del self._rescreen_stubs_load()[source_id]
            self._rescreen_stubs_moved = True

    def _reader_keys_load(self) -> dict[str, set[str]]:
        """The ``_RESCREEN_READER_META`` record, read once a cycle; a value it cannot read counts as none. A
        row that waits no more is dropped: gone, its source removed, or its hash known again (converted,
        or new bytes read)."""
        if self._reader_keys is None:
            stored: dict[str, set[str]] = {}
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                for sid, ids in json.loads(self.manifest.get_meta(_RESCREEN_READER_META) or "{}").items():
                    stored[str(sid)] = {str(stable) for stable in ids}
            sources = {s.id for s in self.config.sources}
            kept = {
                sid: live
                for sid, ids in stored.items()
                if sid in sources
                and (
                    live := {
                        stable
                        for stable in ids
                        if (row := self.manifest.get_item(sid, stable)) is not None
                        and row.content_sha256 is None
                    }
                )
            }
            self._reader_keys = kept
            self._reader_keys_moved = kept != stored
            self._reader_keys_save()
        return self._reader_keys

    def _reader_key_done(self, source_id: str, stable: str) -> bool:
        """``stable`` was converted: whether the label reader's re-screen marked it; it leaves the record."""
        ids = self._reader_keys_load().get(source_id)
        if ids is None or stable not in ids:
            return False
        ids.discard(stable)
        if not ids:
            del self._reader_keys_load()[source_id]
        self._reader_keys_moved = True
        return True

    def _reader_keys_save(self) -> None:
        """Store the record when a row left it or joined it this cycle; one write a source, not a file."""
        if self._reader_keys is None or not self._reader_keys_moved:
            return
        value = json.dumps(
            {sid: sorted(ids) for sid, ids in sorted(self._reader_keys.items())}, separators=(",", ":")
        )
        self.manifest.set_meta(_RESCREEN_READER_META, value)
        self._reader_keys_moved = False

    def _rescreen_stubs_save(self) -> None:
        """Store the record when a stub left it or joined it this cycle; one write a source, not a file."""
        if self._rescreen_stubs is None or not self._rescreen_stubs_moved:
            return
        value = json.dumps(
            {sid: sorted(ids) for sid, ids in sorted(self._rescreen_stubs.items())}, separators=(",", ":")
        )
        self.manifest.set_meta(_RESCREEN_STUBS_META, value)
        self._rescreen_stubs_moved = False

    def _retries(self, src: SourceConfig, row: ItemRow, h1: str, acc: _SourceAcc) -> bool | None:
        """Whether the early cutoff converts ``row`` again from the bytes its stub was made from: the stub of
        a failed conversion, which said "retried next cycle" while the cutoff settled it for good (B13 round
        17 U3). One whose converter could not start is converted once the converter starts, uncounted, and is
        None while it still cannot: its verdict stays ERROR, so the next cycle asks again, and the run reports
        its error line again. Any other one is converted in up to ``_CONVERT_RETRIES`` later cycles per
        bytes (``_RETRY_META``), and a stub whose reason holds a staging or home path, which an older build
        wrote (``_stub_with_a_path``), once more past them, recorded as ``_CONVERT_RETRIES + 1`` so it never
        repeats, whatever the new reason says (B13 round 29 C181: the retries of a stub the older build
        settled were used up, so I39's re-read never reached it)."""
        reason = row.state_reason or ""
        if row.state is not RowState.QUARANTINED or not reason.startswith(CONVERSION_FAILED):
            return False
        if reason.startswith(CONVERTER_UNAVAILABLE):
            return None if self._converter_waits(row, acc) else self.registry.for_name(row.name) is not None
        tries = self._retry_load(src.id)
        held = tries.get(row.stable_id)
        done = held[1] if held is not None and held[0] == h1 else 0
        if done > _CONVERT_RETRIES or (done == _CONVERT_RETRIES and not self._names_a_path(reason)):
            return False
        if done == _CONVERT_RETRIES:  # the one-shot re-read: the sync's note says it (C362)
            self._path_reread.add((src.id, row.stable_id))
        tries[row.stable_id] = (h1, done + 1)
        self._retry_save(src.id)
        return True

    def _queue_path_stubs(self) -> None:
        """Once per manifest (meta ``_PATH_REREAD_META``): give each failed conversion's stub whose reason
        names a path (``_names_a_path``) the ERROR verdict again, so the cycle fetches it and ``_retries``
        converts it once more (B13 round 29 C181). Not one whose converter could not start, which waits for
        it, nor a local online-only one, which waits for new bytes, as ``retry_settled_failure_rows``."""
        if self.manifest.get_meta(_PATH_REREAD_META) is not None:
            return
        moved = 0
        for src in self.config.sources:
            for row in self.manifest.iter_items(src.id, states=(RowState.QUARANTINED,)):
                reason = row.state_reason or ""
                if (
                    not row.is_dir
                    and not row.dataless
                    and row.last_verdict is not Verdict.ERROR
                    and reason.startswith(CONVERSION_FAILED)
                    and not reason.startswith(CONVERTER_UNAVAILABLE)
                    and self._names_a_path(reason)
                ):
                    self.manifest.set_verdict(src.id, row.stable_id, Verdict.ERROR)
                    self._path_queued.add((src.id, row.stable_id))
                    moved += 1
        self.manifest.set_meta(_PATH_REREAD_META, "1")
        if moved:  # a count, never a name
            log.info(
                "%d failed conversion(s) whose reason an older build wrote a path into are read again", moved
            )

    def _names_a_path(self, reason: str) -> bool:
        """``_stub_with_a_path``, or a reason the manifest cut inside this Mac's staging folder: a long
        ``state_dir`` outside the home folder puts the cut before ``/staging/`` (B13 round 29 C181), in any of
        its spellings (B13 round 31 C547), and a reason that ends cut down to ``_cut_floor`` (B13 round 32
        C660)."""
        if convert_common._stub_with_a_path(reason):
            return True
        cut = reason.endswith("…")
        text = reason.removesuffix("…")
        return any(
            root in text
            or any(text.endswith(root[:n]) for n in range(self._cut_floor(root) if cut else 12, len(root)))
            for root in self._staging_roots()
        )

    def _cut_floor(self, root: str) -> int:
        """The shortest cut tail of the staging folder spelling ``root`` that a reason ending cut (``…``) is
        read by (``_names_a_path``, ``_cut_in_staging``): for a root under the home folder, one character past
        the home folder's parent (``/Users/a``), so a reason an older build cut inside the login keeps no
        letter of it; else, or with no home folder to read, 12, the floor before (B13 round 32 C660). Never
        above 12: a tail the old floor read is still read."""
        try:
            home = Path.home()
        except (RuntimeError, KeyError, OSError):  # no HOME and no password entry, as in _homeless
            return 12
        for spelling in convert_common.spellings(home):
            for form in dict.fromkeys((spelling, " ".join(spelling.split()))):
                if len(form) > 1 and root.startswith(form + "/"):
                    return min(12, len(form.rpartition("/")[0]) + 2)
        return 12

    def _staging_roots(self) -> list[str]:
        """This Mac's staging folder, each ``spellings`` form with a ``/`` after it, longest first, and
        each again with its whitespace flattened as a stored reason flattens it (``_one_line``): a reason
        holds the escaped spelling ``OSError`` prints, cut or whole (B13 round 31 C547)."""
        roots: list[str] = []
        for spelling in convert_common.spellings(self.staging):
            for root in (spelling + "/", " ".join(spelling.split()) + "/"):
                if root not in roots:
                    roots.append(root)
        return sorted(roots, key=len, reverse=True)

    def _converter_waits(self, row: ItemRow, acc: _SourceAcc) -> bool:
        """True when ``row`` is the stub of a conversion whose converter could not start and still cannot in
        this cycle (B13 round 17 U3): its verdict stays ERROR, so a later cycle asks again, and the run
        reports its error line again; its stub and QUARANTINE row stay as they are, and nothing is fetched,
        since nothing would read the bytes. New bytes behind it are read once the converter starts.

        Every cycle in which the converter still cannot start counts the file in ``converter_waiting``, once
        a cycle, as the first one did, so the sync line's waiting clause stays beside the error line (B13
        round 19 W2, W32, W42). The error line names why the converter cannot start in this cycle, not the
        stored reason of the cycle that first failed, which the stub and QUARANTINE row keep (W51)."""
        reason = row.state_reason or ""
        if row.state is not RowState.QUARANTINED or not reason.startswith(CONVERTER_UNAVAILABLE):
            return False
        conv = self.registry.for_name(row.name)
        if conv is None or self._runs(conv):
            return False
        why = self._cannot_run_why.get(id(conv))
        now = f"{CONVERTER_UNAVAILABLE}: {convert_reason(why)}" if why is not None else reason
        self.manifest.set_verdict(row.source_id, row.stable_id, Verdict.ERROR)
        acc.settle(row.stable_id, Verdict.ERROR)
        key = (row.source_id, row.stable_id)
        if key not in self._waiting_ids:
            self._waiting_ids.add(key)
            acc.errors.append(_one_line(f"{row.rel_path!r}: {now}"))
            acc.converter_waiting += 1
            self._tally["converter_waiting"] += 1
        return True

    def _retried(self, source_id: str, stable: str) -> None:
        """A file converted again by :meth:`_retries` that is no failed conversion's stub any more leaves the
        source's ``_RETRY_META`` record."""
        now = self.manifest.get_item(source_id, stable)
        failed = now is not None and (now.state_reason or "").startswith(CONVERSION_FAILED)
        tries = self._retry_load(source_id)
        if not failed and stable in tries:
            del tries[stable]
            self._retry_save(source_id)

    def _retry_forget(self, source_id: str, stable: str) -> None:
        """New bytes: the source's ``_RETRY_META`` record (read once a cycle) forgets what the retries of the
        old ones did."""
        tries = self._retry_load(source_id)
        if stable in tries:
            del tries[stable]
            self._retry_save(source_id)

    def _retry_load(self, source_id: str) -> dict[str, tuple[str, int]]:
        """The source's ``_RETRY_META`` record, read once a cycle; a value it cannot read counts as none."""
        if source_id not in self._convert_retries:
            tries: dict[str, tuple[str, int]] = {}
            with contextlib.suppress(ValueError, TypeError):
                for stable, (sha, n) in json.loads(
                    self.manifest.get_meta(_RETRY_META + source_id) or "{}"
                ).items():
                    if isinstance(sha, str) and isinstance(n, int):
                        tries[str(stable)] = (sha, n)
            # An entry whose file is no failed conversion's stub any more (deleted upstream and removed,
            # purged, forgotten) is never read again: dropped, by the test _retries and _retried use. Not by
            # liveness: every file the record holds is a quarantined stub, so that would drop the count it
            # bounds (B13 round 18 V63).
            kept = {
                stable: held
                for stable, held in tries.items()
                if (row := self.manifest.get_item(source_id, stable)) is not None
                and row.state is RowState.QUARANTINED
                and (row.state_reason or "").startswith(CONVERSION_FAILED)
            }
            self._convert_retries[source_id] = kept
            if len(kept) < len(tries):
                self._retry_save(source_id)
        return self._convert_retries[source_id]

    def _retry_save(self, source_id: str) -> None:
        tries = self._convert_retries[source_id]
        value = json.dumps({k: [sha, n] for k, (sha, n) in sorted(tries.items())}, separators=(",", ":"))
        self.manifest.set_meta(_RETRY_META + source_id, value)

    def _move_key(
        self,
        sid: str,
        stable: str,
        outs: Sequence[OutputRow],
        key: str,
        status: OutputStatus,
        *,
        made_by: ConversionResult | None = None,
        options: str | None = None,
    ) -> None:
        """Give ``key`` to the item's output rows of ``status``, which stay as they are otherwise: the
        conversion under that key gave the pages they already describe.  ``made_by``: a stub's conversion,
        which leaves no cache row to say which converter gave it, so its rows take that converter as well
        (B13 round 4 Q78: a ``no converter`` stub msg-mime gives a binary .msg is then not read again).
        ``options``: the conversion's options hash, which the rows take too (the H2 cutoff), so a page that
        came out the same under new options is not read again for them once its cache row is gone (B13 round
        41 C2021); the page keeps the ``options_hash:`` it shows."""

        def keyed(o: OutputRow) -> OutputRow:
            if made_by is None:
                return dataclasses.replace(o, action_key=key, options_hash=options or o.options_hash)
            made = (made_by.converter_id, made_by.converter_version)
            return dataclasses.replace(o, action_key=key, converter_id=made[0], converter_version=made[1])

        moved = [keyed(o) if o.status is status else o for o in outs]
        if moved != list(outs):
            self.manifest.replace_outputs(sid, stable, moved)

    def _suppress_purged_content(self, src: SourceConfig, row: ItemRow, acc: _SourceAcc) -> None:
        """The fetched bytes are content purged for erasure/DLP/label reasons (a copy, or a re-upload under
        a new id): never publish it.  The item's pages leave the tree, its manifest row is forgotten and its
        id joins the suppression list, so later scans drop it before any fetch."""
        for out in self.manifest.outputs_for(row.source_id, row.stable_id):
            if self.publisher.remove_output_page(out.output_path):
                self.changes.append(
                    MirrorChange(ChangeOp.DELETED, out.output_path, row.source_id, row.stable_id)
                )
        self.manifest.forget_item(row.source_id, row.stable_id)
        governance.suppress_items(self.config.state_paths.root, [(row.source_id, row.stable_id)])
        self.suppressions = governance.load_suppressions(self.config.state_paths.root)
        acc.alarms.append(f"an item matched purged content and was suppressed (never published): {src.id}")
        log.warning("%s: fetched content matches a purged item; suppressed", src.id)

    def _duplicate_reason(self, other: ItemRow) -> str:
        """``duplicate-of <source_id>`` plus the Graph row's mirror path, if any (design 4.2, arm C)."""
        pages = sorted(
            o.output_path
            for o in self.manifest.outputs_for(other.source_id, other.stable_id)
            if o.status is not OutputStatus.TOMBSTONE
        )
        return f"{_DUPLICATE_OF}{other.source_id}" + (f" ({pages[0]})" if pages else "")

    def _is_live_graph_row(self, src: SourceConfig, other: ItemRow) -> bool:
        if other.source_id == src.id or other.state not in (RowState.LIVE, RowState.DATALESS):
            return False
        try:
            return self.config.source(other.source_id).kind.is_graph
        except ConfigError:
            return False

    def _inbox_duplicate(self, src: SourceConfig, canonical: str) -> str | None:
        """Arm precedence by canonical hash: the quarantine reason when a live Graph row has the same H1."""
        if src.kind is not SourceKind.INBOX:
            return None
        for other in self.manifest.find_by_canonical(canonical):
            if self._is_live_graph_row(src, other):
                return self._duplicate_reason(other)
        return None

    def _inbox_name_size_duplicate(self, src: SourceConfig, row: ItemRow) -> str | None:
        """Arm precedence by (normalised name, size), decided from zero bytes before any fetch.

        The drop's name is NFC-normalised with its conflict suffixes folded (``-<COMPUTERNAME>``, `` (1)``,
        `` - Copy``, Finder `` copy``) and case-folded; so is each live Graph row's name of exactly the same
        size.  A match refuses the drop (quarantined ``duplicate-of <source_id> (<mirror path>)``).
        """
        if src.kind is not SourceKind.INBOX or row.size is None:
            return None
        raw = row.extra.get("dedup_name")
        key = _dedup_key(raw if isinstance(raw, str) and raw else row.name)
        for other in self.manifest.find_by_size(row.size):
            if self._is_live_graph_row(src, other) and _dedup_key(other.name) == key:
                return self._duplicate_reason(other)
        return None

    def _rewrite_if_moved(
        self, src: SourceConfig, row: ItemRow, outs: Sequence[OutputRow], acc: _SourceAcc
    ) -> bool:
        """Bring the pages' frontmatter and paths up to ``row`` when they name another path, eTag or id.
        False when ``_rewrite`` settled the item as a stub instead (see there)."""
        durable = self.manifest.durable_id(row.source_id, row.stable_id)
        if _page_provenance_matches(self.repo, row, outs, src.kind.is_graph, durable):
            return True
        return self._rewrite(src, row, acc)

    def _publish_path_stub(
        self, src: SourceConfig, row: ItemRow, acc: _SourceAcc, exc: SidecarPathError
    ) -> None:
        """Settle ``row`` as an unreadable stub: its page has no room for the sidecar it needs.  One item's
        refusal: an uncaught error would fail the source at the same row every cycle, and an over-long
        sidecar would block the commit for every source."""
        log.warning("%s/%s quarantined: %s", *_row_ids(row), exc)
        stub = self._stub(row, ConversionStatus.UNREADABLE, _SIDECAR_PATH)
        self._publish(src, row, stub, acc, quarantine_reason=_SIDECAR_PATH)

    def _publish(
        self,
        src: SourceConfig,
        row: ItemRow,
        result: ConversionResult,
        acc: _SourceAcc,
        *,
        quarantine_reason: str | None = None,
        unread: bool = False,
    ) -> None:
        """Publish ``result``'s pages for ``row`` and set its state, verdict and counts. ``unread``: the
        result was made without reading a byte of the file (no converter for its name, a rule that needs no
        bytes, a withheld online-only .msg); a refusal from it is counted apart, in ``refused_unread``, for
        the sync line, whose split counts only the refusals made after a read (B13 round 7 H32). One whose
        stub says a label rule withheld it (:meth:`Publisher.withheld`, the page's own test) is counted in
        ``withheld_unread`` instead, so the line names that cause (B13 round 8 J29)."""
        sid, stable = row.source_id, row.stable_id
        prior_ok = [o for o in self.manifest.outputs_for(sid, stable) if o.status is OutputStatus.OK]
        if quarantine_reason == _CREDENTIAL or (
            row.state is RowState.QUARANTINED and row.state_reason == _CREDENTIAL
        ):
            self._remember_credential(sid, stable)
        try:
            pages = self.publisher.plan_pages(src, row, result)
        except SidecarPathError as exc:
            self._publish_path_stub(src, row, acc, exc)
            return
        if (
            result.status is ConversionStatus.OK
            and quarantine_reason is None
            and (sid, stable) in self._once_credential()
            and self._still_credential(pages)
        ):  # held as a credential once, so screened before a byte is written: the stub, and no page
            self.cache.delete({result.action_key} if result.action_key else set())
            log.info("%s/%s: screened again; it still contains a credential", sid, stable)
            result, quarantine_reason = self._stub(row, ConversionStatus.UNREADABLE, _CREDENTIAL), _CREDENTIAL
            pages = self.publisher.plan_pages(src, row, result)
        self.changes += self.publisher.write_pages(row, pages, self.run_id)
        if prior_ok and any(p.refusal for p in pages) and quarantine_reason is None:
            self._label_escalation(row, prior_ok)
        if result.status is ConversionStatus.OK:
            self.ok_pages.update(p.output_path for p in pages)
            for p in pages:  # sidecars carry the full text past the page cap: scan them too
                for rel, _data in p.sidecars:  # text only: a keyframe's bytes are never scanned (S10)
                    if rel.lower().endswith(_TEXT_SIDECARS):
                        self.ok_pages.add(rel)
                        self.sidecar_page[rel] = p.output_path
            if (
                row.state is not RowState.LIVE and row.state is not RowState.DATALESS
            ) or row.state_reason == RECORDING_WAITS:
                self.manifest.set_state(
                    sid, stable, RowState.DATALESS if row.dataless else RowState.LIVE, None
                )
            self.manifest.set_verdict(sid, stable, _SETTLED_PUBLISHED)
            return
        self.stub_pages.update(p.output_path for p in pages)
        # 200 characters for the stored reason, which _stub_stands and the refused-stub check compare; the
        # error line keeps 300 from the uncut text, as _converter_waits' line in the next sync does, so the
        # same converter error is not cut in the path on the first sync only (B13 round 20 X5)
        full = quarantine_reason or result.reason or result.status.value
        reason = _one_line(full, 200)
        refused = result.status is ConversionStatus.REFUSED or (
            result.status is ConversionStatus.UNREADABLE and content_policy.is_refusal_reason(result.reason)
        )
        if refused and quarantine_reason is None:
            self.manifest.set_state(sid, stable, RowState.REFUSED, reason)
            self.manifest.set_verdict(sid, stable, Verdict.REFUSED)
            acc.settle(stable, Verdict.REFUSED)
            self._mark_ocr_down(src, row, result)
            if unread and self.publisher.withheld(result.reason, Path(row.name).suffix.lower()):
                acc.withheld_unread += 1
            elif unread and self.publisher.ocr_waits(
                result.reason,
                Path(row.name).suffix.lower(),
                local=not read_needs_download(graph=src.kind.is_graph, dataless=row.dataless),
            ):
                # its own clause on the sync line, as its page says (C1101); a Graph or online-only image,
                # never read by a working helper either, counts as refused, as its page says (C1257)
                acc.ocr_unread += 1
            elif unread:
                acc.refused_unread += 1
        elif result.status is ConversionStatus.FAILED:
            self.manifest.set_state(sid, stable, RowState.QUARANTINED, reason)
            self.manifest.set_verdict(sid, stable, Verdict.ERROR)  # not cached: retried next cycle
            acc.settle(stable, Verdict.ERROR)
            acc.errors.append(_one_line(f"{row.rel_path!r}: {full}"))
        else:
            self.manifest.set_state(sid, stable, RowState.QUARANTINED, reason)
            self.manifest.set_verdict(sid, stable, Verdict.QUARANTINED)
            acc.settle(stable, Verdict.QUARANTINED)

    def _label_escalation(self, row: ItemRow, prior_ok: Sequence[OutputRow]) -> None:
        """A published item is now refused by the label policy (relabel, or a tightened [policy]): drop the
        plaintext conversions of its earlier content from the cache at once and queue a history purge
        (C15 section 9 item 38; the rewrite itself runs from ``agentsync purge --queue``)."""
        keys = {o.action_key for o in prior_ok if o.action_key}
        removed = self.cache.delete(keys)
        queued = governance.enqueue_purge(
            self.config.state_paths.root,
            governance.PurgeSelector(source_id=row.source_id, stable_id=row.stable_id),
            governance.PurgeReason.LABEL_ESCALATION,
            aliases=self.manifest.aliases_of(row.source_id, row.stable_id),
            now=self.now(),
        )
        # One alarm per source with running counts, replaced in place: a relabelled folder is one event, and
        # an alarm per file named no file and read word for word the same (B13 round 6 G38).  The file is
        # named on the INFO line (sync -v), the stable id only at DEBUG.
        acc = self._acc(self.config.source(row.source_id))
        tally = acc.escalations
        tally.update(files=1, removed=removed, queued=int(queued))
        files = tally["files"]
        purges = [
            *([f"{plural(tally['queued'], 'purge')} queued"] if tally["queued"] else []),
            *([f"{files - tally['queued']} already queued"] if files > tally["queued"] else []),
        ]
        alarm = (
            f"label escalation: {plural(files, 'published file')} now refused by the label policy; "
            f"{plural(tally['removed'], 'cached conversion')} deleted; {', '.join(purges)} "
            f"{_PURGE_QUEUE_STEPS}"
        )
        acc.alarms[:] = [a for a in acc.alarms if not a.startswith("label escalation:")] + [alarm]
        log.info(
            "%s: label escalation of %s; %s",
            row.source_id,
            row.rel_path,
            "purge queued" if queued else "purge already queued",
        )
        log.debug("%s: label escalation of stable id %s", row.source_id, row.stable_id)

    # ---- secrets, curation, statuses ----------------------------------------------------------------------
    def _quarantine_secrets(self) -> None:
        """Secret scan over every page and sidecar written this cycle (C15; design 4.7).

        A hit in content (a page or one of its ``.files/`` sidecars) re-publishes the item as a ``contains a
        credential`` stub (the sidecars go with the page).  The stubs are scanned again: a hit there comes
        from the item's metadata (its file name / mail subject), so the item's path is redacted everywhere
        it would be committed (stub, shard, QUARANTINE.tsv, CHANGELOG, commit body) and its page moves to a
        hashed name.  A credential that survives even that blocks the commit.  A page stubbed or redacted
        here is announced once, by its alarm, with the rules that hit it: its first scan's findings are
        dropped, whose line numbers point at text the stub no longer holds and whose path may carry the key
        (B13 round 30 ruling 37, C328)."""
        scanned = self.ok_pages | self.stub_pages | self.archive_pages
        pages = sorted(p for p in scanned if (self.repo / p).is_file())
        if not pages:
            return
        hits = lints.lint_secrets(self.repo, pages)
        hit_pages = sorted({self.sidecar_page.get(h.path, h.path) for h in hits})
        # each hit's owner and rule, read before a redaction moves its page (a sidecar's hit is its page's)
        owner_of = {p: o for p in hit_pages if (o := _owner(self.manifest, p)) is not None}
        rules: dict[tuple[str, str], set[str]] = {}
        for h in hits:
            owner = owner_of.get(self.sidecar_page.get(h.path, h.path))
            if owner is not None:
                rules.setdefault(owner, set()).add(h.message.partition(" at line ")[0])
        redacted_now: set[tuple[str, str]] = set()
        for page in (p for p in hit_pages if p in self._archive_ids):
            self._archived_credential(page)
        hit_pages = [p for p in hit_pages if p not in self.archive_pages]
        stubbed: list[tuple[str, str]] = []
        named: list[tuple[str, str]] = []  # already a stub: the credential is in its name
        published: dict[tuple[str, str], list[OutputRow]] = {}
        for sid, stable in _owners(self.manifest, hit_pages):
            pages_of = {o.output_path for o in self.manifest.outputs_for(sid, stable)}
            if pages_of and pages_of <= (self.stub_pages - self.ok_pages):
                self._redact(sid, stable)
                redacted_now.add((sid, stable))
                named.append((sid, stable))
                continue
            ok = [o for o in self.manifest.outputs_for(sid, stable) if o.status is OutputStatus.OK]
            prior = [o for o in ok if o.output_path in self._published_pages]
            rewritten = (sid, stable) in self._history_hits  # rewritten this run; its committed text hits
            if self._stub_credential(sid, stable):
                stubbed.append((sid, stable))
                self._count_credential(sid, stable)
                if prior or rewritten:  # published under the earlier rules: its text is in the repo's history
                    published[(sid, stable)] = ok if rewritten else prior
                # the converted text, credential and all, leaves the converter cache at the stub, a first
                # conversion's too: the stub's output keeps no action key, so it lay there until a
                # reconcile's gc (B13 round 32 C625); a published page's alarm deletes and counts its own
                later = {o.action_key for o in published.get((sid, stable), ()) if o.action_key}
                removed = self.cache.delete({o.action_key for o in ok if o.action_key} - later)
                if removed:
                    log.info("%s/%s: %s deleted", sid, stable, plural(removed, "cached conversion"))
        purged = set(published)
        for sid, stable in sorted(self._history_hits - purged):
            # the committed text matches and the page this run wrote does not: an edit removed the key, the
            # file is another stub now, or it was deleted; the key is in the docs repo's history all the same
            earlier = [o for o in self.manifest.outputs_for(sid, stable) if o.status is not OutputStatus.OK]
            self._published_credential(sid, stable, earlier, now_is=_HISTORY_MATCHES)
        stub_paths = sorted(
            o.output_path
            for sid, stable in stubbed
            for o in self.manifest.outputs_for(sid, stable)
            if (self.repo / o.output_path).is_file()
        )
        for sid, stable in _owners(
            self.manifest, [h.path for h in lints.lint_secrets(self.repo, stub_paths)]
        ):
            self._redact(sid, stable)
            redacted_now.add((sid, stable))
        for sid, stable in stubbed:  # after the redaction: a name that carries a key is said hashed (C145)
            held = sorted(rules.get((sid, stable), ()))
            if (sid, stable) in published:  # its own alarm, with its queued purge, names the page and rules
                now_is = self._stub_now(sid, stable, held)
                self._published_credential(sid, stable, published[(sid, stable)], now_is=now_is)
            else:
                self._credential_alarm(sid, stable, held)
        for sid, stable in named:  # its findings are dropped below: its alarm says it, hashed (C328)
            self._credential_alarm(sid, stable, sorted(rules.get((sid, stable), ())), held_by="its name")
        # the archive's and an unstubbed page keep their findings; the rest are said by their alarm (C328)
        said = set(stubbed) | redacted_now
        self.findings += [
            h
            for h in hits
            if (page := self.sidecar_page.get(h.path, h.path)) in self.archive_pages
            or owner_of.get(page) not in said
        ]
        redacted = sorted(
            o.output_path
            for c in self.changes
            if self.manifest.is_redacted(c.source_id, c.stable_id)
            for o in self.manifest.outputs_for(c.source_id, c.stable_id)
            if (self.repo / o.output_path).is_file()
        )
        for left in lints.lint_secrets(self.repo, sorted(set(redacted))):
            self.findings.append(
                LintFinding(
                    "SECRET", left.path, "a credential survives redaction; not committing", blocking=True
                )
            )

    def _stub_credential(self, sid: str, stable: str) -> bool:
        row = self.manifest.get_item(sid, stable)
        if row is None:
            return False
        try:
            src = self.config.source(sid)
        except ConfigError:
            return False
        stub = self._stub(row, ConversionStatus.UNREADABLE, _CREDENTIAL)
        self._publish(src, row, stub, self._acc(src), quarantine_reason=_CREDENTIAL)
        # the ids at DEBUG; the page is named once, by its mirror path, in the alarm (B13 round 29 C145)
        log.debug("%s/%s quarantined: the converted page contains a credential", sid, stable)
        return True

    def _count_credential(self, sid: str, stable: str) -> None:
        """Count a page the secret scan stubbed among the unreadable conversions, once, and only when this run
        converted it and counted it in N: the sync line's U and the run table agree (B13 round 29 C145). An
        item already a stub (its name carries the key) is in U already, and one this run did not convert
        (a history hit, the archive) is in neither."""
        if (sid, stable) not in self._converted_ok or (sid, stable) in self._credential_counted:
            return
        try:
            acc = self._acc(self.config.source(sid))
        except ConfigError:
            return
        self._credential_counted.add((sid, stable))
        acc.unreadable += 1
        acc.credential_stubbed += 1
        self._tally["converted_unreadable"] += 1

    def _credential_alarm(
        self, sid: str, stable: str, rules: Sequence[str] = (), *, held_by: str = "its converted text"
    ) -> None:
        """The source's alarm for a page the secret scan stubbed (:meth:`_stub_now`: by its mirror path,
        hashed when its name carries a key, ending with the rules that hit it, never a line number of text the
        stub no longer holds), and one WARNING with the same words marked as that alarm, so an interactive
        sync prints it once (:func:`cli._printed` matches the two exactly) and err.log keeps it; never the
        volume and inode id alone (B13 round 29 C145), and no ``<source>: `` before it, which the sync prints
        the alarm under and its ``mirror/<source>/`` path names (B13 round 30 ruling 37, C328). ``held_by`` is
        "its name" for a stub the scan found the key in the name of (C328)."""
        try:
            acc = self._acc(self.config.source(sid))
        except ConfigError:
            return
        what = self._stub_now(sid, stable, rules, held_by=held_by)
        acc.alarms.append(what)
        log.warning("%s", what, extra={ECHOED_WHEN: "alarm"})

    def _stub_now(
        self, sid: str, stable: str, rules: Sequence[str], *, held_by: str = "its converted text"
    ) -> str:
        """``<mirror page> is a `contains a credential` stub now: <held_by> held one (<rule>, <rule>)``, the
        page read after any redaction, so a name that carries a key is said hashed (C145, C328)."""
        pages = sorted(o.output_path for o in self.manifest.outputs_for(sid, stable))
        page = pages[0] if pages else "a page"
        what = f"{page} is a `contains a credential` stub now: {held_by} held one"
        return f"{what} ({', '.join(rules)})" if rules else what

    def _redact(self, sid: str, stable: str) -> None:
        """The item's name/path carries a credential: redact it everywhere it would be committed."""
        if self.manifest.is_redacted(sid, stable):
            return
        self.manifest.set_redacted(sid, stable)
        old_paths = {o.output_path for o in self.manifest.outputs_for(sid, stable)}
        head_paths = {p for p in old_paths if _in_head(self.repo, p)}
        mine = [c for c in self.changes if (c.source_id, c.stable_id) == (sid, stable)]
        self.changes = [c for c in self.changes if (c.source_id, c.stable_id) != (sid, stable)]
        self._stub_credential(sid, stable)
        new = [c for c in self.changes if (c.source_id, c.stable_id) == (sid, stable)]
        self.changes = [c for c in self.changes if (c.source_id, c.stable_id) != (sid, stable)]
        for path in sorted({c.path for c in new} | {c.path for c in mine if c.path not in old_paths}):
            if self.manifest.output_by_path(path) is None:
                continue
            op = ChangeOp.MODIFIED if path in head_paths else ChangeOp.ADDED
            self.changes.append(MirrorChange(op, path, sid, stable))
        if head_paths - {c.path for c in self.changes}:
            # the committed page under the credential-bearing name is removed (named nowhere in CHANGELOG)
            self._redacted_gone |= head_paths - {c.path for c in self.changes}
            self._acc(self.config.source(sid)).alarms.append(
                "a page named after a credential was removed from the tree; "
                f"`{skill.AGENTSYNC_BIN} purge` it from history"
            )
        log.warning("%s/%s: the name carries a credential; its path is redacted", sid, stable)

    def _curate(self) -> None:
        layout = self.config.layout
        rows, entity_rows, findings = curate.generate_depends(layout)
        self.findings += findings
        curate.write_depends(layout, rows)
        curate.write_by_entity(layout, entity_rows)
        self.manifest.replace_depends(rows)
        rc, verdicts = curate.refresh_queue(layout)
        if rc != 2:
            curate.apply_stale_banners(layout, verdicts, self.today())
        retired = {
            s.id: s.retired_reason or "retired" for s in self.config.sources if s.state is SourceState.RETIRED
        }
        curate.apply_retired_banners(layout, rows, retired)

    def _statuses(self, sources: Iterable[SourceConfig]) -> list[SourceStatus]:
        # every call is in run(), whose _after records a refused heartbeat, its write's or, when no source
        # writes one, its read's, so the CLI says it once (B13 round 24 B71); but when the manifest cannot be
        # read the cycle re-raises, _after may fail before it records the refusal, and the CLI's manifest
        # error (exit 65) is what that run says; the next sync says the heartbeat (B13 round 25 D47)
        return source_statuses(
            self.config, self.manifest, now=self.now(), reports=self.accs, refused_said=True
        )


def _dedup_key(name: str) -> str:
    """Inbox dedup key of a file name: NFC, conflict suffixes folded, case-folded (APFS/NTFS sameness)."""
    return unicodedata.normalize("NFC", fold_conflict_suffix(name).casefold())


def _row_ids(row: ItemRow) -> tuple[str, str]:
    """(source_id, stable_id) of a row (log helper)."""
    return row.source_id, row.stable_id


_CREDENTIAL = "contains a credential"
_SIDECAR_PATH = "path too long for the full-content file this page needs (shorten a folder or file name)"
_DUPLICATE_OF = "duplicate-of "
"""How a duplicate's quarantine reason starts (``_duplicate_reason``): with :data:`_SIDECAR_PATH`, a stub the
cycle makes itself after a conversion that worked, which the path re-read's note counts as held by this sync,
never unreadable (B13 round 33 C754)."""


_CONTAINER_REASONS = frozenset(
    (
        content_policy.NOT_OOXML_REASON,
        content_policy.ZERO_BYTES_REASON,
        content_policy.ENCRYPTED_OFFICE_REASON,
        content_policy.ENCRYPTED_PDF_REASON,
    )
)
"""The stub reasons an Office name's container alone gives (``policy.screen_file``): bytes that are not a ZIP
at offset 0 (:func:`_container_moved`), ``encrypted-pdf`` among them when the screen sniffs a PDF header with
``/Encrypt`` in such bytes (B13 round 46 C3046, ruling 202)."""


def _container_moved(row: ItemRow, fetched: FetchResult) -> bool:
    """True when the staged bytes of an Office name are a ZIP at offset 0 and ``row`` is a stub the
    container alone gave (its reason one of :data:`_CONTAINER_REASONS`, ``encrypted-pdf`` included: B13
    round 46 C3046), or are not one and ``row`` stands for a page (present, no reason), is such a container
    stub whose bytes now sniff to another container answer (B13 round 47 C3316), or is a family-mismatch
    stub (``convert._common.FAMILY_MISMATCH_RE``, never the not-a-ZIP ``NOT_OOXML_REASON``), which was made
    from bytes that passed the container screen (B13 round 45 C2924, ruling 196; round 46
    C3096, ruling 202).  Any other row (a label refusal, an inbox duplicate, a failed conversion) says
    nothing of the container, so it moves nothing: calling those container stubs read every touch of them as
    a first read.  A family-mismatch stub converted on non-ZIP bytes becomes ``NOT_OOXML_REASON``, which
    moves nothing there, so it is read once, never on every touch.  A container stub on non-ZIP bytes moves
    when ``policy.container_reason`` of what they sniff to now differs from its reason (a junk preamble made
    an encrypted PDF's, or the reverse: B13 round 47 C3316), and once converted the two agree, so it is read
    once; the sniff scans the file only for such a stub.  Zero bytes move nothing here: an unchanged H1 over
    them is an older build's zero-byte answer, which ``_reread_zero_byte_stubs`` reads once as a re-read
    (B13 round 43 C2219, C2422), never a conversion.  H1 reads a ZIP's members, which zipfile
    finds behind a preamble, so such a save is TOUCHED_NOT_CHANGED, which publishes nothing: a page stayed
    up for bytes the screen calls not-ooxml, and a not-ooxml stub stayed for clean bytes with the same H1.
    Such bytes are converted, where ``convert_file`` screens the container first.  H1 stays as it is: a
    purge keys on it, as in ``_Cycle._relabelled``.  Bytes that cannot be read move nothing (the conversion
    would fail the same way)."""
    if not row.name.lower().endswith(content_policy.OOXML_SUFFIXES):
        return False
    try:
        zip0 = content_policy.zip_at_offset_0(fetched.path)
    except OSError:
        return False
    if zip0:
        return row.state_reason in _CONTAINER_REASONS
    if row.state_reason is None:
        return row.state in (RowState.LIVE, RowState.DATALESS)
    if row.state_reason in _CONTAINER_REASONS:  # the answer the bytes sniff to now (B13 round 47 C3316)
        try:
            kind = content_policy.sniff_container(fetched.path)
        except OSError:
            return False
        if kind is content_policy.ContainerKind.EMPTY:  # zero bytes: _reread_zero_byte_stubs's, once (C2219)
            return False
        return content_policy.container_reason(kind, office_name=True) != row.state_reason
    return convert_common.FAMILY_MISMATCH_RE.fullmatch(row.state_reason) is not None


def _stubbed_for_path(row: ItemRow) -> bool:
    """True when ``row`` is settled as the stub ``_publish_path_stub`` writes.  Its bytes were never the
    problem, so a rename must bring it back to the work queue although nothing in the file changed."""
    return row.state is RowState.QUARANTINED and row.state_reason == _SIDECAR_PATH


def _removal_reason(why: str) -> str:
    """Tombstone reason for an explicit provider removal: a move out of the scope (``moved:<folder>``,
    ``moved-out-of-scope``, ``excluded``) is ``moved`` (the item still exists: no purge is queued); anything
    else is ``deleted-upstream``."""
    return "moved" if why.startswith("moved") or why == "excluded" else "deleted-upstream"


def _paths_of(changes: Iterable[MirrorChange]) -> set[str]:
    """Every page ``changes`` name, a rename's old path too."""
    return {c.path for c in changes} | {c.prev_path for c in changes if c.prev_path}


def _removed_paths(changes: Iterable[MirrorChange]) -> set[str]:
    """The pages ``changes`` remove: a delete's page and a rename's old path, never an add's or a change's
    (B13 round 48 C3534, ruling 224)."""
    return {c.path for c in changes if c.op is ChangeOp.DELETED} | {
        c.prev_path for c in changes if c.op is ChangeOp.RENAMED and c.prev_path
    }


def _touches(change: MirrorChange, paths: Collection[str]) -> bool:
    """Whether ``change``'s page, or a rename's old path, is one of ``paths``."""
    return change.path in paths or (change.prev_path is not None and change.prev_path in paths)


_SIDECARS = ".files"


def _with_sidecar_folders(pages: Collection[str]) -> set[str]:
    """``pages`` and the ``<page minus .md>.files`` sidecar folder of each ``.md`` one (C3534)."""
    return {*pages, *(p[:-3] + _SIDECARS for p in pages if p.endswith(".md"))}


def _page_of(rel: str, is_page: Callable[[str], bool]) -> str | None:
    """The page ``rel`` belongs to by ``is_page``: ``rel`` itself, else :func:`_sidecar_page` (C3534)."""
    return rel if is_page(rel) else _sidecar_page(rel, is_page)


def _sidecar_page(rel: str, is_page: Callable[[str], bool]) -> str | None:
    """The page by ``is_page`` of a ``<page>.files/`` sidecar folder above ``rel`` (the outermost first);
    None when ``rel`` is in no such folder (C3534)."""
    parts = rel.split("/")
    for i, part in enumerate(parts[:-1]):
        if part.endswith(_SIDECARS) and len(part) > len(_SIDECARS):
            page = "/".join([*parts[:i], part[: -len(_SIDECARS)] + ".md"])
            if is_page(page):
                return page
    return None


def _first_line(text: str, limit: int = 300) -> str:
    """The first non-blank line of ``text``, cut to ``limit`` characters (C3613)."""
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _missing_folders(repo: Path, rel: str) -> list[Path]:
    """The folders above ``rel`` under ``repo`` that do not exist (a put-back makes them, C3534)."""
    out: list[Path] = []
    parent = (repo / rel).parent
    while parent != repo and repo in parent.parents and not parent.exists():
        out.append(parent)
        parent = parent.parent
    return out


def _net_changes(rows: Sequence[MirrorChange]) -> list[MirrorChange]:
    """``rows``, changes in the order runs made them, as one net change per page: an add then a change is
    an add, a change then a delete a delete, an add then a delete nothing, a delete then an add a change, and
    a rename follows its page to its new path, an added one still an add; a page renamed away and back is a
    change at most, and one renamed onto a path and deleted there is a delete of its old path (B13 round 47
    C3228)."""
    return [c for c, _runs in _net_changes_runs([(0, c) for c in rows])]


def _net_changes_runs(rows: Sequence[tuple[int, MirrorChange]]) -> list[tuple[MirrorChange, frozenset[int]]]:
    """:func:`_net_changes` over ``(run, change)`` pairs, each net change with every run whose change it
    passed through: a rename chain a→b→c→d names its middle runs, an add then a rename the run that added,
    a rename then a delete the run that deleted (B13 round 48 C3445, ruling 224). The runs sit beside the
    change, never in :class:`MirrorChange`, which ``run_changes`` stores and compares."""
    net: dict[str, MirrorChange] = {}
    through: dict[str, set[int]] = {}
    for run, c in rows:
        if c.op is ChangeOp.RENAMED and c.prev_path is not None and c.prev_path in net:
            before = net.pop(c.prev_path)
            through[c.path] = through.pop(c.prev_path, set()) | {run}
            if before.op is ChangeOp.ADDED:
                net[c.path] = dataclasses.replace(c, op=ChangeOp.ADDED, prev_path=None)
            elif before.op is ChangeOp.RENAMED and before.prev_path == c.path:  # moved back: a change at most
                net[c.path] = dataclasses.replace(c, op=ChangeOp.MODIFIED, prev_path=None)
            elif before.op is ChangeOp.RENAMED:
                net[c.path] = dataclasses.replace(c, prev_path=before.prev_path)
            else:
                net[c.path] = c
            continue
        before_c = net.get(c.path)
        if before_c is None:
            net[c.path] = c
            through[c.path] = {run}
            continue
        if c.op is ChangeOp.DELETED and before_c.op is ChangeOp.ADDED:
            del net[c.path]
            del through[c.path]
            continue
        if c.op is ChangeOp.DELETED and before_c.op is ChangeOp.RENAMED and before_c.prev_path is not None:
            # renamed here, then deleted: the page that goes is the one under the old path, a delete there,
            # so an add at this path later is an add, not a change (B13 round 47 C3228)
            del net[c.path]
            moved = through.pop(c.path, set()) | {run}
            old = before_c.prev_path
            there = net.get(old)
            if there is not None and there.op is ChangeOp.ADDED:  # something new took the old path since
                net[old] = dataclasses.replace(there, op=ChangeOp.MODIFIED)
            else:
                net[old] = dataclasses.replace(c, path=old, prev_path=None)
            through[old] = through.get(old, set()) | moved
            continue
        if c.op is ChangeOp.DELETED:
            net[c.path] = c
        elif c.op is ChangeOp.ADDED and before_c.op is ChangeOp.DELETED:
            net[c.path] = dataclasses.replace(c, op=ChangeOp.MODIFIED)
        elif before_c.op is ChangeOp.DELETED:
            net[c.path] = c
        through[c.path].add(run)  # an add then a change is still the add: the change's run is named too
    return [(c, frozenset(through[path])) for path, c in net.items()]


def _commit_holds_mirror(repo: Path, sha: str) -> bool:
    """Whether commit ``sha`` adds, changes or removes a path under mirror/: the CLI's "no source changed a
    mirror page" note is for a commit that holds none (B13 round 47 C3228, ruling 212); one that removes a
    page no source change named (a page deleted by hand) holds one."""
    try:
        out = gitops.run_git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--root", sha)
    except GitError:
        log.debug("cannot list commit %s's paths", sha, exc_info=True)
        return True  # unknown: never claim the commit holds no mirror page
    return any(path.startswith("mirror/") for path in out.stdout.split("\0"))


def _carried_notes(
    carried: Sequence[tuple[MirrorChange, Collection[int]]], causes: Mapping[int, str]
) -> list[str]:
    """The commit body's line per cause and source for the earlier failed runs' changes it carries, ``carried
    from blocked runs 4-5: <source> 0a 2m 0r 0d`` for runs the land gate blocked and ``carried from failed run
    6: ...`` for runs that failed otherwise (``causes``; B13 round 48 C3444, ruling 222): never an
    ``Agentsync-Run`` trailer, whose readers would take those runs for this commit's (B13 round 47 C3228).
    Each net change in ``carried`` comes with every run it passed through (C3445), and each run is named under
    its own cause beside the pages it touched: a page a blocked run changed and a failed run changed again is
    counted in both lines, and a run is never named on a line holding no page of its."""
    lines: list[str] = []
    for cause in ("blocked", "failed"):
        per_source: dict[str, tuple[Counter[ChangeOp], set[int]]] = {}
        for c, through in carried:
            runs = {r for r in through if causes.get(r, "failed") == cause}
            if runs:
                n, named = per_source.setdefault(c.source_id, (Counter(), set()))
                n[counted_op(c)] += 1
                named |= runs
        lines += [
            f"carried from {cause} {run_span(sorted(named))}: {sid} {n[ChangeOp.ADDED]}a "
            f"{n[ChangeOp.MODIFIED]}m {n[ChangeOp.RENAMED]}r {n[ChangeOp.DELETED]}d"
            for sid, (n, named) in sorted(per_source.items())
        ]
    return lines


def _carried_restore_notes(
    restores: Mapping[int, Sequence[tuple[str, str]]], causes: Mapping[int, str]
) -> list[str]:
    """The commit body's line per cause and source for the pages earlier failed runs put back after a hand
    delete, ``<source>: 1 mirror page deleted by hand was restored in blocked run 4; ...``: a blocked run
    never commits, so its restore note died with it (B13 round 49 C3714, ruling 236). ``restores`` is each
    carried run's recorded ``(source_id, page)`` pairs, read for every run in ``causes`` and never filtered
    by the kept changes (a restored page is clean against HEAD); the runs are named, never given an
    ``Agentsync-Run`` trailer (:func:`_carried_notes`' rule). A page restored by two runs of one cause is
    counted once on that line."""
    lines: list[str] = []
    for cause in ("blocked", "failed"):
        per_source: dict[str, tuple[set[str], set[int]]] = {}
        for run, pairs in restores.items():
            if causes.get(run, "failed") != cause:
                continue
            for sid, page in pairs:
                pages, named = per_source.setdefault(sid, (set(), set()))
                pages.add(page)
                named.add(run)
        lines += [
            f"{sid}: {plural(len(pages), 'mirror page')} deleted by hand "
            f"{'was' if len(pages) == 1 else 'were'} restored in {cause} {run_span(sorted(named))}; "
            "to drop a page, exclude its source file"
            for sid, (pages, named) in sorted(per_source.items())
        ]
    return lines


def _dirty_paths(repo: Path, paths: Sequence[str]) -> set[str]:
    """The subset of ``paths`` whose worktree state differs from HEAD (modified, added, deleted)."""
    if not paths:
        return set()
    try:
        out = gitops.run_git(
            repo,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--no-renames",
            "--",
            *(f":(literal){p}" for p in paths),
        ).stdout
    except AgentSyncError:
        return set(paths)
    return {rec[3:] for rec in out.split("\0") if len(rec) > 3}


def _head_paths(repo: Path, paths: Sequence[str]) -> set[str]:
    """The subset of ``paths`` HEAD's tree holds; none when HEAD cannot be read (B13 round 48 C3443)."""
    if not paths:
        return set()
    try:
        out = gitops.run_git(
            repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *(f":(literal){p}" for p in paths)
        ).stdout
    except AgentSyncError:
        return set()
    return set(out.split("\0")) & set(paths)


def _adds_against_head(repo: Path, view: Sequence[MirrorChange]) -> list[MirrorChange]:
    """``view`` with each ``M`` of a page HEAD does not hold counted as the add it is in the commit: a page a
    blocked run added, moved out by hand and converted again by a later sync has a row, so the publisher says
    ``M``, and the subject read ``0a 1m`` over an ``A`` (B13 round 50 C3912, ruling 256). HEAD unreadable:
    ``view`` as it is."""
    mods = sorted({c.path for c in view if c.op is ChangeOp.MODIFIED and not c.unit_removed})
    if not mods or gitops.head_sha(repo) is None:
        return list(view)
    try:
        held = gitops.head_files(repo, mods)
    except AgentSyncError:
        return list(view)
    return [
        dataclasses.replace(c, op=ChangeOp.ADDED)
        if c.op is ChangeOp.MODIFIED and not c.unit_removed and c.path not in held
        else c
        for c in view
    ]


def _head_holds(change: MirrorChange, head: Collection[str]) -> bool:
    """Whether HEAD, whose tree holds the pages ``head`` of those asked, already holds net ``change``: an add
    whose page it has, a delete whose page it lacks, a rename whose new page it has and old one it lacks. An
    ``M`` is never held: HEAD's bytes are not compared (B13 round 48 C3443)."""
    if change.op is ChangeOp.ADDED:
        return change.path in head
    if change.op is ChangeOp.DELETED:
        return change.path not in head
    if change.op is ChangeOp.RENAMED:
        return change.path in head and change.prev_path not in head
    return False


def _in_head(repo: Path, path: str) -> bool:
    try:
        return gitops.run_git(repo, "cat-file", "-e", f"HEAD:{path}", check=False).returncode == 0
    except AgentSyncError:
        return False


def _owner(manifest: Manifest, path: str) -> tuple[str, str] | None:
    """The (source, stable id) whose output is ``path``, or None."""
    out = manifest.output_by_path(path)
    return None if out is None else (out.source_id, out.stable_id)


def _owners(manifest: Manifest, paths: Sequence[str]) -> list[tuple[str, str]]:
    owners: set[tuple[str, str]] = set()
    for path in paths:
        out = manifest.output_by_path(path)
        if out is not None:
            owners.add((out.source_id, out.stable_id))
    return sorted(owners)


def source_statuses(
    config: Config,
    manifest: Manifest,
    *,
    now: datetime,
    reports: dict[str, _SourceAcc] | None = None,
    quiet: bool = False,
    refused_said: bool = False,
) -> list[SourceStatus]:
    """One SourceStatus per configured source (STATE.md / INDEX.md / ``agentsync status``). ``quiet``
    (status's call, whose heartbeat line names an unreadable heartbeat and its fix): that read's log line is
    debug, not a timestamped WARNING beside it (B13 round 21 Y43). ``refused_said``: the cycle recorded the
    heartbeat's refusal, which the CLI says once, so a refused read here is debug too (B13 round 24 B71: "a
    cycle's read" was enough, and a cycle that wrote no heartbeat said nothing). A refused read is a WARNING
    only for a caller that records no refusal, the default, which no current caller takes (the cycle passes
    ``refused_said=True``, status ``quiet=True``): kept so a new caller fails loud, never silent (B13 round
    25 D47). The cycle's own read of a corrupt heartbeat (ValueError) is debug too: ``write_heartbeat``'s
    ``is corrupt ...; rewriting it`` in the same run is the one WARNING, which says what happens next, so a
    sync no longer says one fact twice on stderr (B13 round 46 C3004; install.sh's stderr passthrough is
    untouched, since its NEXT points at the sync's own lines there, makes worse True for hiding it)."""
    heartbeat: dict[str, dict[str, object]] = {}
    try:
        heartbeat = {k: dict(v) for k, v in read_heartbeat(config.state_paths.heartbeat).items()}
    except (OSError, ValueError) as exc:
        # a heartbeat this account cannot open whose refusal the cycle recorded: the CLI says that once (B13
        # round 23 A84: two more WARNING lines per run)
        # ... and a corrupt one, which write_heartbeat warns of once as it rewrites it (C3004)
        refused = isinstance(exc, (PermissionError, ValueError)) and refused_said
        log.log(logging.DEBUG if quiet or refused else logging.WARNING, "heartbeat unreadable: %s", exc)
    out: list[SourceStatus] = []
    for src in config.sources:
        row = manifest.get_source(src.id)
        cursor = manifest.get_cursor(src.id)
        set_at = _parse_iso(cursor.current_set_at) if cursor is not None else None
        age = int((now - set_at).total_seconds()) if set_at is not None else None
        by_state, deferred = manifest.state_counts(src.id)
        counts: Counter[str] = Counter({state.value: n for state, n in by_state.items()})
        acc = (reports or {}).get(src.id)
        breaker = "ok"
        if row is not None and row.breaker_tripped_at is not None:
            breaker = (
                f"TRIPPED until {row.breaker_until or 'cleared'} ({row.breaker_candidates or 0} candidates)"
            )
        auth = "ok"
        hb = heartbeat.get(src.id, {})
        if row is not None and row.auth_state != "ok":
            auth = f"{row.auth_state} {hb.get('last_attempt_at', '')}".strip()
        last_success = hb.get("last_success_at")
        out.append(
            SourceStatus(
                source_id=src.id,
                kind=src.kind,
                state=src.state.value,
                pass_kind=acc.pass_kind if acc is not None else None,
                enumeration_complete=bool(row.enumeration_complete) if row is not None else False,
                baseline_complete=bool(row.baseline_complete) if row is not None else False,
                cursor_age_s=age,
                cursor_fingerprint=cursor_fingerprint(cursor.current if cursor is not None else None),
                cadence_s=src.cadence_s,
                live=counts[RowState.LIVE.value] + counts[RowState.DATALESS.value],
                dataless=counts[RowState.DATALESS.value],
                quarantined=counts[RowState.QUARANTINED.value],
                refused=counts[RowState.REFUSED.value],
                deferred=deferred,
                breaker=breaker,
                auth=auth,
                last_success=str(last_success) if isinstance(last_success, str) else None,
            )
        )
    return out


def _selected(config: Config, only: Sequence[str]) -> list[SourceConfig]:
    if not only:
        return list(config.sources)
    wanted = set(only)
    unknown = sorted(wanted - {s.id for s in config.sources})
    if unknown:
        noun = "id" if len(unknown) == 1 else "ids"
        raise ConfigError(f"unknown source {noun}: {', '.join(unknown)}")
    return [s for s in config.sources if s.id in wanted]


def _map_paths(config: Config, paths: Sequence[Path]) -> dict[str, set[str]]:
    """Map ``agentsync materialise`` paths to (source id -> rel paths) of local/inbox sources."""
    out: dict[str, set[str]] = {}
    for raw in paths:
        # source roots are canonical (config resolves symlinks outside CloudStorage): so is the argument
        path = canonical_source_root(Path(os.path.abspath(Path(raw).expanduser())))  # noqa: PTH100
        for src in config.sources:
            if src.path is None or src.kind not in (SourceKind.LOCAL, SourceKind.INBOX):
                continue
            root = Path(os.path.abspath(src.path))  # noqa: PTH100 - lexical, as configured
            if path == root or root in path.parents:
                rel = path.relative_to(root).as_posix()
                out.setdefault(src.id, set()).add(unicodedata.normalize("NFC", rel))
                break
        else:
            raise ConfigError(f"{raw}: not inside any configured local or inbox source")
    return out


INTERACTIVE_LOCK_WAIT_S = 600.0
"""How long a mode-None (interactive) run waits for another cycle's lock before LockHeldError (exit 75)."""
_LOCK_RETRY_S = 0.5
_LOCK_PROGRESS_S = 30.0
_STATE_LINES_META = "state_md_lines"
"""Manifest meta: ``{source id: [run id, [alarm, ...], [error, ...]]}``, each configured source's lines from
the last run that selected it, which STATE.md shows under a source a later run did not select (B13 round 7
H73)."""


def _manifest_unreadable(exc: BaseException) -> bool:
    """Whether ``exc`` is the manifest's SQLITE_NOTADB or SQLITE_CORRUPT (``doctor.unreadable_code``): the one
    database a cycle opens is damaged, so it is no source's failure and no cycle's to report, but the CLI's
    one line and exit 65 (B13 round 19 W41: damage under the cache or outputs table was a failed source, exit
    1 and "run sync again")."""
    from agentsync.ops import doctor  # noqa: PLC0415 - lazy: doctor imports this module

    return isinstance(exc, sqlite3.DatabaseError) and doctor.unreadable_code(exc)


def _carried_entry(entry: object) -> CarriedLines | None:
    """One stored :data:`_STATE_LINES_META` entry, or None when it is not the shape this build writes."""
    if not (isinstance(entry, list) and len(entry) == 3 and isinstance(entry[0], int)):
        return None
    alarms, errors = entry[1], entry[2]
    if not all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in (alarms, errors)):
        return None
    return CarriedLines(entry[0], tuple(alarms), tuple(errors))


QUIET_LOCK_WAIT_ENV = "AGENTSYNC_QUIET_LOCK_WAIT"
"""Set to 1 by scripts/install.sh for its first sync only, which prints a ticker and, when its lock probe
found the lock busy, its own wait line: the lock wait then sends every beat to DEBUG, the first too (B13 round
16 T33; round 7 H31 kept the first at WARNING), and the CLI drops its skip WARNING, which the stderr line
beside it already carries (H31). A wait install.sh's probe did not see (:data:`LOCK_WAIT_ANNOUNCED_ENV` not 1:
a sync that took the lock after the probe) still gets one plain line, its first beat (B13 round 17 U68). Every
other run keeps the beats: with no ticker of its own, they are its only sign of life while it waits. Of the
others, only the background job's run logs the skip WARNING, to its err.log, which the setup report's Recent
errors reads; a terminal's or an agent's run logs it at DEBUG (B13 round 19 W13, W30)."""

LOCK_WAIT_ANNOUNCED_ENV = "AGENTSYNC_LOCK_WAIT_ANNOUNCED"
"""Set to 1 by scripts/install.sh beside :data:`QUIET_LOCK_WAIT_ENV` when its lock probe found the lock busy
and it printed its own wait line; under the quiet wait without it, the first beat is said once, as a plain
line (B13 round 17 U68)."""

ECHOED_WHEN = "agentsync_echoed_when"
"""The ``extra`` key on a WARNING whose words the sync's own report may print: ``"alarm"`` (the message is one
of a source's alarm lines), ``"checkpoint"`` (the held-checkpoint line), ``"rescreen"`` (the run line's
re-screen count) or ``"reader-rescreen"`` (its mail label reader's share, B13 round 31 C518). A run that
prints its report holds such a record back from its stderr and logs it after the cycle only when the report
did not print it; the LaunchAgent's job keeps it in its err.log, as
``arm_local.ECHOED_ALARM`` (B13 round 16 T33, T56; round 15 S2, S13). ``"error"``: a converter that could not
start, which the run's error lines name for each file it left (B13 round 17 U3)."""


def quiet_lock_wait() -> bool:
    """Whether :data:`QUIET_LOCK_WAIT_ENV` asks for the quiet lock wait (install.sh's first sync)."""
    return os.environ.get(QUIET_LOCK_WAIT_ENV) == "1"


def _interactive_mode(config: Config, now: datetime) -> CycleMode:
    """The mode of a run that named none: RECONCILE once the last full run (``last_full_run_started``) is at
    least ``config.reconcile_interval_s`` old, else POLL.  Chosen before the lock, so its label is truthful;
    opening the manifest here migrates it like any other open.

    A live lock holder labelled ``reconcile`` (the LaunchAgent's full pass, still recorded as ``running``, so
    ``last_full_run_started`` cannot see it) makes this run a POLL: it waits for that pass and then runs the
    cheap cycle instead of a second full reconcile straight after it."""
    db = config.state_paths.db
    if not db.is_file():
        return CycleMode.POLL
    lock_path = config.state_paths.lock
    if SingleWriterLock.is_held(lock_path):
        holder = LockInfo.parse(SingleWriterLock.read_body(lock_path))
        if holder is not None and holder.label == CycleMode.RECONCILE.value:
            return CycleMode.POLL
    with Manifest(db) as manifest:
        raw = manifest.last_full_run_started()
    try:
        started = datetime.fromisoformat(raw) if raw else None
    except ValueError:
        started = None
    if started is None:
        return CycleMode.POLL
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    age = (now.astimezone(UTC) - started).total_seconds()
    return CycleMode.RECONCILE if age >= config.reconcile_interval_s else CycleMode.POLL


UNRECORDED_LOCK_HOLDER = (
    "install.sh while it reinstalls agentsync, a status or doctor check, or a cycle starting"
)
"""What may hold a lock whose body is empty, as the wait line and the CLI's skip line name it (B13 round 19
W14: the skip after the wait still read ``an unrecorded holder (...)``, ``ops.lock.EMPTY_BODY_HOLDER``, which
the skip WARNING and doctor keep so the report's Recent errors still merges the skips)."""
UNRECORDED_LOCK_WAIT = f"the lock is held by {UNRECORDED_LOCK_HOLDER}; waiting for it to be free"
"""A foreground lock wait's beat when the lock's body is empty (``ops.lock.EMPTY_BODY_HOLDER``): no sync may
hold it, so the line does not say "another sync", and it has one bracket level (B13 round 18 V40)."""
UNRECORDED_LOCK_WAIT_QUIET = "another sync is still running (or install.sh or a check holds the lock)"
"""The quiet wait's first beat for an empty body: it keeps the opening the setup prompt quotes as an expected
wait (README, step 2), and says what else can hold the lock (B13 round 18 V40)."""


def _wait_beat(exc: LockHeldError, waited: float, wait_s: float, *, quiet: bool) -> str:
    """One beat of a lock wait, worded from the holder (never ``str(exc)``, which starts ``lock held: `` and
    doubled it inside the bracket; B13 round 18 V40), as ``exc.wait_words`` names it: one bracket level, no
    stage (B13 round 19 W29). ``quiet``: install.sh's first sync, whose wording the setup prompt quotes."""
    if quiet:
        head = (
            UNRECORDED_LOCK_WAIT_QUIET
            if exc.who == EMPTY_BODY_HOLDER
            else f"another sync is still running ({exc.wait_words})"
        )
        return f"{head}; waiting for it to end, at most {_minutes(wait_s)}"
    head = (
        UNRECORDED_LOCK_WAIT
        if exc.who == EMPTY_BODY_HOLDER
        else f"another sync is running ({exc.wait_words}); waiting for it to finish"
    )
    return f"{head} ({int(waited)}s of at most {int(wait_s)}s)"


def _minutes(seconds: float) -> str:
    """``10 minutes`` for a whole number of minutes, else ``Ns``: the wait's bound in its plain line."""
    whole = int(seconds)
    return plural(whole // 60, "minute") if whole >= 60 and whole % 60 == 0 else f"{whole}s"


def _acquire_waiting(
    lock: SingleWriterLock, wait_s: float, *, say: Callable[[str], None] | None = None
) -> LockAcquisition:
    """Take the lock, retrying while another cycle holds it, with a beat every 30 s.  After ``wait_s`` the
    last LockHeldError is raised (naming how long this run waited).

    ``say`` writes a plain line for the person (the CLI's stderr, no logger header): a foreground run's beats
    go there, each with a DEBUG record beside it, not as timestamped WARNING lines (B13 round 17 U105).
    Without it (a library caller) a beat is a WARNING.  Under :func:`quiet_lock_wait` every beat is DEBUG
    (B13 round 16 T33), and only a wait install.sh did not announce (:data:`LOCK_WAIT_ANNOUNCED_ENV`) says its
    first beat once (B13 round 17 U68)."""
    start = time.monotonic()
    noted = -_LOCK_PROGRESS_S
    quiet = quiet_lock_wait()
    unannounced = quiet and os.environ.get(LOCK_WAIT_ANNOUNCED_ENV) != "1"
    while True:
        try:
            return lock.acquire()
        except LockHeldError as exc:
            waited = time.monotonic() - start
            if waited >= wait_s:
                raise LockHeldError(
                    f"{exc.holder}; waited {int(waited)}s", who=exc.who, wait_words=exc.wait_words
                ) from None
            if waited - noted >= _LOCK_PROGRESS_S:
                first = noted < 0
                noted = waited
                # install.sh's ticker runs, but its own wait line did not: its words, which the setup
                # prompt quotes as an expected wait (README, step 2)
                shown = _wait_beat(exc, waited, wait_s, quiet=quiet)
                # every DEBUG record keeps the elapsed time; the quiet words have none (B13 round 19 W46)
                plain = _wait_beat(exc, waited, wait_s, quiet=False)
                if quiet and not (first and unannounced):
                    log.debug("%s", plain)
                elif say is None:
                    log.warning("%s", shown)
                else:
                    log.debug("%s", plain)
                    say(shown)
            time.sleep(min(_LOCK_RETRY_S, max(0.0, wait_s - waited)))


def run_cycle(
    config: Config,
    *,
    mode: CycleMode | None,
    only: Sequence[str] = (),
    now: Callable[[], datetime] | None = None,
    client: GraphClient | None = None,
    budget_bytes: int | None = None,
    materialise_paths: Sequence[Path] = (),
    accept_deletions: Sequence[str] = (),
    lock_wait_s: float = INTERACTIVE_LOCK_WAIT_S,
    wait_for_lock: bool | None = None,
    recordings: _RecordingRun | None = None,
    say: Callable[[str], None] | None = None,
    on_stale_break: Callable[[], None] | None = None,
) -> CycleReport:
    """Run one cycle under the single-writer lock; returns the report (never raises for per-source failures).

    ``mode=None`` is an interactive run (``agentsync sync`` without ``--mode``): its mode is
    ``_interactive_mode`` (RECONCILE when one is due, else POLL) and it waits up to ``lock_wait_s`` for a
    running cycle's lock.  An explicit mode (launchd) tries the lock once, unless ``wait_for_lock`` is True
    (an operator verb with a fixed mode, such as ``accept-deletions``: launchd never retries it).  An
    interactive run also lets each inbox wait once for files still settling (``InboxArm.settle``, at most
    ``INBOX_SETTLE_MAX_S`` for the whole sync), so a file an exporter just renamed into place converts in this
    sync, not the next.

    Raises LockHeldError (CLI exit 75), ConfigError, ManifestSchemaError.  AuthRequiredError is caught:
    no cursor advances, STATE.md/heartbeat record ``auth: REAUTH_REQUIRED``, report.auth_required=True.
    DRY_RUN classifies only: no materialise, no writes under docs/, no commit, no cursor change.

    Extensions (keyword-only): ``client`` injects a GraphClient (tests; default built from ``[graph]``);
    ``budget_bytes`` overrides every source's per-cycle materialise budget (download bytes: only online-only
    files and Graph items are charged, so 0 still converts every local file); ``materialise_paths`` restricts
    the work queue to those files (``agentsync materialise``); ``accept_deletions`` lists sources whose
    breaker is cleared and whose absence-based removals apply this cycle (operator-asserted deletion), unless
    the cycle leaves one of their known files unlisted: then nothing applies and the breaker stays;
    ``recordings`` says who reads recordings (spec S0 rule 5): None derives it, ``named`` for
    ``materialise_paths``, ``none`` for an interactive run, else ``background``.  An operator verb with a mode
    of its own (``reconcile``, ``accept-deletions``) passes ``none``: a tool's timeout can end it.  ``say``
    writes the lock wait's plain lines (:func:`_acquire_waiting`; the CLI's stderr).
    """
    clock = now or (lambda: datetime.now(UTC))
    stale_backups = migration_backups(config.state_paths.db)  # before any open: one taken now waits a cycle
    try:
        materialise.fail_closed()
    except OSError as exc:  # not macOS: there is no dataless state to protect
        log.debug("fail_closed unavailable: %s", exc)
    selected = _selected(config, only)
    forced = _map_paths(config, materialise_paths) if materialise_paths else {}
    if forced:
        selected = [s for s in selected if s.id in forced]
    interactive = mode is None if wait_for_lock is None else wait_for_lock
    settle_inbox = mode is None  # an atomic re-export converts within the same sync (field N4)
    # Who reads recordings (spec S0 rule 5): a run no tool timeout ends.  ``materialise PATH`` reads the ones
    # it names; a run with a mode of its own that does not wait for the lock is a LaunchAgent's job.
    if recordings is None:
        recordings = "named" if forced else "none" if interactive else "background"
    if mode is None:
        mode = _interactive_mode(config, clock())
    # who started this run, from the environment, never from mode or wait_for_lock (B13 round 10 L73)
    started_by = STARTED_BY_LAUNCHD if started_by_our_job(config) else STARTED_BY_OTHER
    lock = SingleWriterLock(config.state_paths.lock, mode.value, started_by=started_by)
    acquisition = _acquire_waiting(lock, lock_wait_s, say=say) if interactive else lock.acquire()
    own_client = client is None
    auth: MsalAuth | None = None
    graph_client: GraphClient | None = client
    problem: str | None = None
    # Everything after the acquire runs inside the try whose finally releases the lock: a raise in the
    # stale-break note, the log rotation or the client's setup left the lock to the next run's stale-lock
    # break and its full passes (B13 round 23 A53, A81).
    try:
        if acquisition.broke_stale and on_stale_break is not None:
            # told at once, so a run that raises before its report still says it (B13 round 22 Z89: the
            # break was logged at DEBUG for a foreground run, and release() empties the lock file)
            on_stale_break()
        if mode is not CycleMode.DRY_RUN:
            rotate_logs(config.log_dir)  # launchd never rotates the job logs (bounded: 3 x 8 MiB per job)
        if client is None:  # DRY_RUN too: classifying still reads Graph metadata behind the same gate
            graph_client, problem, auth = _make_client(config, selected)
        config.state_paths.root.mkdir(parents=True, exist_ok=True)
        with Manifest(config.state_paths.db) as manifest:
            cycle = _Cycle(
                config,
                manifest,
                mode=mode,
                selected=selected,
                clock=clock,
                lock=lock,
                broke_stale=acquisition.broke_stale,
                client=graph_client,
                client_problem=problem,
                budget_bytes=budget_bytes,
                forced_paths=forced,
                accept_deletions=frozenset(accept_deletions),
                auth=auth,
                stale_backups=stale_backups,
                settle_inbox=settle_inbox,
                recordings=recordings,
            )
            return cycle.run()
    finally:
        if own_client and graph_client is not None:
            graph_client.close()
        lock.release()
