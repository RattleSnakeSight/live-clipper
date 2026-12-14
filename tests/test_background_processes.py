"""Exercise worker helpers with synthetic children only, including Windows Job Object startup."""
import asyncio
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from live_clipper import autostart, capture, proc, setup_service, source_status


def test_background_flags_preserve_priority_and_pipes():
    if sys.platform == "win32":
        assert proc.BACKGROUND == {"creationflags": subprocess.CREATE_NO_WINDOW}
        assert proc.LOW_PRIO == {
            "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        }
    else:
        assert proc.BACKGROUND == proc.LOW_PRIO == {}
    for flags in (proc.BACKGROUND, proc.LOW_PRIO):
        result = subprocess.run(
            [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(7)"],
            capture_output=True, text=True, timeout=10, **flags,
        )
        assert (result.returncode, result.stdout, result.stderr) == (7, "out\n", "err\n")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows suspended launch")
def test_capture_reader_resumes_without_console(monkeypatch):
    from live_clipper._capture_exec import CREATE_SUSPENDED

    spawn = asyncio.create_subprocess_exec

    async def check(*args, **kwargs):
        assert kwargs["creationflags"] == CREATE_SUSPENDED | subprocess.CREATE_NO_WINDOW
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", check)

    async def run():
        p = await capture._spawn_reader(
            [sys.executable, "-c", "import sys; print('ready'); sys.exit(8)"],
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(p.communicate(), 10)
            assert out.strip() == b"ready" and not err and p.returncode == 8
        finally:
            if p.returncode is None:
                p.kill()
                await p.wait()

    asyncio.run(run())


def test_hardware_and_diagnostic_probes_keep_output_and_timeouts(monkeypatch):
    def check(cmd, **kw):
        assert kw == {"timeout": 3, "capture_output": True, "text": True, **proc.BACKGROUND}
        if cmd == ["timeout"]:
            raise subprocess.TimeoutExpired(cmd, 3)
        return subprocess.CompletedProcess(cmd, int(cmd == ["failed"]), "tool version")

    monkeypatch.setattr(subprocess, "run", check)
    assert setup_service._run(["version"], timeout=3) == "tool version"
    assert setup_service._run(["failed"], timeout=3) is None
    assert setup_service._run(["timeout"], timeout=3) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows login")
def test_streamlink_under_pythonw_uses_sibling_console_interpreter(tmp_path, monkeypatch):
    gui = tmp_path / "pythonw.exe"
    monkeypatch.setattr(sys, "executable", str(gui))
    assert capture._streamlink_cmd() == [str(gui), "-m", "streamlink"]
    console = tmp_path / "python.exe"
    console.touch()
    assert capture._streamlink_cmd() == [str(console), "-m", "streamlink"]


@pytest.mark.skipif(sys.platform != "win32" or not shutil.which("ffmpeg"), reason="Windows and FFmpeg")
def test_streamlink_muxer_inherits_the_readers_windowless_console():
    async def run():
        check = Path(__file__).with_name("streamlink_mux_proc.py")
        reader = await capture._spawn_reader(
            [capture._streamlink_cmd()[0], str(check)], stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(reader.communicate(), 40)
            assert reader.returncode == 0, err.decode(errors="replace")
            assert out.strip() == b"mux complete"
        finally:
            if reader.returncode is None:
                reader.kill()
                await reader.wait()

    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows login")
def test_login_fallback_uses_base_gui_and_preserves_environment_and_result(tmp_path, monkeypatch):
    python = sys.executable
    exe = tmp_path / "virtual environment" / "python.exe"
    base_gui = tmp_path / "pythonw.exe"
    base_gui.touch()
    exe.parent.mkdir()
    home = str(tmp_path / "media & clips")
    with monkeypatch.context() as m:
        m.setattr(sys, "executable", str(exe))
        m.setattr(sys, "base_prefix", str(tmp_path))
        m.setenv("LIVE_CLIPPER_HOME", home)
        cmd = autostart.launch_command()
        assert cmd[:3] == [str(base_gui), "-I", "-S"]
        assert Path(cmd[3]).name == "_login.py"
        args = ["-P", "-m", "live_clipper", "--home", home, "start", "--no-browser"]
        assert cmd[4:] == [str(exe), *args]
        gui = exe.with_name("pythonw.exe")
        gui.touch()
        assert autostart.launch_command() == [str(gui), *args]

    # Use this test interpreter for both processes. Never register a task or start the app.
    probe = ("import ctypes, sys; from pathlib import Path; "
             "k = ctypes.windll.kernel32; k.GetConsoleWindow.restype = ctypes.c_void_p; "
             "assert not ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(k.GetConsoleWindow())); "
             "Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8'); sys.exit(7)")
    result = tmp_path / "result.txt"
    rc = subprocess.run([python, *cmd[1:4], python, "-c", probe, str(result), home],
                        timeout=10, **proc.BACKGROUND).returncode
    assert rc == 7 and result.read_text(encoding="utf-8") == home


@pytest.mark.skipif(sys.platform != "win32", reason="Windows login")
def test_no_gui_interpreter_reports_the_problem_before_registration(tmp_path, monkeypatch, capsys):
    from live_clipper import cli

    monkeypatch.setattr(sys, "executable", str(tmp_path / "python.exe"))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("must not change scheduled tasks"))
    assert cli.main(["service", "install"]) == 1
    assert "pythonw.exe" in capsys.readouterr().err
    with pytest.raises(setup_service.HTTPException) as error:
        setup_service.SetupService()._apply_login(True)
    assert error.value.status_code == 409
    assert "pythonw.exe" in error.value.detail["errors"]["service.start_at_login"]


@pytest.mark.parametrize("cancel", [False, True])
def test_status_child_reaped_on_timeout_and_cancellation(monkeypatch, cancel):
    spawn = asyncio.create_subprocess_exec

    async def run():
        started = asyncio.Event()
        children = []

        async def check(*args, **kwargs):
            assert kwargs.get("creationflags", 0) == proc.NO_WINDOW
            p = await spawn(*args, **kwargs)
            children.append(p)
            started.set()
            return p

        monkeypatch.setattr(asyncio, "create_subprocess_exec", check)
        monkeypatch.setattr(capture, "_streamlink_cmd",
                            lambda: [sys.executable, "-c", "import time; time.sleep(15)"])
        task = asyncio.create_task(source_status.streamlink_status("synthetic", 10 if cancel else 0.1))
        await asyncio.wait_for(started.wait(), 5)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task == {"state": "error", "detail": "status check timed out"}
        assert children[0].returncode

    asyncio.run(run())


def test_status_exit_preserves_structured_offline_and_reports_other_failures(monkeypatch):
    def status(payload):
        monkeypatch.setattr(capture, "_streamlink_cmd",
                            lambda: [sys.executable, "-c", f"print({payload!r}); raise SystemExit(7)"])
        return asyncio.run(source_status.streamlink_status("synthetic"))

    assert status('{"error":"No playable streams"}')["state"] == "offline"
    assert status("") == {"state": "error", "detail": "status check exited (7)"}
    assert status("bad output") == {"state": "error", "detail": "status check exited (7)"}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows scheduler XML")
def test_failed_scheduler_command_cleans_only_its_own_xml(monkeypatch, tmp_path):
    monkeypatch.setenv("TEMP", str(tmp_path))
    monkeypatch.setattr(autostart.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(autostart.getpass, "getuser", lambda: "streamer_alpha")
    other = tmp_path / "live-clipper-task.xml"
    other.write_text("existing")

    def refuse(cmd, **kw):
        assert kw == {"check": True, **proc.BACKGROUND}
        xml = Path(cmd[cmd.index("/XML") + 1])
        assert xml.parent.parent == tmp_path and xml.is_file()
        raise subprocess.CalledProcessError(5, cmd)

    monkeypatch.setattr(subprocess, "run", refuse)
    with pytest.raises(subprocess.CalledProcessError):
        autostart.install()
    assert list(tmp_path.iterdir()) == [other] and other.read_text() == "existing"
