"""All Windows identities and task definitions here are synthetic. No OS task access."""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from live_clipper import autostart, cli, login_repair, proc

USER = r"EXAMPLE\streamer_alpha"
SID = "S-1-5-21-100-200-300-1001"
PYTHON = r"C:\Example Apps\env\python.exe"
GUI = r"C:\Example Apps\env\pythonw.exe"
HOME = r"C:\Media & Clips\Sample"
ARGS = ["-P", "-m", "live_clipper", "--home", HOME, "start", "--no-browser"]
QUERY = ["/Query", "/TN", r"\Live Clipper", "/XML"]


def task(exe=PYTHON, args=None):
    xml = autostart.render_task_xml([exe, *(ARGS if args is None else args)], USER)
    return xml.replace(USER, SID, 1)


@pytest.fixture
def scheduler(monkeypatch, tmp_path):
    state = SimpleNamespace(xml=task().encode("utf-16"), changes=[], reads=0, target=[GUI, *ARGS],
                            who=f'"{USER.lower()}","{SID}"'.encode(), changed=None, fail=None,
                            handles=set(), lock_attempts=0, during_write=None, readback=None)

    def guard():
        state.lock_attempts += 1
        if state.fail == "lock":
            return None, 5, state.handles.remove
        error = 183 if state.handles else 0
        handle = object()
        state.handles.add(handle)
        return handle, error, state.handles.remove

    def run(cmd, **kw):
        assert kw == dict(capture_output=True, stdin=subprocess.DEVNULL, check=True,
                          timeout=15, **proc.BACKGROUND)
        name, args = Path(cmd[0]).name, cmd[1:]
        if name == "whoami.exe":
            assert args == ["/user", "/fo", "csv", "/nh"]
            data = state.who
        else:
            assert name == "schtasks.exe"
            if args == QUERY:
                state.reads += 1
                if state.changes:
                    assert state.handles, "keep the lock through read-back"
                if state.fail == "query" or (state.fail == "verify" and state.changes):
                    raise subprocess.CalledProcessError(1, cmd, stderr=b"sensitive scheduler output")
                if state.reads == 2 and state.changed is not None:
                    state.xml = state.changed
                data = state.xml
            else:
                assert len(state.handles) == 1
                assert args == ["/Change", "/TN", r"\Live Clipper", "/TR",
                                subprocess.list2cmdline(state.target)]
                state.changes.append(args)
                if state.during_write:
                    state.during_write()
                if state.fail == "timeout":
                    raise subprocess.TimeoutExpired(cmd, 15)
                if state.fail == "denied":
                    raise PermissionError("sensitive scheduler output")
                if state.fail != "ignored":
                    state.xml = state.readback or task(state.target[0], state.target[1:]).encode("utf-16")
                data = b""
        return subprocess.CompletedProcess(cmd, 0, data)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("LIVE_CLIPPER_HOME", HOME)
    monkeypatch.setattr(login_repair, "sys", SimpleNamespace(platform="win32", executable=PYTHON))
    monkeypatch.setattr(autostart, "launch_command", lambda: state.target)
    monkeypatch.setattr(autostart, "_create_task_guard", guard)
    yield state
    assert not state.handles, "all handles must close on failure, contention and success"


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-8", "utf-8-sig"])
def test_preview_never_changes_the_task(scheduler, capsys, encoding):
    scheduler.xml = task().encode(encoding)
    assert cli.main(["service", "repair"]) == 0
    message = capsys.readouterr().out
    assert "python.exe" in message and "--apply" in message and HOME not in message and SID not in message
    assert scheduler.reads == 1 and not scheduler.changes
    assert scheduler.lock_attempts == 0


@pytest.mark.parametrize("fallback", [False, True])
def test_repair_updates_only_the_existing_action_and_rechecks(scheduler, capsys, fallback):
    if fallback:
        scheduler.target = [r"C:\Example Base\pythonw.exe", "-I", "-S",
                            r"C:\Example Apps\env\live_clipper\_login.py", PYTHON, *ARGS]
    assert cli.main(["service", "repair", "--apply"]) == 0
    assert scheduler.reads == 3 and len(scheduler.changes) == 1
    assert "verified" in capsys.readouterr().out
    assert cli.main(["service", "repair", "--apply"]) == 0
    assert "already" in capsys.readouterr().out and len(scheduler.changes) == 1


def test_default_home_with_no_custom_arguments(scheduler, monkeypatch):
    monkeypatch.delenv("LIVE_CLIPPER_HOME")
    args = ["-P", "-m", "live_clipper", "start", "--no-browser"]
    scheduler.xml = task(args=args).encode("utf-16")
    scheduler.target = [GUI, *args]
    assert "verified" in login_repair.repair(apply=True)


def test_disabled_task_and_changed_home_do_not_write(scheduler, monkeypatch):
    scheduler.xml = task().replace("<Enabled>true</Enabled>", "<Enabled>false</Enabled>").encode("utf-16")
    with pytest.raises(login_repair.RepairError, match="disabled"):
        login_repair.repair(apply=True)
    scheduler.xml = task().encode("utf-16")
    monkeypatch.delenv("LIVE_CLIPPER_HOME")
    assert cli.main(["service", "repair", "--apply"]) == 1
    assert not scheduler.changes
    assert cli.main(["--home", HOME, "service", "repair", "--apply"]) == 0
    assert len(scheduler.changes) == 1


