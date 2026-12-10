"""Default locations, the docs/ layout, the state-dir layout, and include/exclude glob matching."""

from __future__ import annotations

import contextlib
import functools
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

APP_NAME = "agentsync"

CLOUD_STORAGE_ROOT = Path("~/Library/CloudStorage")


def expand(path: str | Path) -> Path:
    """Expand ``~`` and return an absolute path (not resolved: symlinks are not followed). A ``~name`` form
    (anything starting with ``~`` that is neither ``~`` nor ``~/...``) raises
    :class:`agentsync.errors.AccountHomeError`: install.sh reads only ``~`` and ``~/`` as the home and refuses
    another account's, and expanduser raised a bare RuntimeError for a name with no account, which reached
    the CLI as "This is a bug" (B13 round 45 C2822, ruling 193)."""
    text = os.fspath(path)
    if text.startswith("~") and text != "~" and not text.startswith("~/"):
        from agentsync.errors import AccountHomeError  # noqa: PLC0415 - paths stays light

        raise AccountHomeError(text)
    p = Path(path).expanduser()
    return p if p.is_absolute() else Path.cwd() / p


def default_agent_context_dir() -> Path:
    """Return ``~/agent-context``, the parent of the default docs repo and sources.toml."""
    return expand("~/agent-context")


CONFIG_ENV = "AGENTSYNC_CONFIG"
"""Environment variable naming the sources.toml every command uses when ``--config`` is not given."""


CONFIG_BLANKS = " \t\n\r\v\f"
"""The six ASCII blanks (space, tab, LF, CR, VT, FF) trimmed from both ends of ``$AGENTSYNC_CONFIG``, by
:func:`default_config_path` and by scripts/install.sh's literal copy of this set, never ``str.strip()``'s
Unicode table or bash's locale-dependent ``[[:space:]]``: so no locale decides which file step 2 and a bare
sync read (B13 round 44 C2729, ruling 177)."""


def default_config_path() -> Path:
    """Return the default sources.toml path: ``$AGENTSYNC_CONFIG`` when set (scripts/install.sh honours the
    same variable, trimmed by the same :data:`CONFIG_BLANKS`), else ``~/agent-context/sources.toml``."""
    env = os.environ.get(CONFIG_ENV, "").strip(CONFIG_BLANKS)
    if env:
        return expand(env)
    return expand("~/agent-context/sources.toml")


def env_log_path(env: str, default: str) -> tuple[Path, str | None]:
    """The log file ``$env`` names, and None; else ``default``, and None. The value is trimmed of
    :data:`CONFIG_BLANKS` at both ends, never ``str.strip()``'s table, an empty one is unset, and ``~`` and
    ``~/`` are the home, as :func:`default_config_path` reads ``$AGENTSYNC_CONFIG`` and install.sh its copy
    of the set. A ``~name`` value (another account's home) is refused: the raw value is returned twice, the
    path unexpanded and never the default file, so a reader names it as a log it did not read. The one
    resolver of ``$AGENTSYNC_SETUP_LOG`` and ``$AGENTSYNC_FRICTION_LOG`` for the report and the loop, so the
    two never read different files (B13 round 48 C3468, ruling 228: the report stripped Unicode blanks and the
    loop none, so a padded value named two logs)."""
    raw = os.environ.get(env, "").strip(CONFIG_BLANKS)
    if not raw:
        return expand(default), None
    from agentsync.errors import AccountHomeError  # noqa: PLC0415 - paths stays light

    try:
        return expand(raw), None
    except AccountHomeError:
        return Path(raw), raw


def default_docs_repo() -> Path:
    """Return the default docs git repo (``~/agent-context/docs``), outside any cloud-synced path."""
    return default_agent_context_dir() / "docs"


def default_state_dir() -> Path:
    """Return the default machine-local state dir (manifest, cursors, lock, heartbeat)."""
    return expand(f"~/Library/Application Support/{APP_NAME}")


def default_cache_dir() -> Path:
    """Return the default converter cache root (rebuildable, never in git)."""
    return expand(f"~/Library/Caches/{APP_NAME}")


def default_log_dir() -> Path:
    """Return the default log dir used by the launchd agents."""
    return expand(f"~/Library/Logs/{APP_NAME}")


def is_under(path: Path, root: Path) -> bool:
    """Return True when ``path`` equals or lies beneath ``root`` (lexically, after ``expand``)."""
    p, r = expand(path), expand(root)
    return p == r or r in p.parents


