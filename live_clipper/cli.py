"""Command line: `live-clipper <command>` (same as `python -m live_clipper`)."""

import argparse
import importlib.metadata
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

import httpx

from . import __version__, autostart, skillinstall
from .instance_lock import InstanceLockError
from .paths import SUBDIRS, Paths, get_paths
from .proc import BACKGROUND
from .supervisor import read_lock, spawn_kwargs

DEFAULT_PORT = 8765


def _wait(pred, timeout: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.2)
    return False


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _pick_port(port: int) -> int:
    if _port_free(port):
        return port
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _local(method: str, port: int, path: str, **kw) -> httpx.Response:
    """A request to this computer's own app: never through a proxy from the environment (it would see the
    token, and a broken one would make the app look down), never redirected."""
    url = f"http://127.0.0.1:{port}{path}"
    return httpx.request(method, url, trust_env=False, follow_redirects=False, **kw)


def _health(port: int) -> dict | None:
    try:
        return _local("GET", port, "/api/health", timeout=2).json()
    except (httpx.HTTPError, ValueError):
        return None


def _check_update(port: int, kind: str) -> dict | None:
    """Ask the running app to check for an update now (it owns the check and its result)."""
    token = (get_paths().state / "token").read_text().strip()
    try:
        r = _local("POST", port, "/api/update/check", json={"kind": kind},
                   headers={"Authorization": f"Bearer {token}"}, timeout=20)
        return r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


ERRORS = {"offline": "no connection", "timeout": "no answer in time", "rate_limited": "too many requests",
          "unavailable": "the update source did not answer", "bad_response": "an answer it could not read",
          "proxy": "the system proxy setting cannot be used"}


def report_update(u: dict | None) -> None:
    u = u or {}
    state = u.get("state")
    if state == "pending":
        print(f"Update pending: Live Clipper {u['available']} is available (this is {u['installed']}).\n"
              "It will not watch, clip or post until it is updated. Update: live-clipper update\n"
              "(it stops the app, installs the new version and starts it again; your data is kept).")
    elif state == "unknown":
        why = ERRORS.get(str(u.get("error")), "unknown error")
        print(f"Live Clipper could not check for updates ({why}).\n"
              "It does not start its normal work until a check works, and tries again by itself.")
    elif state == "checking":
        print("Live Clipper is still checking for updates; the browser tab shows the result.")


def _open_ui(port: int, no_browser: bool) -> None:
    token = (get_paths().state / "token").read_text().strip()
    url = f"http://127.0.0.1:{port}/?t={token}"
    print(f"Live Clipper: {url}")
    if not no_browser:
        webbrowser.open(url)


def cmd_start(args) -> int:
    info = read_lock(get_paths())
    if info:
        if info.get("role") == "worker":
            print("Live Clipper has a surviving worker without its supervisor. Stop it, then start again.")
            return 1
        running = (_health(info["port"]) or {}).get("version")
        if not running:
            print("Live Clipper owns the instance lock but is not responding. See `live-clipper logs`.")
            return 1
        if running != __version__:
            # the program was upgraded while the old one kept running: finish the update with a restart
            print(f"Live Clipper {running} is still running; restarting it as {__version__}.")
            if cmd_stop():
                return 1
        else:
            print("Live Clipper is already running.")
            report_update(_check_update(info["port"], "open"))
            _open_ui(info["port"], args.no_browser)
            return 0
    port = _pick_port(args.port)
    if args.foreground:
        from . import supervisor

        def opener():
            if _wait(lambda: _health(port), 60):
                report_update(_check_update(port, "after_start"))
                if not args.no_browser:
                    _open_ui(port, False)

        threading.Thread(target=opener, daemon=True).start()
        return supervisor.main(["--port", str(port)])
    cmd = [sys.executable, "-P", "-m", "live_clipper.supervisor", "--port", str(port)]  # -P: not cwd's code
    subprocess.Popen(cmd, **spawn_kwargs())
    if not _wait(lambda: _health(port), 60):
        print("Live Clipper did not start. See `live-clipper logs`.")
        return 1
    report_update(_check_update(port, "after_start"))
    _open_ui(port, args.no_browser)
    return 0


