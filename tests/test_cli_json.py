"""The opt-in ``--json`` (cli-conventions B-5): one document on stdout for status, curate and sync, an error
as one JSON line on stderr with the ladder's unchanged exit code, and ``--version --json`` (U-B4); a document
for every other command, with the inspect command as ``next`` after a mutation (U-B5)."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import io
import json
import logging
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from agentsync import __version__, cli, clio, governance, loop
from agentsync.config import Config, load_config
from agentsync.graph import auth as graph_auth
from agentsync.graph import discover
from agentsync.graph.drive import DiscoveredScope
from agentsync.manifest import Manifest
from agentsync.model import SourceKind
from agentsync.ops import doctor
from test_cli import FakeAuth, _graph_config, _hold_and_queue_dlp
from test_contracts import CLI_SURFACE

_POSITIONALS = {"add-source": ["src"], "accept-deletions": ["src"], "adopt": ["src"], "purge": ["src"]}


@pytest.fixture
def initialised(tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]) -> Config:
    cfg = tmp_path / "ctx" / "sources.toml"
    assert cli.main(["add-source", str(local_source_dir), "--config", str(cfg)]) == cli.EXIT_OK
    capsys.readouterr()
    return load_config(cfg)


def test_status_json_is_one_document(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = str(initialised.config_path)
    human = cli.main(["status", "--config", cfg])
    capsys.readouterr()
    rc = cli.main(["status", "--config", cfg, "--json"])
    out, err = capsys.readouterr()
    assert rc == human
    assert "status" in json.loads(out)
    assert err == ""
    doc = json.loads(out)["status"]
    assert {"checks", "next", "waitingOnYou", "warnings"} <= set(doc)
    assert all(set(c) == {"id", "ok", "severity", "message", "fix"} for c in doc["checks"])
    assert all({"command", "argv", "when"} <= set(step) for step in doc["next"])


def test_a_config_error_is_one_json_line_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "sources.toml"
    cfg.write_text("this is [not toml\n", encoding="utf-8")
    rc = cli.main(["status", "--config", str(cfg), "--json"])
    out, err = capsys.readouterr()
    assert rc == 78
    assert out == ""
    assert len(err.splitlines()) == 1
    assert json.loads(err)["reason"] == "config_invalid"
    assert cli.main(["status", "--config", str(cfg)]) == 78  # the text run's code, and its line
    assert capsys.readouterr().err.startswith("configuration error: ")


@pytest.mark.parametrize("verb", sorted(CLI_SURFACE["visible"]))
def test_every_command_accepts_json(verb: str) -> None:
    args = cli.build_parser().parse_args([verb, *_POSITIONALS.get(verb, []), "--json"])
    assert args.json is True
    assert cli.build_parser().parse_args(["--json", verb, *_POSITIONALS.get(verb, [])]).json is True


def test_version_json_is_one_document(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version", "--json"]) == cli.EXIT_OK
    out, err = capsys.readouterr()
    assert json.loads(out) == {"version": __version__} and len(out.splitlines()) == 1
    assert err == ""
    assert cli.main(["--version", "--json", "--help"]) == cli.EXIT_OK  # --help wins (R086)
    assert capsys.readouterr().out.startswith("usage: agentsync")
    assert cli.main(["--version"]) == cli.EXIT_OK
    assert capsys.readouterr().out == f"agentsync {__version__}\n"


@pytest.mark.parametrize("fields", [["--fields", "version"], ["--fields=version"]])
def test_version_json_keeps_its_one_field(fields: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--version", "--json", *fields]) == cli.EXIT_OK
    assert json.loads(capsys.readouterr().out) == {"version": __version__}


@pytest.mark.parametrize("raw", ["bogus", "version,bogus", ""])
def test_version_json_refuses_an_unknown_field(raw: str, capsys: pytest.CaptureFixture[str]) -> None:
    """B13 round 39: ``--version --json --fields bogus`` printed the document and exited 0, as argparse never
    sees a --version run; it is the usage refusal every command gives, naming ``version`` as the valid one."""
    assert cli.main(["--version", "--json", "--fields", raw]) == cli.EXIT_USAGE
    out, err = capsys.readouterr()
    assert out == ""
    doc = json.loads(err)
    assert doc["reason"] == "usage" and doc["message"].endswith("valid fields: version"), doc


@pytest.mark.parametrize("verb", ["status", "curate", "sync"])
def test_no_ansi_and_clean_streams_in_json(
    verb: str, initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main([verb, "--config", str(initialised.config_path), "--json"])
    out, err = capsys.readouterr()
    assert "\x1b" not in out and "\x1b" not in err
    assert len(out.splitlines()) == 1
    doc = json.loads(out)
    assert rc == cli.EXIT_OK, err
    assert err == ""
    if verb == "sync":
        assert doc["outcome"] in ("committed", "unchanged")
        assert {"id", "mode", "commit", "sources"} <= set(doc["run"])
    if verb == "curate":
        assert isinstance(doc["findings"], list)


def _human(argv: Sequence[str], capsys: pytest.CaptureFixture[str]) -> int:
    rc = cli.main(list(argv))
    capsys.readouterr()
    return rc


def _doc(argv: Sequence[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any], str]:
    """The run's code, its one document and its stderr."""
    rc = cli.main([*argv, "--json"])
    out, err = capsys.readouterr()
    assert len(out.splitlines()) == 1, (out, err)
    return rc, json.loads(out), err