@pytest.mark.parametrize("xml", [
    "", "<Task>", "<!DOCTYPE Task><Task/>", task().replace("Start Live Clipper", "Unrelated"),
    task().replace(SID, "S-1-5-18"), task().replace(USER, "streamer_beta"),
    task().replace("InteractiveToken", "Password"), task().replace("LeastPrivilege", "HighestAvailable"),
    task().replace("true", "false", 1), task().replace("<Settings>", "<Settings><Enabled>false</Enabled>"),
    task().replace("</Exec>", "<WorkingDirectory>other</WorkingDirectory></Exec>"),
    task().replace("</Actions>", "<Exec/></Actions>"),
    task().replace("</Triggers>", "<BootTrigger/></Triggers>"),
    task().replace("</RegistrationInfo>", "<URI>other</URI></RegistrationInfo>"),
    task(r"C:\Other\python.exe"), task("python.exe"), task(args=[*ARGS, "--foreground"]),
    task().replace("live_clipper", "other_module"), task().replace("Sample", "Other"),
], ids=["empty", "malformed", "doctype", "description", "sid", "account", "logon-type", "elevation",
        "disabled-trigger", "duplicate-enabled", "working-dir", "extra-action", "extra-trigger", "uri",
        "other-install", "relative-command", "extra-args", "other-module", "other-home"])
def test_unrecognized_or_unsafe_task_is_never_overwritten(scheduler, xml):
    scheduler.xml = xml.encode("utf-16")
    with pytest.raises(login_repair.RepairError):
        login_repair.repair(apply=True)
    assert not scheduler.changes


def test_identity_or_task_change_blocks_repair(scheduler):
    scheduler.changed = task().replace("PT0S", "PT1H").encode("utf-16")
    with pytest.raises(login_repair.RepairError, match="changed"):
        login_repair.repair(apply=True)
    scheduler.who = b"unknown"
    with pytest.raises(login_repair.RepairError, match="signed-in"):
        login_repair.repair(apply=True)
    assert not scheduler.changes


@pytest.mark.parametrize("failure", ["query", "timeout", "denied", "ignored", "verify"])
def test_failure_never_claims_success_or_retries_a_write(scheduler, capsys, failure):
    scheduler.fail = failure
    assert cli.main(["service", "repair", "--apply"]) == 1
    output = capsys.readouterr()
    assert not output.out and output.err and "sensitive scheduler output" not in output.err
    assert len(scheduler.changes) == int(failure != "query")


def test_unavailable_launcher_or_unsupported_os_cannot_change_tasks(scheduler, monkeypatch):
    monkeypatch.setattr(autostart, "launch_command", Mock(side_effect=autostart.MissingWindowlessPython))
    assert "uses python.exe" in login_repair.repair()
    assert cli.main(["service", "repair", "--apply"]) == 1
    login_repair.sys.platform = "linux"
    assert cli.main(["service", "repair", "--apply"]) == 1
    assert scheduler.reads == 2 and not scheduler.changes


def test_apply_requires_the_exact_option(scheduler):
    with pytest.raises(SystemExit) as error:
        cli.main(["service", "repair", "--a"])
    assert error.value.code == 2 and not scheduler.reads and not scheduler.changes


def test_competing_writers_cannot_enter_during_change(scheduler, monkeypatch, capsys):
    # Simulate another caller exactly after the last check and before the action changes.
    env = {"USERDOMAIN": "EXAMPLE", "LIVE_CLIPPER_HOME": HOME}
    monkeypatch.setattr(autostart, "os", SimpleNamespace(name="nt", environ=env))
    monkeypatch.setattr(autostart.getpass, "getuser", lambda: "streamer_alpha")

    def compete():
        for action in (["repair", "--apply"], ["install"], ["uninstall"]):
            assert cli.main(["service", *action]) == 1
            assert "in progress" in capsys.readouterr().err
            assert len(scheduler.handles) == 1

    scheduler.during_write = compete
    assert "verified" in login_repair.repair(apply=True)
    assert len(scheduler.changes) == 1 and scheduler.reads == 3 and scheduler.lock_attempts == 4


def test_lock_denied_prevents_task_access(scheduler, capsys):
    scheduler.fail = "lock"
    assert cli.main(["service", "repair", "--apply"]) == 1
    assert "Cannot lock" in capsys.readouterr().err
    assert not scheduler.reads and not scheduler.changes


@pytest.mark.parametrize(("old", "new"), [
    ("PT0S", "PT1H"),
    ("IgnoreNew", "Parallel"),
    ("</LogonTrigger>", "<Delay>PT5M</Delay></LogonTrigger>"),
    ("</RegistrationInfo>", "<Author>streamer_beta</Author></RegistrationInfo>"),
    ("<Triggers>", '<Triggers id="changed">'),
    (SID, "S-1-5-18"),
])
def test_external_edit_surviving_the_write_is_reported_without_rollback(scheduler, capsys, old, new):
    # The requested command is present, but another program also edited the definition.
    scheduler.readback = task(GUI).replace(old, new).encode("utf-16")
    assert cli.main(["service", "repair", "--apply"]) == 1
    output = capsys.readouterr()
    assert not output.out and "may have changed" in output.err
    assert len(scheduler.changes) == 1 and scheduler.xml == scheduler.readback


def test_readback_allows_encoding_and_indentation_changes(scheduler):
    scheduler.readback = task(GUI).replace("\n", "\r\n  ").encode("utf-8")
    assert "verified" in login_repair.repair(apply=True)
    assert len(scheduler.changes) == 1