def cmd_stop(args=None) -> int:
    paths = get_paths()
    info = read_lock(paths)
    if not info:
        print("Live Clipper is not running.")
        return 0
    (paths.state / "stop").write_text("")
    (paths.state / "worker.stop").write_text("")
    def stopped():
        try:
            current = read_lock(paths)
            return current is None
        except InstanceLockError:
            return False  # metadata may disappear just before the guard closes

    if not _wait(stopped, 30):
        print("Live Clipper did not stop. Its lock is kept; no process was killed by PID or image name. "
              "Check `live-clipper logs` before trying again.")
        return 1
    print("Live Clipper stopped.")
    return 0


def cmd_status(args) -> int:
    info = read_lock(get_paths())
    health = _health(info["port"]) if info else None
    if health:
        print(json.dumps({**health, "port": info["port"],
                          "supervisor_pid": info["pid"] if info.get("role") != "worker" else None,
                          "owner": info.get("role", "supervisor")}, indent=2))
        return 0
    print(json.dumps({"status": "not responding" if info else "stopped"}))
    return 1


def cmd_logs(args) -> int:
    path = get_paths().logs / "live-clipper.log"
    if not path.exists():
        print("No logs yet.")
        return 0
    data = path.read_bytes()
    print("\n".join(data.decode("utf-8", "replace").splitlines()[-200:]))
    pos = len(data)
    try:
        while args.follow:
            time.sleep(0.5)
            size = path.stat().st_size if path.exists() else 0
            pos = 0 if size < pos else pos  # file was rotated
            if size > pos:
                with open(path, "rb") as f:  # reopen each time so log rotation is never blocked
                    f.seek(pos)
                    chunk = f.read()
                pos += len(chunk)
                print(chunk.decode("utf-8", "replace"), end="", flush=True)
    except KeyboardInterrupt:
        pass
    return 0


def cmd_doctor(args) -> int:
    paths = get_paths()
    try:
        with tempfile.NamedTemporaryFile(dir=paths.root) as probe:
            probe.write(b"ok")
        writable = True
    except OSError:
        writable = False
    free_gb = shutil.disk_usage(paths.root).free / 1e9
    running = read_lock(paths)
    port_ok = _port_free(DEFAULT_PORT) or bool(running and running["port"] == DEFAULT_PORT)
    missing = "not found: install ffmpeg"
    checks = [
        ("Python >= 3.11", sys.version_info >= (3, 11), platform.python_version()),
        ("ffmpeg on PATH", bool(shutil.which("ffmpeg")), shutil.which("ffmpeg") or missing),
        ("ffprobe on PATH", bool(shutil.which("ffprobe")), shutil.which("ffprobe") or missing),
        _ffmpeg_filters_check(),
        ("Data dir writable", writable, str(paths.root)),
        ("Disk space (>= 2 GB free)", free_gb >= 2, f"{free_gb:.1f} GB free"),
        (f"Port {DEFAULT_PORT}", port_ok, "free" if port_ok else "in use; another free port will be used"),
    ]
    for name, ok, detail in checks:
        print(f"[{'ok' if ok else 'FAIL'}] {name}: {detail}")
    return 0 if all(ok for _, ok, _ in checks) else 1


REQUIRED_FILTERS = ("ass", "drawtext")


def _ffmpeg_filters_check() -> tuple[str, bool, str]:
    """Captions and titles need ffmpeg built with libass and libfreetype (Homebrew: ffmpeg-full)."""
    name = "ffmpeg caption filters (ass, drawtext)"
    exe = shutil.which("ffmpeg")
    if not exe:
        return name, False, "ffmpeg not found"
    try:
        cmd = [exe, "-hide_banner", "-filters"]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, **BACKGROUND).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return name, False, f"could not run ffmpeg: {exc}"
    have = {line.split()[1] for line in out.splitlines() if len(line.split()) > 2}
    lacking = [f for f in REQUIRED_FILTERS if f not in have]
    if lacking:
        hint = "install a full ffmpeg build (macOS: brew install ffmpeg-full)"
        return name, False, f"missing {', '.join(lacking)}: {hint}"
    return name, True, "present"


def install_source(direct_url: dict | None) -> str | None:
    """What to pass to pip, from pip's PEP 610 record of the original install. None = editable checkout."""
    if not direct_url:
        return "live-clipper"
    if "vcs_info" in direct_url:
        return f"{direct_url['vcs_info']['vcs']}+{direct_url['url']}"
    if direct_url.get("dir_info", {}).get("editable"):
        return None
    return direct_url["url"]


