"""Run the real install scripts against fake pipx, python, ffmpeg and live-clipper programs.

Nothing is downloaded or installed: PATH holds only the fakes, which log their calls and exit as told.
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WIN = os.name == "nt"
NEW, OLD = "9.9.9", "0.1.0"

FAKE = r'''
import json, os, sys
name, args = sys.argv[1], sys.argv[2:]
cfg = json.loads(os.environ["FAKE_CFG"])
with open(cfg["log"], "a") as f:
    f.write(" ".join([name, *args]) + "\n")
line = " ".join(args)
if name == "pipx":
    if args[:1] == ["install"]:
        sys.exit(cfg["install_rc"])
    if args[:2] == ["list", "--json"]:
        meta = {"metadata": {"main_package": {"package_version": cfg["new"]}}}
        print(json.dumps({"venvs": {"live-clipper": meta}}))
elif name.startswith("python"):
    if args == ["--version"]:
        print("Python 3.12.0")
    elif args[:2] == ["-m", "pipx"] or (args[:2] == ["-m", "pip"] and "pipx" in args):
        sys.exit(1)  # no pipx, and it cannot be installed: the pip path is used
    elif args[:3] == ["-m", "pip", "install"]:
        sys.exit(cfg["install_rc"])
    elif "sysconfig" in line:
        print(cfg["user_scripts"])
    elif "metadata" in line:
        print(cfg["new"])
elif name.startswith("live-clipper=") and args == ["version"]:
    print(name.split("=")[1])
'''


def _shell():
    if WIN:
        ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        sh = Path(os.environ.get("ProgramFiles", "")) / "Git/bin/sh.exe"
        return (ps if ps.is_file() else None), (sh if sh.is_file() else None)
    return None, shutil.which("sh")


PS, SH = _shell()


def _fake(base, folder, name, label=None):
    """Put a fake program `name` in `folder`; it logs its calls under `label`."""
    folder.mkdir(parents=True, exist_ok=True)
    fake_py = base / "fake.py"
    fake_py.write_text(FAKE, encoding="utf-8")
    label = label or name
    if base.name == "ps1":
        shim = f'@"{sys.executable}" "{fake_py}" {label} %*\r\n'
        (folder / f"{name}.cmd").write_text(shim, encoding="utf-8")
    else:
        shim = f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" "{fake_py.as_posix()}" {label} "$@"\n'
        (folder / name).write_text(shim, encoding="utf-8", newline="\n")
        (folder / name).chmod(0o755)


def run_install(tmp_path, script, *, pipx=True, install_rc=0, stale=False):
    """Run the install script; return (exit code, output, logged calls)."""
    base = tmp_path / script
    home = base / "home"
    # where the new copy lands: pip on Linux uses ~/.local/bin, which install.sh puts first on PATH
    new_bin = (home / ".local" / "bin") if (script == "sh" and not pipx) else (base / "new-bin")
    tools = base / "tools"
    for name in ("ffmpeg", "ffprobe", "python3" if script == "sh" else "python"):
        _fake(base, tools, name)
    if pipx:
        _fake(base, tools, "pipx")
    _fake(base, new_bin, "live-clipper", f"live-clipper={NEW}")
    dirs = [tools]
    if stale:  # an older copy that comes first on PATH
        _fake(base, base / "stale", "live-clipper", f"live-clipper={OLD}")
        dirs.insert(0, base / "stale")
    if pipx:
        dirs.append(new_bin)  # the pipx bin folder is on PATH already; the pip one is added by the script
    log = base / "calls.log"
    log.write_text("")
    cfg = {"log": str(log), "install_rc": install_rc, "new": NEW, "user_scripts": str(new_bin)}
    env = {"FAKE_CFG": json.dumps(cfg),
           "HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(home / "local"),
           "APPDATA": str(home / "roaming"), "TEMP": str(base), "TMP": str(base),
           "LIVE_CLIPPER_REPO": "https://example.com/not-used"}
    for key in ("SystemRoot", "ComSpec", "PATHEXT"):
        if key in os.environ:
            env[key] = os.environ[key]
    env["PATH"] = os.pathsep.join(map(str, dirs))
    if script == "ps1":
        # no -Yes and "n" on stdin: the pipx question gets no, so the script never re-reads the real PATH
        cmd = [str(PS), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", ROOT / "scripts/install.ps1"]
        stdin = "n\n"
    else:
        cmd = [str(SH), str(ROOT / "scripts" / "install.sh"), "--yes"]
        stdin = ""
    r = subprocess.run(cmd, env=env, input=stdin, capture_output=True, text=True, timeout=120)
    return r.returncode, r.stdout + r.stderr, log.read_text().splitlines()


def launches(calls):
    return [c for c in calls if c.startswith("live-clipper=") and not c.endswith(" version")]


SCRIPTS = [pytest.param("ps1", marks=pytest.mark.skipif(PS is None, reason="needs Windows PowerShell")),
           pytest.param("sh", marks=pytest.mark.skipif(SH is None, reason="needs sh"))]


@pytest.mark.parametrize("script", SCRIPTS)
@pytest.mark.parametrize("pipx", [True, False], ids=["pipx", "pip"])
@pytest.mark.parametrize("stale", [False, True], ids=["first-install", "upgrade"])
def test_failed_install_exits_nonzero_and_starts_nothing(tmp_path, script, pipx, stale):
    code, out, calls = run_install(tmp_path, script, pipx=pipx, install_rc=1, stale=stale)
    assert code != 0, out
    assert "failed. Nothing was started." in out
    assert not [c for c in calls if c.startswith("live-clipper")], calls


@pytest.mark.parametrize("script", SCRIPTS)
def test_an_older_copy_first_on_path_is_never_started(tmp_path, script):
    code, out, calls = run_install(tmp_path, script, stale=True)
    assert code != 0, out
    assert f"is version '{OLD}', but version '{NEW}' was just installed" in out
    assert launches(calls) == [], calls


@pytest.mark.parametrize("script", SCRIPTS)
@pytest.mark.parametrize("pipx", [True, False], ids=["pipx", "pip"])
def test_success_starts_the_new_copy_once(tmp_path, script, pipx):
    code, out, calls = run_install(tmp_path, script, pipx=pipx, stale=not pipx)
    assert code == 0, out
    assert launches(calls) == [f"live-clipper={NEW} doctor", f"live-clipper={NEW} start"], calls
