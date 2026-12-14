"""Explicit Windows login repair. Only replace the action of a verified existing task."""

import csv
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from contextlib import nullcontext
from pathlib import Path, PureWindowsPath

from . import autostart
from .proc import BACKGROUND

_NS = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
_TASK = "\\" + autostart.TASK_NAME
_UNSAFE = "Cannot verify this as the current user's Live Clipper login task. Check it in Task Scheduler."
_OEM = "oem" if os.name == "nt" else "utf-8"


class RepairError(autostart.LoginTaskError):
    """An explanation safe to show without disclosing scheduler data."""


def _run(tool: str, *args: str) -> bytes:
    try:
        exe = Path(os.environ["SystemRoot"]) / "System32" / tool
        result = subprocess.run([str(exe), *args], capture_output=True, stdin=subprocess.DEVNULL,
                                check=True, timeout=15, **BACKGROUND)
    except (KeyError, OSError, subprocess.SubprocessError) as exc:
        raise RepairError("Windows could not complete the login task operation.") from exc
    return result.stdout


def _identity() -> set[str]:
    raw = _run("whoami.exe", "/user", "/fo", "csv", "/nh")
    try:
        name, sid = next(csv.reader([raw.decode(_OEM).strip()], strict=True))
        if not name or not re.fullmatch(r"S-1-(?:[0-9]+-)+[0-9]+", sid):
            raise ValueError
    except (csv.Error, UnicodeError, ValueError, StopIteration) as exc:
        raise RepairError("Cannot verify the signed-in Windows user.") from exc
    return {name.casefold(), sid.casefold()}


def _query() -> bytes:
    try:
        return _run("schtasks.exe", "/Query", "/TN", _TASK, "/XML")
    except RepairError as exc:
        raise RepairError("The Live Clipper login task is missing or unreadable.") from exc


def _parse(raw: bytes) -> ET.Element:
    # Redirected schtasks output may carry a UTF-16 declaration even on a byte-oriented pipe.
    try:
        if not raw or len(raw) > 256 * 1024:
            raise ValueError
        if raw.startswith((b"\xff\xfe", b"\xfe\xff", b"<\x00", b"\x00<")):
            text = raw.decode("utf-16-be" if raw.startswith(b"\x00<") else "utf-16")
        else:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeError:
                text = raw.decode(_OEM)
        if "<!" in text:
            raise ValueError
        return ET.fromstring(text.strip())
    except (ValueError, ET.ParseError) as exc:
        raise RepairError("Windows returned unreadable login task XML.") from exc


def _one(parent: ET.Element, tag: str) -> ET.Element:
    nodes = parent.findall(_NS + tag)
    if len(nodes) != 1:
        raise RepairError(_UNSAFE)
    return nodes[0]


def _value(parent: ET.Element, tag: str) -> str:
    element = _one(parent, tag)
    if len(element) or not element.text:
        raise RepairError(_UNSAFE)
    return element.text


def _snapshot(raw: bytes, users: set[str]) -> tuple[tuple[str, str], bytes]:
    task = _parse(raw)
    info = _one(task, "RegistrationInfo")
    triggers = _one(task, "Triggers")
    trigger = _one(triggers, "LogonTrigger")
    principals = _one(task, "Principals")
    principal = _one(principals, "Principal")
    actions = _one(task, "Actions")
    action = _one(actions, "Exec")
    if (task.tag != _NS + "Task" or _value(info, "Description") != "Start Live Clipper at login"
            or any(uri.text != _TASK for uri in info.findall(_NS + "URI"))
            or len(triggers) != 1 or len(principals) != 1 or len(actions) != 1 or len(action) != 2
            or principal.get("id") != "Author" or actions.get("Context") != "Author"
            or _value(principal, "LogonType") != "InteractiveToken"
            or _value(principal, "RunLevel") != "LeastPrivilege"
            or _value(principal, "UserId").casefold() not in users
            or _value(trigger, "UserId").casefold() not in users):
        raise RepairError(_UNSAFE)
    if _value(_one(task, "Settings"), "Enabled") != "true" or _value(trigger, "Enabled") != "true":
        raise RepairError("The login task or its trigger is disabled. Repair will not enable it.")
    launch = _value(action, "Command").casefold(), _value(action, "Arguments")
    # Only these two values may change. Compare all other settings, trigger details,
    # principals and registration metadata, ignoring formatting between elements.
    for tag in ("Command", "Arguments"):
        _one(action, tag).text = None
    for node in task.iter():
        if len(node) and node.text and node.text.isspace():
            node.text = None
        if node.tail and node.tail.isspace():
            node.tail = None
    try:
        return launch, ET.tostring(task, encoding="utf-8")
    except RecursionError as exc:
        raise RepairError(_UNSAFE) from exc


def repair(*, apply: bool = False) -> str:
    if sys.platform != "win32":
        raise RepairError("Login task repair is available on Windows only.")
    with autostart.windows_task_guard() if apply else nullcontext():
        return _inspect_and_repair(apply)


def _inspect_and_repair(apply: bool) -> str:
    before = _query()
    users = _identity()
    action, definition = _snapshot(before, users)
    exe = PureWindowsPath(sys.executable)
    if exe.name.lower() not in ("python.exe", "pythonw.exe") or not exe.is_absolute():
        raise RepairError(_UNSAFE)
    legacy = (str(exe.with_name("python.exe")).casefold(), subprocess.list2cmdline(autostart.startup_args()))
    if action == legacy and not apply:
        return ("The login task uses python.exe. No changes made. "
                "Run live-clipper service repair --apply with the same data folder to use pythonw.exe.")
    cmd = autostart.launch_command()
    target = (cmd[0].casefold(), subprocess.list2cmdline(cmd[1:]))
    if action == target:
        return "The login task already uses the windowless launcher."
    if action != legacy or not apply or PureWindowsPath(cmd[0]).name.lower() != "pythonw.exe":
        raise RepairError("Login command differs from this installation. Check the installation and --home.")

    # Other programs do not share our guard. /Change has no expected-version argument.
    # Keep the last check adjacent to the write, then verify the entire definition.
    command = subprocess.list2cmdline(cmd)
    if _query() != before:
        raise RepairError("The login task changed during inspection. Check it again before repairing.")
    try:
        _run("schtasks.exe", "/Change", "/TN", _TASK, "/TR", command)
        if _snapshot(_query(), users) != (target, definition):
            raise RepairError(_UNSAFE)
    except RepairError as exc:
        # A rollback could overwrite the other writer's version too.
        raise RepairError("Could not verify the repair. The task may have changed. "
                          "Check Live Clipper in Task Scheduler before trying again.") from exc
    return "Updated and verified the existing login task. It will use pythonw.exe at the next login."