def _direct_url() -> dict | None:
    try:
        text = importlib.metadata.distribution("live-clipper").read_text("direct_url.json")
    except importlib.metadata.PackageNotFoundError:
        return None
    return json.loads(text) if text else None


def check_now() -> int:
    """`live-clipper update --check`: one check from this terminal, without the app."""
    from .update_gate import CheckFailed, fetch_latest, is_newer

    try:
        available, _ = fetch_latest()
    except CheckFailed as e:
        print(f"Could not check for updates ({ERRORS[e.code]}).")
        return 2
    if available and is_newer(available, __version__):
        print(f"Update pending: Live Clipper {available} is available (this is {__version__}). "
              "Update: live-clipper update")
        return 1
    print(f"Up to date: this is {__version__} (the newest release on main is {available}).")
    return 0


def cmd_update(args) -> int:
    if args.check:
        return check_now()
    source = args.source or install_source(_direct_url())
    if source is None:
        print("This is an editable (developer) install: update it with `git pull`.")
        return 0
    was_running = read_lock(get_paths()) is not None
    if was_running and cmd_stop():
        return 1
    rc = subprocess.call([sys.executable, "-m", "pip", "install", "--upgrade", source])
    if was_running:  # the new version, from the same environment; it checks for updates as it starts
        flags = ["--no-browser"] if args.no_browser else []
        subprocess.call([sys.executable, "-P", "-m", "live_clipper", "start", *flags])
    return rc


def _purge_target() -> Path | None:
    """Inspect an existing installation without creating evidence of ownership in a user-selected folder."""
    root = get_paths(create=False).root
    try:
        if not root.is_absolute() or ".." in root.parts or root.parent == root:
            return None
        real = root.resolve(strict=True)
        home = Path.home().resolve()
        if real == home or real in home.parents or os.path.ismount(real):
            return None
        if real != root.parent.resolve(strict=True) / root.name:
            return None
        children = list(real.iterdir())
        names = {child.name for child in children}
        if not set(SUBDIRS) <= names <= {*SUBDIRS, "models", "sandbox"}:
            return None
        for child in children:
            if not child.is_dir() or child.resolve(strict=True) != child or os.path.ismount(child):
                return None
        db = Paths(real).db_file
        if db.is_file() and not db.is_symlink():
            return real
    except (OSError, RuntimeError):
        pass  # missing, inaccessible or a link loop
    return None


def cmd_uninstall(args) -> int:
    root = _purge_target() if args.purge_data else None
    if args.purge_data and root is None:
        print("Refusing to delete data. Check the data folder and its contents. "
              "Use uninstall without --purge-data to keep the folder.")
        return 1
    if cmd_stop():
        return 1
    if autostart.is_installed():
        autostart.uninstall()
        print("Removed start-at-login.")
    if root is not None:
        if args.yes or input(f"Delete ALL Live Clipper data in {root}? [y/N] ").strip().lower() == "y":
            if _purge_target() != root:
                print("The data folder changed. Refusing to delete it.")
                return 1
            try:
                shutil.rmtree(root)
            except OSError:
                print("Could not finish deleting the data folder. Some files may remain.")
                return 1
            print("Data deleted.")
        else:
            print("Data kept.")
    print("To remove the program itself run one of:\n"
          "  pipx uninstall live-clipper\n"
          f"  \"{sys.executable}\" -m pip uninstall live-clipper")
    return 0


def cmd_service(args) -> int:
    if args.action == "repair":
        from . import login_repair

        print(login_repair.repair(apply=args.apply))
    elif args.action == "install":
        autostart.install()
        print("Live Clipper will start at login.")
    elif args.action == "uninstall":
        autostart.uninstall()
        print("Start at login removed.")
    else:
        print("installed" if autostart.is_installed() else "not installed")
    return 0


def cmd_skill(args) -> int:
    if args.action == "path":
        print(skillinstall.SOURCE)
        return 0
    folders = skillinstall.targets(args.agent, args.dest, args.project, Path.home(), Path.cwd())
    try:
        skillinstall.install(folders)
    except OSError as e:  # for example --dest names a file, or the folder is read-only
        print(f"Could not install the skill: {e}", file=sys.stderr)
        return 1
    for folder in folders:
        print(f"Installed {folder / 'SKILL.md'}")
    print("Restart your agent so it picks the skill up.")
    print("The agent can also set up platform keys for you: see `live-clipper agent --help`.")
    return 0