def nearest_existing(path: Path) -> Path:
    """``path`` or its closest ancestor this account can see. A folder above it that refuses a search makes
    ``exists()`` raise PermissionError on Python 3.11, which ended the disk check in a generic "report it"
    FAIL that took status's NEXT from state_dir's, the person's; the walk steps past it to the folder that
    refuses, whose ``statvfs`` needs a search only of the folders above it (B13 round 22 Z73, Z3, Z34). Read
    through a link first, where it can be, so a state folder that links to another volume is measured there
    (lane B's reviewer: the walk stopped at the link's own folder, on the wrong volume). Here, not in doctor,
    since the loop's rule 1 reads it too (:func:`docs_repo_state`; B13 round 47 C3238)."""
    p = Path(os.path.realpath(expand(path)))
    while p != p.parent:
        try:
            if p.exists():
                break
        except OSError:
            pass
        p = p.parent
    return p


def dangling_link_above(path: Path) -> Path | None:
    """The first folder above ``path``, from ``/`` down, that is a link leading to nothing (a link to a path
    that does not exist, or a loop), else None: ``nearest_existing`` reads through it to its target's
    parent, so a docs path under ``~/agent-context -> nowhere`` read as creatable while ``mkdir`` stops on
    the link (B13 round 48 C3466, ruling 226). The link as typed, never its target."""
    for parent in reversed(expand(path).parents):
        try:
            if parent.is_symlink() and not parent.exists():
                return parent
        except OSError:  # a folder above that refuses a search: nearest_existing's to step past
            return None
    return None


DocsRepoState = Literal["creatable", "uncreatable", "not_a_folder", "folder", "git"]
"""Where the docs repo's path stands (:func:`docs_repo_state`)."""


def docs_repo_state(repo: Path) -> tuple[DocsRepoState, Path]:
    """Where the docs repo's path stands, the one reading doctor's docs_repo.git check and the loop's rule 1
    share, so status's NEXT sends the agent to add-source only where that check is ok (B13 round 47 C3238,
    ruling 211):

    - ``creatable``: nothing is there, not even a link, and the nearest existing path above it is a folder
      this account can write and search (add-source creates it);
    - ``uncreatable``: nothing is there, and that nearest existing path is not a folder (``~/agent-context``
      itself a file) or this account cannot write or search it, or a folder above it is a link to nothing
      (or a loop), given back as that link: add-source's mkdir stops on it, so it is no folder (B13 round 48
      C3466, ruling 226);
    - ``not_a_folder``: something is there, or a link (a dangling one too), and it is not a folder;
    - ``folder``: a folder, or a link to one, with no ``.git`` (add-source runs git init);
    - ``git``: a git repository.

    The path given back is that nearest existing path for the two missing states, else ``repo`` expanded."""
    repo = expand(repo)
    if not repo.exists() and not repo.is_symlink():
        dangling = dangling_link_above(repo)
        if dangling is not None:
            return "uncreatable", dangling
        anchor = nearest_existing(repo.parent)
        writable = anchor.is_dir() and os.access(anchor, os.W_OK | os.X_OK)
        return ("creatable" if writable else "uncreatable"), anchor
    if not repo.is_dir():
        return "not_a_folder", repo
    if (repo / ".git").exists():
        return "git", repo
    return "folder", repo


def cloud_storage_roots() -> tuple[Path, ...]:
    """``~/Library/CloudStorage``, also by the path it resolves to: a source path is stored resolved, so
    with a home reached through a symlink (``/tmp`` is ``/private/tmp``) only that form holds it.  Resolving
    touches only ``~/Library/CloudStorage`` and its ancestors, never anything inside a File Provider tree."""
    root = expand(CLOUD_STORAGE_ROOT)
    roots = {root}
    with contextlib.suppress(OSError, RuntimeError):  # 3.11 raises RuntimeError on a symlink loop
        roots.add(root.resolve())
    return tuple(sorted(roots))


def is_cloud_path(path: Path) -> bool:
    """Return True for any path under ``~/Library/CloudStorage`` (a File Provider tree), by either form of
    :func:`cloud_storage_roots`."""
    return any(is_under(path, r) for r in cloud_storage_roots())


def provider_link_resolved(path: Path) -> Path:
    """``path`` with its provider entry read through, when that direct child of ``~/Library/CloudStorage`` is
    a symlink to another provider folder there (``OneDrive-Link -> OneDrive-Contoso``): the same folder by
    its real name, for comparing two paths only, since a stored path keeps its link (B13 round 6 G39). One
    ``readlink`` of that entry: nothing inside a File Provider tree is touched and the target is not
    followed further, so no privacy prompt can hold it. Any other path, a link out of CloudStorage or to
    the root itself, and an entry that is no link or cannot be read: ``path`` as given (expanded)."""
    p = expand(path)
    roots = cloud_storage_roots()
    rel = cloud_relative(p)
    if rel is None or not rel.parts:
        return p
    root = next(r for r in roots if is_under(p, r))
    provider = root / rel.parts[0]
    try:
        target = Path(os.path.normpath(provider.parent / provider.readlink()))
    except OSError:  # not a link (EINVAL), or unreadable
        return p
    if target.parent not in roots:
        return p
    # In the form of the root that held ``path``: under a home reached through a link (``/tmp`` is
    # ``/private/tmp``) a link written in the other form names the same folder, and the two must compare
    # equal (B13 round 7 H34).
    return root.joinpath(target.name, *rel.parts[1:])


