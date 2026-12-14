"""Exercise fixture cleanup and isolation, including real pytest teardown in a disposable project."""

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from selstore import SelStore

from live_clipper import logging_setup


def test_cleanup_releases_only_the_finished_fixtures_handles(tmp_path, fixture_resources):
    finished = tmp_path / "finished"
    finished.mkdir()
    store = SelStore(finished / "select.db")
    sibling = SelStore(tmp_path / "sibling.db")
    logging_setup.setup_logging(finished, console=False)
    handler, = logging_setup._handlers
    fixture_resources(finished)
    with pytest.raises(sqlite3.ProgrammingError):
        store.db.execute("SELECT 1")
    assert handler.stream is None
    assert handler not in logging_setup._handlers
    assert sibling.db.execute("SELECT 1").fetchone()[0] == 1
    shutil.rmtree(finished)


@pytest.mark.parametrize("outcome", ["pass", "fail", "interrupt"])
def test_disposable_fixtures_are_isolated_and_removed(tmp_path, outcome):
    project = tmp_path / "project"
    project.mkdir()
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    shutil.copyfile(Path(__file__).resolve().parents[1] / "conftest.py", project / "conftest.py")
    parent = tmp_path / "shared"
    older = parent / "lc-test-previous" / "fixtures"
    older.mkdir(parents=True)
    sentinel = older / "keep.txt"
    sentinel.write_bytes(b"previous run")
    (parent / "keep.txt").write_bytes(b"unrelated")
    (project / "test_sample.py").write_text(
        """
import os
from pathlib import Path

previous = []

def test_one(tmp_path, tmp_path_factory):
    shared = tmp_path_factory.mktemp("session") / "media"
    shared.write_bytes(b"session")
    media = tmp_path / "media"
    media.write_bytes(b"disposable")
    previous.extend([media, shared])
    try:
        (tmp_path / "link").symlink_to(Path(os.environ["SENTINEL"]).parent, target_is_directory=True)
    except OSError:
        pass  # Windows may disallow symlinks

def test_two(tmp_path):
    media, shared = previous
    assert not media.exists()
    assert shared.read_bytes() == b"session"
    (tmp_path / "more").write_bytes(b"disposable")
    if os.environ["OUTCOME"] == "fail":
        raise AssertionError("intentional failure")
    if os.environ["OUTCOME"] == "interrupt":
        raise KeyboardInterrupt()
""", encoding="utf-8")
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", OUTCOME=outcome, SENTINEL=str(sentinel))
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--basetemp", str(parent)],
        cwd=project, env=env, capture_output=True, text=True, timeout=60,
    )
    output = result.stdout + result.stderr
    assert result.returncode == {"pass": 0, "fail": 1, "interrupt": 2}[outcome], output
    if outcome == "fail":
        assert "intentional failure" in output, output
    assert "Test workspace retained" not in output
    assert set(parent.iterdir()) == {older.parent, parent / "keep.txt"}
    assert sentinel.read_bytes() == b"previous run"
    assert (parent / "keep.txt").read_bytes() == b"unrelated"