def cmd_agent(args) -> int:
    from . import agent_helper, agent_setup

    state = get_paths().state
    if args.action == "pair":
        p = agent_setup.pair(state, args.agent)
        print(f"Paired {agent_setup.AGENTS[p['agent']]} with this Live Clipper ({get_paths().root}).")
        print("Start the helper with `live-clipper agent serve`; the customer asks for keys in the app.")
        print("To withdraw access: `live-clipper agent unpair`, or Settings > Agent setup > Revoke.")
        return 0
    if args.action == "unpair":
        print("Agent access removed." if agent_setup.unpair(state) else "No agent was paired.")
        return 0
    if args.action == "status":
        p = agent_setup.read_pairing(state)
        root = str(get_paths(create=False).root)
        print(json.dumps({"paired": p["agent"] if p else None, "data_folder": root}))
        return 0 if p else 1
    try:
        return agent_helper.serve(once=args.once, max_wait=args.max_wait)
    except KeyboardInterrupt:
        print("Helper stopped.")
        return 0


def _learning():
    """The app's own database (migrated, safe while the app runs) and its clip settings."""
    from .config import Settings
    from .db import KV, Database
    from .store import Store

    paths = get_paths()
    db = Database(paths.db_file)
    db.migrate()
    return Store(db), Settings.from_kv(KV(db, "settings_kv"), paths.media)


def cmd_metrics(args) -> int:
    from . import post_metrics

    store, _ = _learning()
    try:
        out = post_metrics.import_file(store.db, Path(args.file), dry_run=args.dry_run)
    except (OSError, ValueError) as exc:
        print(f"Could not read {args.file}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2))
    return 0


def _study(store, args) -> int:
    from . import openings_study, post_metrics

    changes = [x for x in ("on", "off", "receipts") if getattr(args, x)]
    if len(changes) > 1 or (args.dry_run and not args.receipts) or (args.dry_run and len(changes) > 1):
        print("use one of --on, --off or --receipts at a time; --dry-run goes only with --receipts",
              file=sys.stderr)
        return 2
    try:
        if args.on or args.off:
            openings_study.switch(store.db, bool(args.on), args.profile or "", args.language)
        if args.receipts:
            out = post_metrics.import_file(store.db, Path(args.receipts), dry_run=args.dry_run, receipt=True)
            print(json.dumps(out, indent=2))
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(openings_study.report(store, form=not args.dry_run), indent=2))
    return 0