def _error(argv: Sequence[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    """The run's code and its one error line: nothing on stdout."""
    rc = cli.main([*argv, "--json"])
    out, err = capsys.readouterr()
    assert out == "" and len(err.splitlines()) == 1, (out, err)
    return rc, json.loads(err)


def _synced(initialised: Config, capsys: pytest.CaptureFixture[str]) -> str:
    cfg = str(initialised.config_path)
    assert _human(["sync", "--config", cfg], capsys) == cli.EXIT_OK
    return cfg


def test_hold_json_shape(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    base = ["hold", "--config", str(initialised.config_path)]
    assert _human([*base, "--list"], capsys) == cli.EXIT_OK
    assert _doc([*base, "--list"], capsys) == (cli.EXIT_OK, {"holds": [], "pagination": {"next": None}}, "")
    setting = [*base, "all", "--reason", "litigation", "--owner", "Contoso Legal"]
    assert _human(setting, capsys) == cli.EXIT_OK
    rc, doc, err = _doc(setting, capsys)
    assert rc == cli.EXIT_OK and err == ""
    assert (
        doc["outcome"] == "created"
        and doc["hold"]["scope"] == "all"
        and doc["hold"]["owner"] == "Contoso Legal"
    )
    assert "hold --list --config " in doc["next"][0]["command"] and doc["next"][0]["argv"][1:3] == [
        "hold",
        "--list",
    ]
    rc, doc, err = _doc([*base, "--list"], capsys)
    assert [h["scope"] for h in doc["holds"]] == ["all"] and doc["pagination"] == {"next": None}
    release = [*base, "all", "--release", "--owner", "Contoso Legal"]
    rc, doc, err = _doc(release, capsys)
    assert (rc, doc["outcome"], err) == (cli.EXIT_OK, "released", "")
    assert _human(release, capsys) == cli.EXIT_FAILED  # nothing left to release
    assert _error(release, capsys)[0] == cli.EXIT_FAILED
    rc, error = _error([*base, "--list", "all"], capsys)  # a handler's own usage refusal
    assert (rc, error["reason"]) == (cli.EXIT_USAGE, "usage")


def test_purge_json_shape(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _synced(initialised, capsys)
    with Manifest(initialised.state_paths.db) as m:
        sid = next(r.stable_id for r in m.iter_items("source") if r.rel_path == "projects/sample.txt")
    dry = ["purge", f"id={sid}", "--source", "source", "--dry-run", "--config", cfg]
    human = _human(dry, capsys)
    rc, doc, err = _doc(dry, capsys)
    assert rc == human == cli.EXIT_OK and err == ""
    assert doc["outcome"] == "planned" and doc["purge"]["dryRun"] is True
    assert doc["purge"]["docsPaths"] == ["mirror/source/projects/sample.txt.md"]
    rc, doc, err = _doc([*dry[:-3], "--reason", "erasure-request", "--config", cfg], capsys)  # a tmp repo
    assert (rc, doc["outcome"], doc["purge"]["verified"], err) == (cli.EXIT_OK, "purged", True, "")
    assert "status" in doc["next"][0]["argv"]
    rc, error = _error(["purge", "--config", cfg], capsys)
    assert (rc, error["reason"]) == (cli.EXIT_USAGE, "usage")


def test_purge_queue_json_shape(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _synced(initialised, capsys)
    queue = ["purge", "--queue", "--dry-run", "--config", cfg]
    empty = {"succeeded": 0, "failed": 0, "skipped": 0, "unknown": 0}
    assert _human(queue, capsys) == cli.EXIT_OK
    rc, doc, err = _doc(queue, capsys)
    assert (rc, doc["results"], doc["summary"], err) == (cli.EXIT_OK, [], empty, "")
    with Manifest(initialised.state_paths.db) as m:
        sid = next(r.stable_id for r in m.iter_items("source") if r.rel_path == "projects/sample.txt")
    selector = governance.PurgeSelector(stable_id=sid, source_id="source")
    assert governance.enqueue_purge(initialised.state_paths.root, selector, governance.PurgeReason.OPERATOR)
    rc, doc, err = _doc(queue, capsys)
    assert rc == cli.EXIT_OK and err == ""
    assert [r["outcome"] for r in doc["results"]] == ["planned"] and doc["summary"]["succeeded"] == 1
    assert doc["queued"] == 1 and "error" not in doc["results"][0]


def test_compact_history_json_shape(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _synced(initialised, capsys)
    argv = ["compact-history", "--dry-run", "--config", cfg]
    human = _human(argv, capsys)
    rc, doc, err = _doc(argv, capsys)
    assert rc == human == cli.EXIT_OK and err == ""
    assert doc["outcome"] == "planned" and {"cutoff", "squashed", "kept", "verified"} <= set(
        doc["compaction"]
    )


def test_a_guard_stop_is_one_json_line(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    """``_lost_state_stop``: a state folder that is a file stops compact-history before it reads anything."""
    cfg = str(initialised.config_path)
    root = initialised.state_paths.root
    shutil.rmtree(root)
    root.write_text("", encoding="utf-8")
    human = _human(["compact-history", "--config", cfg], capsys)
    rc, error = _error(["compact-history", "--config", cfg], capsys)
    assert rc == human == cli.EXIT_FAILED
    assert error["reason"] == "state_misplaced" and "status" in error["next"][0]["argv"]


def test_offboard_json_shape(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fake_run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(list(argv), 0, "", "")  # the real Keychain is untouched

    monkeypatch.setattr(governance, "_run", fake_run)
    cfg = _synced(initialised, capsys)
    human = _human(["offboard", "--config", cfg], capsys)
    rc, doc, err = _doc(["offboard", "--config", cfg], capsys)  # no --confirm: a plan, nothing removed
    assert rc == human == cli.EXIT_OK and err == ""
    assert doc["outcome"] == "planned" and doc["removed"] == [] and doc["errors"] == []
    assert {"kind", "exists", "location", "action"} == set(doc["locations"][0])
    wrong = ["offboard", "--confirm", "/nope", "--config", cfg]
    assert _human(wrong, capsys) == cli.EXIT_FAILED
    rc, error = _error(wrong, capsys)
    assert (rc, error["reason"], error["status"]) == (
        cli.EXIT_FAILED,
        "confirmation_required",
        "action_required",
    )
    assert error["next"][0]["argv"][1:3] == ["offboard", "--confirm"]


def test_add_source_json_shape(
    initialised: Config, tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = str(initialised.config_path)
    again = ["add-source", str(local_source_dir), "--config", cfg]
    human = _human(again, capsys)
    rc, doc, err = _doc(again, capsys)
    assert rc == human == cli.EXIT_OK and err == ""
    assert doc["outcome"] == "unchanged" and doc["source"]["id"] == "source"
    other = tmp_path / "notes"
    other.mkdir()
    rc, doc, err = _doc(["add-source", str(other), "--config", cfg], capsys)
    assert (rc, doc["outcome"], err) == (cli.EXIT_OK, "created", "")
    assert set(doc["source"]) == {"id", "path"} and "status" in doc["next"][0]["argv"]
    missing = ["add-source", str(tmp_path / "gone"), "--config", cfg]
    assert _human(missing, capsys) == cli.EXIT_USAGE
    rc, error = _error(missing, capsys)
    assert (rc, error["reason"]) == (cli.EXIT_USAGE, "usage")


def test_accept_deletions_json_shape(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _synced(initialised, capsys)
    argv = ["accept-deletions", "source", "--config", cfg]
    human = _human(argv, capsys)
    rc, doc, err = _doc(argv, capsys)
    assert rc == human == cli.EXIT_OK and err == ""
    assert doc["source"] == {"id": "source"} and doc["outcome"] in ("committed", "unchanged")
    assert doc["run"]["mode"] == "reconcile" and "status" in doc["next"][0]["argv"]


def test_adopt_json_shape(initialised: Config, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = str(initialised.config_path)
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
        (tmp_path / name / f"{name.title()}.md").write_text(
            f"# {name}\n\nWritten by hand.\n", encoding="utf-8"
        )
    human = _human(["adopt", str(tmp_path / "first"), "--config", cfg], capsys)
    rc, doc, err = _doc(["adopt", str(tmp_path / "second"), "--config", cfg], capsys)
    assert rc == human == cli.EXIT_OK and err == ""
    assert (doc["pages"], doc["outcome"]) == (["topics/Second.md"], "created")


def test_whoami_json_shape(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(graph_auth, "MsalAuth", FakeAuth)
    FakeAuth.calls, FakeAuth.blocked = [], False
    cfg = _graph_config(initialised)
    human = _human(["whoami", "--config", cfg], capsys)
    rc, doc, err = _doc(["whoami", "--config", cfg], capsys)
    assert rc == human == cli.EXIT_OK and err == ""
    assert doc["account"]["signedIn"] is True and doc["account"]["username"] == "ada@contoso.com"
    assert doc["account"]["method"] == "broker" and doc["account"]["scopes"] == ["User.Read"]


def test_discover_json_shape(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(graph_auth, "MsalAuth", FakeAuth)
    cfg = _graph_config(initialised)
    scope = DiscoveredScope(SourceKind.GRAPH_DRIVE, "OneDrive", "b!abc", None, None, "your OneDrive")
    denied = discover.DiscoveryFailure("/me/joinedTeams", 403, "Forbidden", "ask IT for Team.ReadBasic.All")

    def fake_discover(client: Any, *, known: Any = ()) -> discover.DiscoveryReport:
        return discover.DiscoveryReport((scope,), (denied,))

    monkeypatch.setattr(discover, "discover_sources", fake_discover)
    human = _human(["discover", "--config", cfg], capsys)
    rc, doc, err = _doc(["discover", "--config", cfg], capsys)
    assert rc == human == cli.EXIT_FAILED and err == ""  # incomplete: the failures ride in the document
    assert doc["scopes"][0]["driveId"] == "b!abc" and "[[source]]" in doc["toml"]
    assert doc["complete"] is False and doc["failures"][0]["status"] == 403


def _strings(value: object) -> list[str]:
    """Every string a JSON value holds, keys aside."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


@pytest.mark.parametrize("case", ["a missing source folder", "a lost hold and queue"])
def test_status_document_points_at_checks_entries_by_id_c1448(
    initialised: Config, tmp_path: Path, local_source_dir: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """B13 round 38 C1448 (ruling 128): ``status --json``'s next, waitingOnYou and warnings carried the text
    view's pointers at a [FAIL] line "below", which a document does not have. The document names the checks
    entry by its id, the person's form keeping "not a step for the agent", while the text view keeps its own
    words byte for byte."""
    cfg = str(initialised.config_path)
    if case == "a missing source folder":
        gone = tmp_path / "Contoso Board"
        shutil.copytree(local_source_dir, gone)
        assert cli.main(["add-source", str(gone), "--config", cfg]) == cli.EXIT_OK
        _synced(initialised, capsys)
        shutil.rmtree(gone)
    else:
        cfg, root, _page = _hold_and_queue_dlp(initialised, capsys)
        governance.governance_dir(root).rename(root / "governance.kept")
    capsys.readouterr()
    assert cli.main(["status", "--config", cfg]) == cli.EXIT_FAILED
    text = capsys.readouterr().out
    rc, doc, _err = _doc(["status", "--config", cfg], capsys)
    assert rc == cli.EXIT_FAILED
    said = _strings({k: doc["status"][k] for k in ("next", "waitingOnYou", "warnings")})
    assert said and not [s for s in said if "below" in s], said
    failed = {c["id"] for c in doc["status"]["checks"] if not c["ok"] and c["severity"] == "error"}
    lead = doc["status"]["next"][0]["when"]
    assert lead.startswith("the ") and lead.split(" ", 2)[1] in failed, lead
    persons = "its fix in its checks entry is the person's, not a step for the agent: show it to them"
    assert lead.endswith(persons), lead
    assert "[FAIL] line below is the person's, not a step for the agent" in text, text
    if case == "a lost hold and queue":
        (wait,) = doc["status"]["waitingOnYou"]
        assert wait.endswith("the governance.hold entry in checks gives the person's fix"), wait
        assert "the governance.hold [FAIL] line below gives the person's fix" in text, text


@pytest.mark.parametrize(
    ("text", "entry"),
    [
        (doctor.TCC_LINES_BELOW, doctor.TCC_LINES_DOC),
        (doctor.TCC_RESULTS_ABOVE, doctor.TCC_RESULTS_DOC),
    ],
)
def test_status_documents_tcc_message_points_at_checks_entries_c1657(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    text: str,
    entry: str,
) -> None:
    """B13 round 39 C1657 with C1664's H3 (ruling 128): C1448 mapped the loop's pointers at a line "below",
    but ``status --json``'s checks entries took each detail verbatim, so the ok ``tcc`` entry still said
    ``the launcher and tcc.* lines below report it`` (or, inside the LaunchAgent, ``results above``), lines a
    document does not have. The checks message names the entries in checks; doctor's detail and the text
    view keep their words byte for byte."""
    tcc = doctor._ok("tcc", f"cloud roots were listed with this terminal's grants; it needs its own {text}")
    real = cli._status_checks
    monkeypatch.setattr(cli, "_status_checks", lambda *a, **k: [*real(*a, **k), tcc])
    cfg = str(initialised.config_path)
    capsys.readouterr()
    cli.main(["status", "--config", cfg])
    view = capsys.readouterr().out
    assert [ln for ln in view.splitlines() if ln.startswith("[ok  ] tcc ") and ln.endswith(tcc.detail)], view
    _rc, doc, _err = _doc(["status", "--config", cfg], capsys)
    (message,) = [c["message"] for c in doc["status"]["checks"] if c["id"] == "tcc"]
    assert message == tcc.detail.replace(text, entry) and message.endswith(entry), message
    messages = [c["message"] for c in doc["status"]["checks"]]
    assert not [m for m in messages if " below" in m or " above" in m], messages
    st = cli._Status((), "", (tcc,), (), ())
    assert any(ln.endswith(text) for ln in st.lines()) and tcc.detail.endswith(text)


def test_a_next_command_with_a_placeholder_has_no_argv_c1444(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 38 C1444 (ruling 128): with no docs repo, status's NEXT quotes `add-source "<folder>"`, and
    the document's argv carried the placeholder as the folder, so a caller that ran ``next[0].argv`` as given
    added a folder named ``<folder>``. A command holding a ``<placeholder>`` keeps its text, with argv []."""
    cfg = str(initialised.config_path)
    shutil.rmtree(initialised.docs_repo)
    capsys.readouterr()
    cli.main(["status", "--config", cfg, "--json"])
    doc = json.loads(capsys.readouterr().out)["status"]
    (step,) = [s for s in doc["next"] if s["command"] and "add-source" in s["command"]]
    assert "'<folder>'" in step["command"] and step["argv"] == [], step  # single-quoted since C3722
    assert cli._step("run `~/.local/bin/agentsync sync` now")["argv"][1:] == ["sync"]
    assert cli._step("no command here") == {"command": None, "argv": [], "when": "no command here"}


@pytest.mark.parametrize("how", ["damaged JSON", "a folder"])
def test_a_governance_files_stop_has_one_reason_wherever_it_is_met_c1446(
    initialised: Config, capsys: pytest.CaptureFixture[str], how: str
) -> None:
    """B13 round 38 C1446 (ruling 128): the same holds.json gave ``state_misplaced`` where a command's guard
    met it (``_not_a_file_stop``) and ``governance_unreadable`` where the except-ladder did, with different
    messages. A governance file's stop is ``governance_unreadable`` wherever it is met, its message the
    ladder's (no ``error: state:`` head); a lock that is not a file stays ``state_misplaced``."""
    cfg = _synced(initialised, capsys)
    holds = governance._holds_file(initialised.state_paths.root)
    if how == "a folder":
        holds.unlink(missing_ok=True)
        holds.mkdir(parents=True)
    else:
        holds.parent.mkdir(parents=True, exist_ok=True)
        holds.write_text("{not json", encoding="utf-8")
    seen: set[tuple[str, str]] = set()
    for argv in (["sync"], ["purge", "--queue", "--dry-run"], ["hold", "--list"]):
        rc, error = _error([*argv, "--config", cfg], capsys)
        assert rc != cli.EXIT_OK, argv
        assert error["reason"] == "governance_unreadable", (argv, error)
        assert not error["message"].startswith("error:"), (argv, error)
        seen.add((error["reason"], error["message"]))
    assert len(seen) == 1, seen


@pytest.mark.parametrize("verb", sorted(CLI_SURFACE["visible"]))
def test_the_json_help_is_true_under_every_command_c1445(
    verb: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 38 C1445 (ruling 128): ``--json``'s help, shown under every command, said "status, curate and
    sync print one JSON document", false under hold, purge, offboard and the rest, which print theirs. It now
    names no command: the result is one document where the command has one, an error one line on stderr."""
    assert cli.main([verb, "--help"]) == 0
    shown = " ".join(capsys.readouterr().out.split())  # argparse wraps help text
    assert " ".join(cli.JSON_HELP.split()) in shown, shown
    assert not any(f" {v} " in f" {cli.JSON_HELP} " for v in CLI_SURFACE["visible"]), cli.JSON_HELP


@pytest.mark.parametrize(
    "flags",
    [[], ["--device-code"], ["--no-open"], ["--device-code", "--no-open"]],
    ids=["browser", "device code", "no open", "device code no open"],
)
@pytest.mark.parametrize("verb", [["graph", "login"], ["login"]], ids=["graph login", "login"])
def test_login_under_json_is_a_usage_error_before_any_sign_in_c1441(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    verb: list[str],
) -> None:
    """B13 round 38 C1441 with C1485 (ruling 128, makes worse True): ``graph login --json`` sent the device
    code and the no-browser URL through text output JSON mode keeps quiet, then waited on a sign-in nobody
    could make. Printing the steps on stderr would break the one error line a --json caller reads, so login
    under --json is a usage error before MsalAuth is built: empty stdout, one error line, exit 2, a ``next``
    without --json that keeps --device-code and the config. logout keeps its one document. B13 round 40 C1842
    with C1883: the next step dropped --no-open, so following it ran the broker and a browser the person had
    opted out of; it keeps --device-code, --no-open and the config, in that order, for both verbs."""
    built: list[object] = []

    class Refused(FakeAuth):
        def __init__(self, settings: Any) -> None:
            built.append(settings)
            super().__init__(settings)

    monkeypatch.setattr(graph_auth, "MsalAuth", Refused)
    FakeAuth.calls, FakeAuth.blocked = [], False
    cfg = _graph_config(initialised)
    rc, error = _error([*verb, *flags, "--config", cfg], capsys)
    assert rc == cli.EXIT_USAGE and built == [] and FakeAuth.calls == [], (rc, built)
    assert error["reason"] == "usage" and error["message"] == cli.LOGIN_NEEDS_TEXT, error
    (step,) = error["next"]
    assert step["argv"][1:] == ["graph", "login", *flags, "--config", cfg], step
    assert "--json" not in step["command"], step
    rc, doc, err = _doc(["logout", "--config", cfg], capsys)
    assert rc == cli.EXIT_OK and doc == {"outcome": "signed_out"} and err == "", (doc, err)
    assert cli.main([*verb, "--config", cfg]) == cli.EXIT_OK  # without --json the person signs in
    assert "signing in through the macOS broker" in capsys.readouterr().out


def test_a_sync_the_land_gate_blocks_is_blocked_with_its_findings_and_no_text_log_c1484(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 38 C1484 (ruling 128): JSON mode kept agentsync's text log handler, so a sync the land gate
    blocked wrote two timestamped text lines on stderr and a document saying ``unchanged`` with no reason.
    No text handler is attached under --json: the WARNING and ERROR records are in the document's
    ``warnings``, and the outcome is ``blocked`` with the blocking findings in curate's shape."""
    cfg = _synced(initialised, capsys)
    page = initialised.docs_repo / "mirror" / "source" / "projects" / "sample.txt.md"
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    rc, doc, err = _doc(["sync", "--config", cfg], capsys)
    assert rc == cli.EXIT_FAILED and err == "", err
    assert doc["outcome"] == "blocked" and doc["run"]["commit"] is None, doc
    (finding,) = doc["findings"]
    assert set(finding) == {"code", "path", "message", "blocking"} and finding["blocking"] is True, finding
    assert finding["code"] == "FRONTMATTER" and finding["path"].endswith("sample.txt.md"), finding
    logged = [w for w in doc["warnings"] if "logger" in w]
    assert {(w["level"], w["logger"]) for w in logged} >= {
        ("warning", "agentsync.lints"),
        ("error", "agentsync.cycle"),
    }
    assert any("land gate blocked the commit" in w["message"] for w in logged), logged


def test_a_sync_that_fails_after_the_land_gate_passed_is_failed_with_its_finding_c3447(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 48 C3447 with C3416, ruling 222: sync --json keyed its outcome on a blocking finding, so a
    commit that raised after the land gate passed read ``blocked``, the gate's word. It is ``failed``, the
    CYCLE finding kept in ``findings``, exit 1; a gate block stays ``blocked`` (test above)."""
    from agentsync import gitops  # noqa: PLC0415
    from agentsync.errors import GitError  # noqa: PLC0415

    cfg = _synced(initialised, capsys)
    sample = initialised.sources[0].path
    assert sample is not None
    (sample / "projects" / "sample.txt").write_text("changed before a failed commit\n", encoding="utf-8")

    def locked(*_a: object, **_k: object) -> None:
        raise GitError(["commit"], 128, "fatal: database is locked")

    monkeypatch.setattr(gitops, "commit_cycle", locked)
    rc, doc, _err = _doc(["sync", "--config", cfg], capsys)
    assert rc == cli.EXIT_FAILED, doc
    assert doc["outcome"] == "failed" and doc["run"]["commit"] is None, doc
    (finding,) = doc["findings"]
    assert finding["code"] == "CYCLE" and finding["blocking"] is True, finding
    assert "database is locked" in finding["message"], finding
    # B13 round 48 C3409: the document's step is the failure's, naming its findings, the sync its command
    (step,) = doc["next"]
    assert step["when"].startswith(
        "this sync failed before its commit landed (the BLOCKING CYCLE line in this document's findings): "
    ), step
    assert step["command"] == "~/.local/bin/agentsync sync" and step["argv"][1:] == ["sync"], step


def test_a_sync_whose_cycle_failed_after_its_commit_landed_is_failed_with_the_commit_c3614(
    initialised: Config, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """B13 round 49 C3614 with C3642, ruling 239: a raise after the commit landed read ``run.commit`` null and
    a step saying the commit never landed. The outcome is ``failed`` (the cycle raised), ``run.commit`` the
    sha that landed, the CYCLE finding kept, and ``next`` the landed-then-failed step, as the text NEXT."""
    from agentsync import gitops  # noqa: PLC0415
    from agentsync.errors import GitError  # noqa: PLC0415

    cfg = _synced(initialised, capsys)
    sample = initialised.sources[0].path
    assert sample is not None
    (sample / "projects" / "sample.txt").write_text("changed before a failed tag\n", encoding="utf-8")

    def locked(*_a: object, **_k: object) -> None:
        raise GitError(["tag"], 128, "fatal: cannot lock ref 'refs/tags/published'")

    monkeypatch.setattr(gitops, "tag_published", locked)
    rc, doc, _err = _doc(["sync", "--config", cfg], capsys)
    repo = str(initialised.docs_repo)
    head = subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert rc == cli.EXIT_FAILED, doc
    assert doc["outcome"] == "failed" and doc["run"]["commit"] == head, doc
    (finding,) = doc["findings"]
    assert finding["code"] == "CYCLE" and "cannot lock ref" in finding["message"], finding
    (step,) = doc["next"]
    assert step["when"].startswith(
        f"this sync's commit {head[:12]} landed, then the sync failed (the BLOCKING CYCLE line in this "
        "document's findings): "
    ), step
    assert step["command"] == "~/.local/bin/agentsync sync", step


def test_a_blocked_sync_json_gives_the_gate_step_with_a_shell_argv_then_the_sync_c3410(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 48 C3410 with C3446, ruling 223 (makes worse True for feeding the text line through _step):
    a blocked sync --json gave the loop's step as ``next``. It gives the gate's step, naming the document's
    findings, never ``the BLOCKING lines above``; the checkout's argv is ``/bin/sh -c`` (``(umask`` is no
    program), and the sync follows as a second entry. The outcome stays ``blocked`` with its findings."""
    cfg = _synced(initialised, capsys)
    page = initialised.docs_repo / "mirror" / "source" / "projects" / "sample.txt.md"
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    rc, doc, _err = _doc(["sync", "--config", cfg], capsys)
    assert rc == cli.EXIT_FAILED and doc["outcome"] == "blocked" and doc["findings"], doc
    gate, then = doc["next"]
    assert gate["when"].startswith(
        "the land gate blocked this sync's commit (1 blocking finding, the BLOCKING lines in this document's "
        "findings): "
    ), gate
    assert "lines above" not in gate["when"], gate
    assert gate["command"].startswith("(umask 077 && git --literal-pathspecs -C "), gate
    assert gate["argv"] == ["/bin/sh", "-c", gate["command"]], gate
    assert then["command"] == "~/.local/bin/agentsync sync" and then["argv"][1:] == ["sync"], then
    assert all(not s["argv"] or not s["argv"][0].startswith("(") for s in doc["next"]), doc["next"]


def test_a_hand_edited_page_whose_name_holds_backticks_gives_its_whole_checkout_as_argv_c3612_c3644(
    initialised: Config, local_source_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3612 with C3644, ruling 239: slugify keeps a backtick, so a source file named
    ``Contoso `draft` plan.txt`` is the page ``contoso-`draft`-plan.txt.md``; after a hand edit, sync --json's
    ``next`` read the first backtick span of the whole step, ``['/bin/sh', '-c', 'draft']``, and the
    checkout was cut at the page's backtick. The argv is the finding's own command, whole, its backtick
    written ``\\140`` inside ``$'...'``, and running it puts the page back so the next sync exits 0; the text
    step names the page in a longer fence and its command span is that same command. Status's JSON after
    the block names no ``draft`` argv."""
    shutil.copy2(
        local_source_dir / "projects" / "sample.txt",
        local_source_dir / "projects" / "Contoso `draft` plan.txt",
    )
    cfg = _synced(initialised, capsys)
    repo = initialised.docs_repo
    page = repo / "mirror" / "source" / "projects" / "contoso-`draft`-plan.txt.md"
    committed = page.read_bytes()
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    rc, doc, _err = _doc(["sync", "--config", cfg], capsys)
    assert rc == cli.EXIT_FAILED and doc["outcome"] == "blocked", doc
    gate, then = doc["next"]
    rel = "mirror/source/projects/contoso-`draft`-plan.txt.md"
    word = "$'mirror/source/projects/contoso-\\140draft\\140-plan.txt.md'"
    assert gate["command"] == (
        f"(umask 077 && git --literal-pathspecs -C {doctor._shell_path(repo)} checkout HEAD -- {word})"
    ), gate
    assert gate["argv"] == ["/bin/sh", "-c", gate["command"]], gate
    assert f"``{rel}``: " in gate["when"] and f"`{gate['command']}`" in gate["when"], gate
    assert then["command"] == "~/.local/bin/agentsync sync" and then["argv"][1:] == ["sync"], then
    subprocess.run(gate["argv"], check=True)
    assert page.read_bytes() == committed
    rc, doc, _err = _doc(["status", "--config", cfg], capsys)
    steps = doc["status"]["next"]
    assert steps and all("draft" not in arg for step in steps for arg in step["argv"]), steps
    rc, doc, _err = _doc(["sync", "--config", cfg], capsys)
    assert rc == cli.EXIT_OK and doc["outcome"] == "unchanged", doc  # the checkout left nothing to land


def test_a_blocking_symlink_under_a_backticked_folder_gives_one_null_step_and_no_sync_c3644(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3644, ruling 239: a symlink at ``topics/a`touch X`/link`` has no fix, yet sync --json's
    ``next`` was ``['/bin/sh', '-c', 'touch X']`` and then a sync that blocks again. It is one entry, a null
    command and an empty argv, its step ending in the no-fix words."""
    cfg = _synced(initialised, capsys)
    folder = initialised.docs_repo / "topics" / "a`touch X`"
    folder.mkdir(parents=True)
    (folder / "link").symlink_to("../../README.md")
    rc, doc, _err = _doc(["sync", "--config", cfg], capsys)
    assert rc == cli.EXIT_FAILED and doc["outcome"] == "blocked", doc
    (step,) = doc["next"]
    assert step["command"] is None and step["argv"] == [], step
    assert step["when"].endswith(loop.LAND_GATE_NO_FIX), step
    assert not (initialised.docs_repo / "X").exists()


def _held_doc(config: Config, report: Any, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    """The document sync --json emits for ``report``."""
    capsys.readouterr()
    clio.set_json(True)
    try:
        cli._sync_document(config, report)
    finally:
        clio.set_json(False)
    doc: dict[str, Any] = json.loads(capsys.readouterr().out)
    return doc


def test_a_held_steps_next_never_reads_a_command_out_of_a_name_in_its_text_c3612(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 49 C3612, ruling 239: ``_held_next`` searched the whole step for its first backtick span, so
    a CYCLE message naming ``Contoso `open -a Calculator` notes`` gave ``['/bin/sh', '-c', 'open -a
    Calculator']``, and a source_id finding quoting page content did the same and added a sync. A failed
    cycle's ``next`` is the sync alone, from loop.BIN; a finding with no command is one null entry, no
    sync."""
    from agentsync.model import CycleMode, CycleReport, LintFinding  # noqa: PLC0415

    cycle = LintFinding(
        "CYCLE",
        "-",
        "cycle failed: [Errno 1] Operation not permitted: '/Users/x/Contoso `open -a Calculator` notes'",
    )
    failed = CycleReport(
        run_id=4,
        mode=CycleMode.POLL,
        sources=(),
        changes=(),
        commit_sha=None,
        lint_findings=(cycle,),
        cycle_failed=True,
    )
    (step,) = _held_doc(initialised, failed, capsys)["next"]
    assert step["command"] == "~/.local/bin/agentsync sync", step
    assert step["argv"] == cli._argv("~/.local/bin/agentsync sync"), step
    assert step["when"].startswith("this sync failed before its commit landed"), step
    quoted = LintFinding(
        "FRONTMATTER",
        "mirror/contoso/a.md",
        "source_id 'contoso`open -a Calculator`' does not match the mirror/<id>/ dir",
    )
    blocked = dataclasses.replace(failed, lint_findings=(quoted,), cycle_failed=False, land_gate_blocked=True)
    (step,) = _held_doc(initialised, blocked, capsys)["next"]
    assert step["command"] is None and step["argv"] == [], step
    assert step["when"].endswith(loop.LAND_GATE_NO_FIX), step


def test_sync_json_verbose_writes_each_log_record_as_json_c1484(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 38 C1484: ``sync --json -v`` wrote its INFO records as text on stderr. With -v each record
    is one JSON object of its own on stderr, stdout still one document."""
    cfg = str(initialised.config_path)
    rc, doc, err = _doc(["sync", "--config", cfg, "-v"], capsys)
    assert rc == cli.EXIT_OK and doc["outcome"] == "committed", doc
    lines = err.splitlines()
    assert lines, "with -v the run logs"
    records = [json.loads(line) for line in lines]
    assert all(set(r) == {"level", "logger", "time", "message"} for r in records), records
    assert any(r["level"] == "info" and r["logger"].startswith("agentsync.") for r in records), records


def test_an_error_line_after_a_warning_is_the_one_stderr_line_c1484(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """B13 round 38 C1484: a WARNING logged before an error under --json joins the error line's ``warnings``,
    which stays the last and only line on stderr."""
    clio.set_json(True)
    try:
        cli._setup_logging(0)
        logging.getLogger("agentsync.cycle").warning("the media helper is not ready: %s", "Contoso")
        clio.error_doc(clio.Reason.failed, "sync failed")
    finally:
        clio.set_json(False)
        cli._setup_logging(0)
    out, err = capsys.readouterr()
    assert out == "" and len(err.splitlines()) == 1, err
    doc = json.loads(err)
    assert doc["warnings"] == [
        {"message": "the media helper is not ready: Contoso", "level": "warning", "logger": "agentsync.cycle"}
    ], doc


def test_a_warning_no_document_took_is_never_lost_c1484(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 38 C1484: with no text handler under --json, a WARNING logged by a run with no document of
    its own, or after its document, was dropped. At the run's end it is the run's one document when nothing
    was written, else one JSON object on stderr; stdout keeps one document either way."""
    clio.set_json(True)
    try:
        cli._setup_logging(0)
        logging.getLogger("agentsync.cycle").warning("Contoso drop folder is slow")
        clio.flush_log_warnings()
    finally:
        clio.set_json(False)
        cli._setup_logging(0)
    out, err = capsys.readouterr()
    assert err == "" and json.loads(out) == {
        "warnings": [
            {"message": "Contoso drop folder is slow", "level": "warning", "logger": "agentsync.cycle"}
        ]
    }, (out, err)
    real = cli._Status.lines

    def late(self: Any) -> list[str]:  # logged after status's document is written
        logging.getLogger("agentsync.loop").warning("a late Contoso warning")
        return real(self)

    monkeypatch.setattr(cli._Status, "lines", late)
    rc, doc, err = _doc(["status", "--config", str(initialised.config_path)], capsys)
    assert rc in (cli.EXIT_OK, cli.EXIT_FAILED) and "status" in doc
    (line,) = err.splitlines()
    assert json.loads(line) == {
        "message": "a late Contoso warning",
        "level": "warning",
        "logger": "agentsync.loop",
    }


def _pages() -> list[tuple[list[str], argparse.ArgumentParser]]:
    """The root page and every command's, visible or hidden, each with its argv path."""
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    return [([], parser), *(([name], page) for name, page in sub.choices.items())]


def test_help_json_matches_the_parser(capsys: pytest.CaptureFixture[str]) -> None:
    """C-1b (R106): each page's ``--help --json`` names exactly the options its text lists, and its visible
    subcommands; ``--help`` alone still prints the text page."""
    for path, page in _pages():
        assert cli.main([*path, "--help", "--json"]) == cli.EXIT_OK, path
        out, err = capsys.readouterr()
        doc = json.loads(out)
        assert (doc["path"], doc["summary"], err) == (page.prog, page.description, ""), path
        # each option line's invocation (``-v, --verbose``), never the prose of a help text or an epilog
        heads = re.findall(r"(?m)^  (-\S.*?)(?:  |$)", page.format_help())
        listed = {w for head in heads for w in re.findall(r"(?<![\w-])(--?[A-Za-z][\w-]*)", head)}
        named = {o["name"] for o in doc["options"]} | {o["short"] for o in doc["options"] if o["short"]}
        assert named == listed, path
        assert "--fields" not in named and "--config" not in named
    root = json.loads(_help_text(capsys, "--help", "--json"))
    assert {c["path"] for c in root["subcommands"]} == {f"agentsync {n}" for n in CLI_SURFACE["visible"]}
    status = json.loads(_help_text(capsys, "status", "--help", "--json"))
    assert status["result"] == {"fields": ["status"]} and status["lifecycle"] == "stable"
    assert _help_text(capsys, "status", "--help").startswith("usage: agentsync status")


def _help_text(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    assert cli.main(list(argv)) == cli.EXIT_OK, argv
    return capsys.readouterr().out


def test_help_all_lists_only_visible_commands(capsys: pytest.CaptureFixture[str]) -> None:
    doc = json.loads(_help_text(capsys, "help", "--all", "--json"))
    paths = [c["path"] for c in doc["commands"]]
    assert sorted(paths) == sorted(f"agentsync {n}" for n in CLI_SURFACE["visible"])
    assert all(c["lifecycle"] == "stable" and c["options"] for c in doc["commands"])
    text = _help_text(capsys, "help", "--all")
    listed = {line.split()[1] for line in text.splitlines()}
    assert listed == set(CLI_SURFACE["visible"]) and not listed & set(CLI_SURFACE["hidden"])
    rc, error = _error(["help", "status", "--all"], capsys)
    assert (rc, error["reason"]) == (cli.EXIT_USAGE, "usage")


def test_help_search_no_match_exits_0(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    assert _help_text(capsys, "help", "search", "zebra crossing") == 'No commands match "zebra crossing"\n'
    assert json.loads(_help_text(capsys, "help", "search", "zebra", "--json")) == {"commands": []}
    found = json.loads(_help_text(capsys, "help", "search", "purge", "--json"))["commands"]
    assert found[0] == {"path": "agentsync purge", "summary": found[0]["summary"]} and len(found) <= 10
    assert _help_text(capsys, "help", "search", "delete").splitlines()  # a summary's word, not a name
    assert "zebra" not in caplog.text  # the query is never logged (R108)
    rc, error = _error(["help", "search"], capsys)
    assert (rc, error["reason"]) == (cli.EXIT_USAGE, "usage")


def test_help_works_with_a_broken_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """R083, R411: the help document is built during the parse, so a config that will not load (here not
    even TOML) never reaches it."""
    cfg = tmp_path / "sources.toml"
    cfg.write_text("this is [not toml\n", encoding="utf-8")
    monkeypatch.setenv("AGENTSYNC_CONFIG", str(cfg))
    for argv in (
        ["status", "--help", "--json"],
        ["--config", str(cfg), "purge", "--help", "--json"],
        ["help", "hold", "--json"],
        ["help", "--all", "--json"],
    ):
        rc = cli.main(argv)
        out, err = capsys.readouterr()
        assert (rc, err) == (cli.EXIT_OK, ""), argv
        assert json.loads(out)
    assert cli.main(["status", "--json"]) == 78  # the same config does stop a command that reads it
    capsys.readouterr()


def test_fields_keeps_only_named_fields(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    base = ["hold", "--list", "--config", str(initialised.config_path)]
    assert _doc(base, capsys) == (cli.EXIT_OK, {"holds": [], "pagination": {"next": None}}, "")
    assert _doc([*base, "--fields", "holds"], capsys) == (cli.EXIT_OK, {"holds": []}, "")
    rc, doc, err = _doc(["--fields", "pagination, holds", *base], capsys)
    assert (rc, list(doc), err) == (cli.EXIT_OK, ["holds", "pagination"], "")  # the document's own order
    rc, doc, err = _doc(["status", "--config", str(initialised.config_path), "--fields", "status"], capsys)
    assert list(doc) == ["status"] and err == ""


def test_unknown_field_lists_the_valid_ones(initialised: Config, capsys: pytest.CaptureFixture[str]) -> None:
    base = ["hold", "--list", "--config", str(initialised.config_path)]
    rc, error = _error([*base, "--fields", "holds,owner"], capsys)
    assert (rc, error["reason"]) == (cli.EXIT_USAGE, "usage")
    assert "'owner'" in error["message"] and "holds, pagination, hold, outcome, next" in error["message"]
    assert cli.main([*base, "--fields", "owner"]) == cli.EXIT_USAGE  # no --json: nothing to select from
    assert "add --json" in capsys.readouterr().err
    rc, error = _error(["init", "--config", str(initialised.config_path), "--fields", "x"], capsys)
    assert (rc, error["reason"]) == (cli.EXIT_USAGE, "usage") and "no document" in error["message"]


def _blocked(initialised: Config, capsys: pytest.CaptureFixture[str]) -> str:
    """A synced install whose mirror page was edited by hand, so the land gate blocks the next commit."""
    cfg = _synced(initialised, capsys)
    page = initialised.docs_repo / "mirror" / "source" / "projects" / "sample.txt.md"
    page.write_text(page.read_text(encoding="utf-8") + "hand edit\n", encoding="utf-8")
    return cfg


@pytest.mark.parametrize("verb", [["sync"], ["accept-deletions", "source"]])
def test_fields_selects_the_findings_of_a_blocked_run_c1638(
    initialised: Config, capsys: pytest.CaptureFixture[str], verb: list[str]
) -> None:
    """B13 round 39 C1638 with C1673 (ruling 136): C1484 gave sync's and accept-deletions' documents
    ``findings`` (``_run_doc``) but not their ``_RESULT_FIELDS`` rows, so ``--fields findings`` was refused as
    unknown and ``--help --json`` left it out. Both rows carry it, and a blocked run's selection keeps it."""
    cfg = _blocked(initialised, capsys)
    rc, whole, _err = _doc([*verb, "--config", cfg], capsys)
    assert rc == cli.EXIT_FAILED and whole["outcome"] == "blocked" and whole["findings"], whole
    rc, doc, _err = _doc([*verb, "--config", cfg, "--fields", "findings"], capsys)
    assert rc == cli.EXIT_FAILED and list(doc) == ["findings"] and doc["findings"], doc
    row = cli._RESULT_FIELDS[verb[0]]
    assert set(whole) <= set(row) and "findings" in row, (list(whole), row)
    help_doc = json.loads(_help_text(capsys, verb[0], "--help", "--json"))
    assert help_doc["result"] == {"fields": list(row)}


@pytest.mark.parametrize("verb", [["logout"], ["graph", "logout"]])
def test_logouts_document_takes_fields_c1638(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verb: list[str],
) -> None:
    """B13 round 39 C1638 with C1673 (ruling 136): logout's ``{"outcome": "signed_out"}`` (C1485) was
    written past ``_emit``, with no row, so ``--fields outcome`` said it prints no document. One ``logout``
    row serves graph logout and the top-level alias, and an unknown field is refused before any sign-out."""
    monkeypatch.setattr(graph_auth, "MsalAuth", FakeAuth)
    FakeAuth.calls, FakeAuth.blocked = [], False
    cfg = _graph_config(initialised)
    rc, error = _error([*verb, "--config", cfg, "--fields", "account"], capsys)
    assert (rc, error["reason"], FakeAuth.calls) == (cli.EXIT_USAGE, "usage", []), error
    rc, doc, err = _doc([*verb, "--config", cfg, "--fields", "outcome"], capsys)
    assert (rc, doc, err, FakeAuth.calls) == (cli.EXIT_OK, {"outcome": "signed_out"}, "", ["logout"])
    page = json.loads(_help_text(capsys, "logout", "--help", "--json"))
    assert page["result"] == {"fields": ["outcome", "warnings"]}
    graph = json.loads(_help_text(capsys, "graph", "--help", "--json"))
    union = {f for verb in ("whoami", "discover", "logout") for f in cli._RESULT_FIELDS[verb]}
    assert set(graph["result"]["fields"]) == union, graph["result"]


def _warn_on_config(monkeypatch: pytest.MonkeyPatch, message: str = "Contoso share is slow") -> None:
    """Every command logs one WARNING from agentsync.cycle as it reads its config, mid-run."""
    real = cli._config

    def config(args: argparse.Namespace) -> Config:
        logging.getLogger("agentsync.cycle").warning(message)
        return real(args)

    monkeypatch.setattr(cli, "_config", config)


_RECORD = {"message": "Contoso share is slow", "level": "warning", "logger": "agentsync.cycle"}


def test_status_log_records_join_status_warnings_c1639(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 39 C1639 (ruling 136, makes worse True): clio.emit put the run's log records in a top-level
    ``warnings``, outside status's ``{"status": {...}}`` and past ``--fields status``. They join
    ``status.warnings`` (``warnings_at``), with or without ``--fields status``."""
    _warn_on_config(monkeypatch)
    cfg = str(initialised.config_path)
    for extra in ([], ["--fields", "status"]):
        _rc, doc, err = _doc(["status", "--config", cfg, *extra], capsys)
        assert list(doc) == ["status"] and err == "", (doc, err)
        assert doc["status"]["warnings"][-1] == _RECORD, doc["status"]["warnings"]
    _rc, doc, _err = _doc(["doctor", "--config", cfg, "--fields", "status"], capsys)
    assert list(doc) == ["status"] and doc["status"]["warnings"][-1] == _RECORD


def test_a_log_record_the_selection_leaves_out_goes_to_stderr_c1674(
    initialised: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 39 C1674 with C1639 (ruling 136, makes worse True each): the records were merged after the
    ``--fields`` filter, so ``--fields holds`` printed a ``warnings`` it could not ask for. They join the
    document only when the selection keeps ``warnings``; otherwise each is one JSON object on stderr after
    it, never dropped (C1484), and ``--fields warnings`` is a field of every such row."""
    _warn_on_config(monkeypatch)
    cfg = str(initialised.config_path)
    rc, doc, err = _doc(["hold", "--list", "--config", cfg, "--fields", "holds"], capsys)
    assert (rc, doc) == (cli.EXIT_OK, {"holds": []}) and [json.loads(x) for x in err.splitlines()] == [
        _RECORD
    ]
    rc, doc, err = _doc(["hold", "--list", "--config", cfg, "--fields", "holds,warnings"], capsys)
    assert (rc, doc, err) == (cli.EXIT_OK, {"holds": [], "warnings": [_RECORD]}, "")
    rc, doc, err = _doc(["sync", "--config", cfg, "--fields", "outcome,warnings"], capsys)
    assert rc == cli.EXIT_OK and list(doc) == ["outcome", "warnings"] and err == "", (doc, err)
    assert _RECORD in doc["warnings"], doc
    rc, doc, err = _doc(["sync", "--config", cfg, "--fields", "outcome"], capsys)
    assert list(doc) == ["outcome"] and _RECORD in [json.loads(x) for x in err.splitlines()], (doc, err)
    lacking = [
        verb for verb, row in cli._RESULT_FIELDS.items() if row != ("status",) and "warnings" not in row
    ]
    assert lacking == [], lacking


def test_help_doctor_and_policy_documents_take_fields_c1643(
    initialised: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 39 C1643 (ruling 136, makes worse True): help --all and search print ``commands``, doctor
    and policy print status's document, and graph's actions theirs, yet --fields refused all three and their
    --help --json said ``result: null``. They have rows; a help page is still refused, since a bare help row
    would print the whole page with --fields ignored; and ``help bogus --json`` is one usage line."""
    rc, doc, _err = _doc(["help", "--all", "--fields", "commands"], capsys)
    assert rc == cli.EXIT_OK and list(doc) == ["commands"] and doc["commands"]
    rc, doc, _err = _doc(["help", "search", "purge", "--fields", "commands"], capsys)
    assert rc == cli.EXIT_OK and list(doc) == ["commands"] and doc["commands"]
    rc, error = _error(["help", "status", "--fields", "commands"], capsys)
    assert (rc, error["reason"]) == (cli.EXIT_USAGE, "usage") and "a help page" in error["message"], error
    cfg = str(initialised.config_path)
    for verb in (["doctor"], ["policy", "show"]):
        _rc, doc, _err = _doc([*verb, "--config", cfg, "--fields", "status"], capsys)
        assert list(doc) == ["status"], (verb, doc)
        page = json.loads(_help_text(capsys, verb[0], "--help", "--json"))
        assert page["result"] == {"fields": ["status"]}, verb
    rc, error = _error(["help", "bogus"], capsys)
    assert (rc, error["reason"]) == (cli.EXIT_USAGE, "usage") and "bogus" in error["message"], error


_HELP_FIELDS = {
    "status --help --fields bogus": ["status", "--help", "--json", "--fields", "bogus"],
    "status --help --fields path": ["status", "--help", "--json", "--fields", "path"],
    "--fields= spelling": ["status", "--help", "--json", "--fields=bogus"],
    "--fields before --help": ["status", "--fields", "path", "--json", "--help"],
    "-h": ["sync", "-h", "--json", "--fields", "name"],
    "top level": ["--help", "--json", "--fields", "x"],
    "graph action": ["graph", "whoami", "--help", "--json", "--fields", "account"],
    "help --help": ["help", "--help", "--json", "--fields", "commands"],
    "-vh cluster": ["status", "-vh", "--json", "--fields", "bogus"],
    "top-level -hv": ["-hv", "--json", "--fields", "x"],
    "graph action -vh": ["graph", "whoami", "-vh", "--json", "--fields", "account"],
}


@pytest.mark.parametrize("argv", list(_HELP_FIELDS.values()), ids=list(_HELP_FIELDS))
def test_a_help_flag_page_refuses_fields_as_help_does_c1856(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 40 C1856 with C1808, C1844 and C1865 (ruling 139): argparse prints a --help page inside the
    parse, before ``_select_fields`` runs, so ``status --help --json --fields bogus`` printed the whole page
    and exited 0 where ``help status --json --fields bogus`` refuses (C1643). ``_main``'s scan before the
    parse refuses it with the same line, in any order and either spelling, at every help page --json prints.
    """
    assert cli.main(argv) == cli.EXIT_USAGE
    out, err = capsys.readouterr()
    assert out == "" and len(err.splitlines()) == 1, (out, err)
    doc = json.loads(err)
    assert doc["reason"] == "usage" and doc["message"] == cli.HELP_PAGE_FIELDS.removeprefix("error: "), doc
    assert cli.main(["help", "status", "--json", "--fields", "commands"]) == cli.EXIT_USAGE
    assert capsys.readouterr() == ("", err), "help <cmd> and <cmd> --help print the same bytes"


def test_a_help_text_page_still_wins_over_fields_c1856(capsys: pytest.CaptureFixture[str]) -> None:
    """C1856, C1808: without --json, --help still prints its text page and exits 0, --fields or not (R086,
    §16.300.25's same bytes), and ``--version --json --help`` keeps its text page."""
    plain = _help_text(capsys, "status", "--help")
    assert _help_text(capsys, "status", "--help", "--fields", "x") == plain
    assert _help_text(capsys, "--version", "--json", "--help", "--fields", "x").startswith("usage:")
    unchanged = _help_text(capsys, "--version", "--help")  # argparse acts on whichever came first, as before
    assert _help_text(capsys, "--version", "--help", "--fields", "x") == unchanged


@pytest.mark.parametrize("cluster", ["-vh", "-hv", "-h"])
def test_version_json_with_a_help_cluster_prints_the_help_page_c2040(
    cluster: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 41 C2040: ``_main``'s --version --json shortcut read only ``-h`` and ``--help`` as help, so
    ``--version --json -vh`` printed the version document where ``-h`` prints the help page (R086: --help
    wins). argparse splits a short-flag cluster, so ``-vh`` and ``-hv`` are ``-h``; ``-eh`` stays a usage
    error, never a page."""
    assert _help_text(capsys, "--version", "--json", cluster).startswith("usage: agentsync")


def test_help_is_asked_of_the_parser_that_owns_each_token_c2295(capsys: pytest.CaptureFixture[str]) -> None:
    """B13 round 42 C2295: the help scan was one regex, ``-(?:v|y)*h``, at every depth, but ``-y`` is purge's
    and compact-history's alone: ``--version --json -yh`` dropped ``--version`` and ended in a usage error,
    and ``status -yh --json --fields x`` gave the help page's fields refusal where argparse refuses ``-y``.
    The scan asks the parser that owns each token, so a cluster is help only where argparse makes it help,
    held here to argparse's own answer: a letter before the ``h`` must be a no-value flag of that parser.

    B13 round 43 C2455 with C2456: what argparse does with the letters after the ``h`` changed within 3.11.x:
    ``-hello`` and ``status -vhy`` print the page on 3.11.16 and 3.12.13 (measured) and are a usage error
    (``ignored explicit argument``) on 3.11.4, so they sit in a group of their own, held only to argparse's
    answer on the running Python (``_asks_help`` follows it); no requires-python pin."""
    asks = (["-vh"], ["-hv"], ["-h"], ["--help"], ["status", "-vh"], ["purge", "-yh"], ["purge", "-hy"])
    refuses = (["-yh"], ["-yvh"], ["-eh"], ["--hv"], ["-v"], ["status", "-yh"])
    follows = (["-hello"], ["status", "-vhy"])
    for argv in (*asks, *refuses, *follows):
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                cli.build_parser().parse_args(argv)
            page = False
        except SystemExit as exc:
            page = exc.code == 0 and out.getvalue().startswith("usage:")
        assert cli._asks_help(argv) is page, argv
        if argv not in follows:
            assert page is (argv in asks), argv
    assert json.loads(_help_text(capsys, "--version", "--json", "-yh")) == {"version": cli.__version__}
    assert _help_text(capsys, "purge", "-yh").startswith("usage: agentsync purge")
    assert cli.main(["status", "-yh", "--json", "--fields", "x"]) == cli.EXIT_USAGE
    err = capsys.readouterr().err
    assert "-y" in err and cli.HELP_PAGE_FIELDS not in err, err


@pytest.mark.parametrize(
    "argv",
    [
        ["--version", "--fields", "version"],
        ["--fields=bogus", "--version"],
        ["status", "--version", "--fields"],
    ],
    ids=["--fields version", "--fields= first", "no value"],
)
def test_version_without_json_refuses_fields_c1845(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """B13 round 40 C1845 (ruling 139): argparse's version action exits before ``_select_fields``, so
    ``--version --fields bogus`` printed the version and exited 0, where every command refuses --fields
    without --json; b74445af fixed only the --json spelling. Plain ``--version`` is unchanged."""
    assert cli.main(argv) == cli.EXIT_USAGE
    out, err = capsys.readouterr()
    assert out == "" and err.strip() == cli.FIELDS_NEED_JSON, (out, err)
    assert cli.main(["--version"]) == cli.EXIT_OK
    assert capsys.readouterr().out == f"agentsync {__version__}\n"


def test_every_top_level_key_of_a_captured_document_is_in_its_row_c1638(
    initialised: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    local_source_dir: Path,
) -> None:
    """B13 round 39 C1638 with C1673 and C1643 (ruling 136): each document a command writes, with a log
    record logged mid-run, carries only keys of its ``_RESULT_FIELDS`` row, so a field a later change emits
    cannot drift out of the table that ``--fields`` and ``--help --json`` read."""
    seen: list[tuple[str, list[str]]] = []
    real = clio.emit

    def spy(doc: Any, **kw: Any) -> None:
        real(doc, **kw)
        args = cli._running.args
        assert args is not None
        command = args.action if args.command == "graph" else args.command
        seen.append((command, list(json.loads(capsys.readouterr().out))))

    monkeypatch.setattr(clio, "emit", spy)
    monkeypatch.setattr(graph_auth, "MsalAuth", FakeAuth)
    FakeAuth.calls, FakeAuth.blocked = [], False
    _warn_on_config(monkeypatch)
    cfg = str(initialised.config_path)
    extra = tmp_path / "Contoso Extra"
    shutil.copytree(local_source_dir, extra)
    runs = [
        ["add-source", str(extra), "--config", cfg],
        ["sync", "--config", cfg],
        ["accept-deletions", "source", "--config", cfg],
        ["status", "--config", cfg],
        ["doctor", "--config", cfg],
        ["curate", "--config", cfg],
        ["hold", "--list", "--config", cfg],
        ["hold", "all", "--reason", "matter 7", "--owner", "Contoso Legal", "--config", cfg],
        ["hold", "all", "--release", "--owner", "Contoso Legal", "--config", cfg],
        ["compact-history", "--dry-run", "--config", cfg],
        ["help", "--all"],
        ["help", "search", "purge"],
        ["logout", "--config", _graph_config(initialised)],
    ]
    for argv in runs:
        cli.main([*argv, "--json"])
        capsys.readouterr()
    _blocked(initialised, capsys)
    cli.main(["sync", "--config", cfg, "--json"])
    assert {c for c, _ in seen} >= {
        "add-source",
        "sync",
        "accept-deletions",
        "status",
        "doctor",
        "curate",
        "hold",
        "help",
        "logout",
    }, seen
    for command, keys in seen:
        assert set(keys) <= set(cli._RESULT_FIELDS[command]), (command, keys)
    assert ("sync", ["run", "outcome", "findings", "next", "waitingOnYou", "warnings"]) in seen, seen
