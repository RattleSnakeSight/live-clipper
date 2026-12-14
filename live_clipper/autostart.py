"""Optional start at login: Windows Task Scheduler, macOS launchd LaunchAgent, Linux systemd --user unit.

If LIVE_CLIPPER_HOME is set when the unit is installed, it is carried into the unit as `--home`.
"""

import getpass
import os
import plistlib
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from xml.sax.saxutils import escape

from .proc import BACKGROUND

LABEL = "live-clipper"
TASK_NAME = "Live Clipper"


class LoginTaskError(OSError):
    """A login task operation could not proceed, with a message safe to show."""


class MissingWindowlessPython(LoginTaskError):
    """No GUI interpreter is available to start the login task without a console."""


def _create_task_guard():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    ctypes.set_last_error(0)
    handle = kernel.CreateMutexW(None, False, r"Global\LiveClipper.LoginTask")
    return handle, ctypes.get_last_error(), kernel.CloseHandle


@contextmanager
def windows_task_guard():
    """One machine-wide task name across sessions, installations and data folders.

    Only the creator proceeds. No waiting or ownership transfer, even on the same thread.
    Windows drops the named object when the last handle closes, including on process exit.
    """
    handle, error, close = _create_task_guard()
    if not handle:
        raise LoginTaskError("Cannot lock the Windows login task. Check permissions and try again.")
    try:
        if error == 183:  # ERROR_ALREADY_EXISTS
            raise LoginTaskError("Another Live Clipper login task change is in progress. Try again later.")
        yield
    finally:
        close(handle)


def startup_args() -> list[str]:
    home = os.environ.get("LIVE_CLIPPER_HOME")
    home_args = ["--home", home] if home else []
    return ["-P", "-m", "live_clipper", *home_args, "start", "--no-browser"]


def launch_command() -> list[str]:
    exe = Path(sys.executable)
    args = startup_args()
    if os.name != "nt":
        return [str(exe), *args]
    gui = exe.with_name("pythonw.exe")
    if gui.is_file():
        return [str(gui), *args]
    # Task Scheduler launches the action directly. Flags on schtasks only hide registration.
    # A virtual environment may omit pythonw even though the base installation has it.
    base_gui = Path(sys.base_prefix) / "pythonw.exe"
    if base_gui.is_file():
        helper = Path(__file__).resolve().with_name("_login.py")
        return [str(base_gui), "-I", "-S", str(helper), str(exe), *args]
    raise MissingWindowlessPython(
        "Start at login requires pythonw.exe. Repair the Windows Python installation and try again, "
        "or leave start at login off and start Live Clipper manually."
    )


def _systemd_quote(arg: str) -> str:
    """systemd quoting: double quotes, backslash escapes, %/$ doubled (they are specifiers)."""
    arg = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{arg}"'


def render_systemd(cmd: list[str]) -> str:
    stop = [*cmd[:-2], "stop"]
    return f"""[Unit]
Description=Live Clipper

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={' '.join(map(_systemd_quote, cmd))}
ExecStop={' '.join(map(_systemd_quote, stop))}

[Install]
WantedBy=default.target
"""


def render_launchd(cmd: list[str]) -> str:
    # AbandonProcessGroup: `start` exits after spawning the supervisor; launchd must not kill it.
    return plistlib.dumps({"Label": LABEL, "ProgramArguments": cmd, "RunAtLoad": True,
                           "AbandonProcessGroup": True}).decode()


def render_task_xml(cmd: list[str], user: str) -> str:
    user, command, args = escape(user), escape(cmd[0]), escape(subprocess.list2cmdline(cmd[1:]))
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Start Live Clipper at login</Description></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId></LogonTrigger></Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author"><Exec><Command>{command}</Command><Arguments>{args}</Arguments></Exec></Actions>
</Task>
"""


def _systemd_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "systemd" / "user" / f"{LABEL}.service"


def _launchd_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _run(*args: str) -> int:
    return subprocess.run(args, capture_output=True, **BACKGROUND).returncode


def install() -> None:
    cmd = launch_command()
    if os.name == "nt":
        user = f"{os.environ.get('USERDOMAIN', '')}\\{getpass.getuser()}".lstrip("\\")
        with windows_task_guard(), tempfile.TemporaryDirectory() as tmp:
            xml = Path(tmp) / "live-clipper-task.xml"
            xml.write_text(render_task_xml(cmd, user), encoding="utf-16")
            subprocess.run(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml), "/F"],
                           check=True, **BACKGROUND)
    elif sys.platform == "darwin":
        path = _launchd_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_launchd(cmd))
        _run("launchctl", "bootout", f"gui/{os.getuid()}", str(path))
        subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)], check=True)
    else:
        path = _systemd_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_systemd(cmd))
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", path.name], check=True)


def uninstall() -> None:
    if os.name == "nt":
        with windows_task_guard():
            _run("schtasks", "/Delete", "/TN", TASK_NAME, "/F")
    elif sys.platform == "darwin":
        _run("launchctl", "bootout", f"gui/{os.getuid()}", str(_launchd_path()))
        _launchd_path().unlink(missing_ok=True)
    else:
        _run("systemctl", "--user", "disable", _systemd_path().name)
        _systemd_path().unlink(missing_ok=True)
        _run("systemctl", "--user", "daemon-reload")


def is_installed() -> bool:
    if os.name == "nt":
        return _run("schtasks", "/Query", "/TN", TASK_NAME) == 0
    return (_launchd_path() if sys.platform == "darwin" else _systemd_path()).exists()