def cmd_learn(args) -> int:
    from . import learning_loops

    if args.action == "loops":
        for lp in learning_loops.LOOPS:
            print(f"{lp.id:22} {lp.primary:10} {'described only ' if lp.exploratory else ''}{lp.question}")
        return 0
    store, settings = _learning()
    if args.action == "study":
        return _study(store, args)
    if args.action == "change":
        if not args.loop or not args.what:
            print("learn change needs --loop and --what", file=sys.stderr)
            return 2
        from .post_metrics import _time
        try:
            since = _time(args.since) if args.since else None
            cid = learning_loops.record_change(store, args.loop, args.what, since)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"Recorded change #{cid}; later snapshots judge it (nothing in the app was changed).")
        return 0
    report = learning_loops.snapshot(store, settings, save=not args.no_save)
    print(json.dumps(report, indent=2, default=str) if args.json else learning_loops.render(report))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="live-clipper", description="Local live-stream clipper.")
    p.add_argument("--home", help="data folder to use (same as setting LIVE_CLIPPER_HOME)")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("start", help="start in the background and open the browser")
    s.add_argument("--port", type=int, default=DEFAULT_PORT)
    s.add_argument("--no-browser", action="store_true")
    s.add_argument("--foreground", action="store_true", help="run in this terminal (Ctrl+C stops)")
    s.set_defaults(func=cmd_start)
    sub.add_parser("stop", help="stop the running app").set_defaults(func=cmd_stop)
    sub.add_parser("status", help="print health as JSON").set_defaults(func=cmd_status)
    s = sub.add_parser("logs", help="print recent log lines")
    s.add_argument("--follow", "-f", action="store_true")
    s.set_defaults(func=cmd_logs)
    sub.add_parser("doctor", help="check this machine can run Live Clipper").set_defaults(func=cmd_doctor)
    s = sub.add_parser("update", help="upgrade the program (data is kept)")
    s.add_argument("--source", help="pip requirement or URL to install from")
    s.add_argument("--check", action="store_true", help="only check whether a newer version exists")
    s.add_argument("--no-browser", action="store_true", help="do not open the browser after restarting")
    s.set_defaults(func=cmd_update)
    s = sub.add_parser("uninstall", help="stop, remove start-at-login, optionally delete data")
    s.add_argument("--purge-data", action="store_true")
    s.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    s.set_defaults(func=cmd_uninstall)
    s = sub.add_parser("service", help="start at login")
    actions = s.add_subparsers(dest="action", required=True)
    for action in ("install", "uninstall", "status"):
        actions.add_parser(action)
    repair = actions.add_parser("repair", allow_abbrev=False,
                                help="check an existing Windows login task for a console launch")
    repair.add_argument("--apply", action="store_true", help="switch a verified task to pythonw.exe")
    s.set_defaults(func=cmd_service)
    s = sub.add_parser("skill", help="install the agent skill or print its path")
    s.add_argument("action", choices=["install", "path"])
    s.add_argument("--agent", choices=[*skillinstall.FOLDERS, "all"], default="claude")
    s.add_argument("--project", action="store_true", help="install the Claude skill into ./.claude/skills")
    s.add_argument("--dest", type=Path, help="skills folder to use instead of the agent's default")
    s.set_defaults(func=cmd_skill)
    s = sub.add_parser("agent", help="let the agent that installed Live Clipper set up platform keys",
                       description="pair: let this agent answer key requests (ask the customer first). "
                                   "serve: run the helper that answers them. unpair: withdraw access.")
    s.add_argument("action", choices=["pair", "serve", "unpair", "status"])
    s.add_argument("--agent", choices=["claude", "codex"], default="claude",
                   help="the installing agent (pair)")
    s.add_argument("--once", action="store_true", help="serve: answer one request, then exit")
    s.add_argument("--max-wait", type=float, default=0,
                   help="serve: stop after this many seconds without a request")
    s.set_defaults(func=cmd_agent)
    s = sub.add_parser("metrics", help="import post performance readings from a local CSV or JSON-lines file",
                       description="import: read a local file of post readings (see the guide page Learning "
                                   "from your posts). Nothing is fetched; rows are added, never overwritten.")
    s.add_argument("action", choices=["import"])
    s.add_argument("file", help="CSV with a header row, or JSON lines")
    s.add_argument("--dry-run", action="store_true", help="check and count, write nothing")
    s.set_defaults(func=cmd_metrics)
    s = sub.add_parser("learn", help="learning loops: what goes with better posts on your accounts",
                       description="report: run every loop and save a snapshot. change: record a change you "
                                   "made so later snapshots judge it. loops: list the loops. study: the "
                                   "opt-in openings study (on, off, receipts, status). Only study --on "
                                   "changes what the app renders.")
    s.add_argument("action", choices=["report", "change", "loops", "study"])
    s.add_argument("--json", action="store_true", help="report: the whole snapshot as JSON")
    s.add_argument("--no-save", action="store_true", help="report: do not store this snapshot")
    s.add_argument("--loop", help="change: the loop it belongs to (see learn loops)")
    s.add_argument("--what", help="change: what you changed, in your words")
    s.add_argument("--since", help="change: when it took effect (ISO-8601 with a time zone; default now)")
    s.add_argument("--on", action="store_true", help="study: start the openings study (needs --profile)")
    s.add_argument("--off", action="store_true", help="study: stop assigning at once")
    s.add_argument("--profile", help="study: the Instagram profile label used in receipts")
    s.add_argument("--language", default="en", help="study: the clips' and profile's language (en)")
    s.add_argument("--receipts", help="study: import confirmed post receipts (CSV or JSON lines)")
    s.add_argument("--dry-run", action="store_true", help="study --receipts: check and count, write nothing")
    s.set_defaults(func=cmd_learn)
    sub.add_parser("version").set_defaults(func=lambda a: print(__version__) or 0)
    args = p.parse_args(argv)
    if args.home:
        os.environ["LIVE_CLIPPER_HOME"] = args.home
    try:
        return args.func(args)
    except (InstanceLockError, autostart.LoginTaskError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