def same_folder(configured: Path, path: Path) -> bool:
    """Whether ``path`` (an existing folder) is the folder a source already has as ``configured``: the one
    answer to "is this the same folder" for add-source, :func:`agentsync.config.ensure_inbox`, the docs repo's
    inbox line and the setup report's overlap pairing (B13 round 42 C2318). macOS takes a name in any case
    and in either Unicode form for the same folder, so a path typed back in lower case (``Inbox`` beside
    ``inbox``), or with a composed é where the disk holds e and an accent, is not a second folder. Lexical
    equality first; then the key the manifest and the docs repo use for "the same path"
    (:func:`agentsync.slug.collision_key`), so nothing is read from disk unless the two names fold to one
    key; the file system then confirms it, so on a case-sensitive volume two folders that differ only in case
    stay two (and a configured folder that is gone is not the one that exists; any OSError is False). A
    folder stored through a link that is a provider entry in ~/Library/CloudStorage (``OneDrive-Link ->
    OneDrive-Contoso``) is compared by its real name, read with one readlink of that entry
    (:func:`provider_link_resolved`, B13 round 6 G39), so typing it by that name is not a second folder."""
    from agentsync.slug import collision_key  # noqa: PLC0415 - slug imports policy; paths stays light

    if configured == path:
        return True
    keys = [collision_key(str(provider_link_resolved(p))) for p in (configured, path)]
    if keys[0] != keys[1]:
        return False
    try:
        return configured.samefile(path)
    except OSError:
        return False


def cloud_relative(path: Path) -> PurePosixPath | None:
    """``path`` relative to the :func:`cloud_storage_roots` entry that holds it (its first part is the
    provider folder, ``OneDrive-Contoso``); None outside every one."""
    p = expand(path)
    for root in cloud_storage_roots():
        if is_under(p, root):
            return PurePosixPath(p.relative_to(root))
    return None


TEMPORARY_ROOTS = ("/tmp", "/private/tmp", "/var/folders", "/private/var/folders")
"""Where macOS keeps throwaway files: ``/tmp`` and the per-user ``$TMPDIR`` tree, each also by the path it
resolves to."""


def is_temporary(path: str | Path) -> bool:
    """Whether ``path`` (or what it resolves to) is one of :data:`TEMPORARY_ROOTS` or lies under one.  The
    setup report's run type (a home folder there is a sandbox run) and the skill's ``$CLAUDE_CONFIG_DIR``
    copy (:mod:`agentsync.skill`) both go by it."""
    candidates = {str(path)}
    with contextlib.suppress(OSError, RuntimeError):  # 3.11 raises RuntimeError on a symlink loop
        candidates.add(str(Path(path).resolve()))
    return any(c == p or c.startswith(p + "/") for c in candidates for p in TEMPORARY_ROOTS)


@dataclass(frozen=True, slots=True)
class StatePaths:
    """Every file agentsync keeps under its machine-local state dir (never inside docs/)."""

    root: Path

    @property
    def db(self) -> Path:
        """SQLite manifest + cursors (mode 0600)."""
        return self.root / "manifest.sqlite"

    @property
    def lock(self) -> Path:
        """Single-writer flock file."""
        return self.root / "agentsync.lock"

    @property
    def heartbeat(self) -> Path:
        """Liveness heartbeat JSON, one entry per source, written after every completed pass."""
        return self.root / "heartbeat.json"

    @property
    def token_cache_fallback(self) -> Path:
        """0600 MSAL token cache used ONLY when the Keychain is unavailable (logged)."""
        return self.root / "msal_token_cache.bin"

    @property
    def keychain_marker(self) -> Path:
        """msal-extensions' Keychain persistence 'location' (a signal file, holds no secret)."""
        return self.root / "msal_token_cache.keychain"

    @property
    def staging(self) -> Path:
        """Per-cycle scratch for materialised/downloaded bytes; emptied at cycle start."""
        return self.root / "staging"

    @property
    def teams_store(self) -> Path:
        """Per-channel message store the Teams arm rolls months up from."""
        return self.root / "teams"

    @property
    def logs(self) -> Path:
        """Log directory used when running outside launchd."""
        return self.root / "logs"


@dataclass(frozen=True, slots=True)
class DocsLayout:
    """The fixed layout of the docs/ git repo (design section 4.6)."""

    root: Path

    @property
    def mirror(self) -> Path:
        """Tier 1: generated, 1:1, never hand-edited."""
        return self.root / "mirror"

    @property
    def archive(self) -> Path:
        """``[governance] archive``: the last full page of every item a source deleted, kept searchable."""
        return self.root / "archive"

    @property
    def topics(self) -> Path:
        """Tier 2: agent-curated pages with pinned ``sources:``."""
        return self.root / "topics"

    @property
    def index_md(self) -> Path:
        """Root INDEX.md (llms.txt shape, <= 25 KB)."""
        return self.root / "INDEX.md"

    @property
    def readme_md(self) -> Path:
        """README.md: how the folder is built, its sources, retention owner."""
        return self.root / "README.md"

    @property
    def claude_md(self) -> Path:
        """Root CLAUDE.md (three lines)."""
        return self.root / "CLAUDE.md"

    @property
    def changelog_md(self) -> Path:
        """Generated index of the last 30 days of CHANGELOG sections."""
        return self.root / "CHANGELOG.md"

    @property
    def changelog_dir(self) -> Path:
        """Append-only monthly changelog files ``CHANGELOG/<yyyy-mm>.md``."""
        return self.root / "CHANGELOG"

    @property
    def depends_tsv(self) -> Path:
        """Generated page<TAB>source<TAB>pinned_sha<TAB>role."""
        return self.root / "DEPENDS.tsv"

    @property
    def synonyms_tsv(self) -> Path:
        """Hand-maintained term<TAB>expansion<TAB>owner."""
        return self.root / "SYNONYMS.tsv"

    @property
    def by_entity_tsv(self) -> Path:
        """Generated entity<TAB>page."""
        return self.root / "_index" / "by-entity.tsv"

    @property
    def sync_dir(self) -> Path:
        """``_sync/``: STATE.md (gitignored), QUARANTINE.tsv, STATE.snapshot.md."""
        return self.root / "_sync"

    @property
    def state_md(self) -> Path:
        """Working-tree-only status page the agent reads first (gitignored)."""
        return self.sync_dir / "STATE.md"

    @property
    def state_snapshot_md(self) -> Path:
        """Committed STATE snapshot, written only on a cycle that already has a content commit."""
        return self.sync_dir / "STATE.snapshot.md"

    @property
    def quarantine_tsv(self) -> Path:
        """Generated source_id<TAB>path<TAB>reason."""
        return self.sync_dir / "QUARANTINE.tsv"

    @property
    def manifest_dir(self) -> Path:
        """``_manifest/``: NDJSON shards only (one per source), committed."""
        return self.root / "_manifest"

    @property
    def gitignore(self) -> Path:
        """docs/.gitignore."""
        return self.root / ".gitignore"

    @property
    def gitattributes(self) -> Path:
        """docs/.gitattributes."""
        return self.root / ".gitattributes"

    def rel(self, path: Path) -> str:
        """Return ``path`` as a POSIX string relative to the docs repo root (raises ValueError outside it)."""
        return expand(path).relative_to(expand(self.root)).as_posix()


# ---------------------------------------------------------------------------------------------------------
# include / exclude globs
# ---------------------------------------------------------------------------------------------------------


def glob_strip(pattern: str) -> str:
    """Trim space, tab and newline around a glob, never ``\\r``: the macOS icon file is ``Icon\\r``."""
    return pattern.strip(" \t\n")


@functools.lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile one glob to a regex over POSIX relative paths."""
    pat = glob_strip(pattern)
    anchored = "/" in pat.rstrip("/")
    pat = pat.lstrip("/")
    if pat.endswith("/"):
        pat += "**"
    out: list[str] = []
    i = 0
    while i < len(pat):
        c = pat[i]
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pat.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            j = pat.find("]", i + 1)
            if j == -1:
                out.append(re.escape(c))
            else:
                body = pat[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    body = "".join(out)
    prefix = "" if anchored else "(?:.*/)?"
    # DOTALL: a folder or file name may hold a newline, and without it the `.*` of `**` and of the
    # unanchored prefix stops there, so `Private/` missed `Q3\nnotes/Private/x.docx` and published it
    # (exhaust 2026-12-10 F6).
    return re.compile(f"^{prefix}{body}$", re.IGNORECASE | re.DOTALL)


def glob_match(rel_path: str, pattern: str) -> bool:
    """Match one POSIX relative path against one glob (gitignore-like, case-insensitive).

    ``**`` spans directories, ``*``/``?`` stay within one segment, a pattern with no ``/`` matches the
    basename at any depth, a trailing ``/`` matches everything beneath that directory.
    """
    return _glob_regex(pattern).match(PurePosixPath(rel_path).as_posix()) is not None


def is_included(rel_path: str, include: Sequence[str], exclude: Sequence[str]) -> bool:
    """Return True if ``rel_path`` matches any include glob (empty include = all) and no exclude glob."""
    if include and not any(glob_match(rel_path, p) for p in include):
        return False
    return not any(glob_match(rel_path, p) for p in exclude)
