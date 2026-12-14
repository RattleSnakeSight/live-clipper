import logging
import os
import sys
from pathlib import Path

import pytest
from fake_upstream import FakeUpstream
from selstore import SelStore

from live_clipper import __version__, logging_setup, update_gate
from live_clipper.db import Database

# The update check never leaves this machine in tests: app processes started by a test load
# tests/update_shim/sitecustomize.py, which points the check at this fake upstream ("current" unless a test
# changes it), and in-process code is pointed there directly.
UPSTREAM = FakeUpstream(__version__)
os.environ["LC_TEST_UPSTREAM"] = UPSTREAM.url
# the checkout too, so the shim can import the app whatever way it was installed
HERE = Path(__file__).parent
os.environ["PYTHONPATH"] = os.pathsep.join(
    [str(HERE / "update_shim"), str(HERE.parent), *filter(None, [os.environ.get("PYTHONPATH")])])
update_gate.project_manifest_url = update_gate.manifest_url  # kept for the test of the real address
update_gate.manifest_url = lambda: os.environ["LC_TEST_UPSTREAM"]


@pytest.fixture(scope="session", autouse=True)
def fixture_resources(tmp_path_factory):
    """Release Windows file locks in this run's test and session fixtures."""
    base = tmp_path_factory.getbasetemp()
    connect = Database.conn
    init_store = SelStore.__init__
    connections = {}

    def track(connection, filename):
        if connection not in connections:
            path = Path(filename).resolve()
            if path.is_relative_to(base):
                connections[connection] = path
        return connection

    def test_connection(db):
        return track(connect(db), db.path)

    def test_store(store, path):
        init_store(store, path)
        track(store.db, path)

    def close_under(folder):
        if not folder.is_relative_to(base):
            raise ValueError("Expected a directory in this test run")
        for connection, path in list(connections.items()):
            if path.is_relative_to(folder):
                connection.close()
                del connections[connection]
        for handler in list(logging_setup._handlers):
            if not isinstance(handler, logging.FileHandler):
                continue
            if Path(handler.baseFilename).resolve().is_relative_to(folder):
                logging.getLogger().removeHandler(handler)
                handler.close()
                logging_setup._handlers.remove(handler)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Database, "conn", test_connection)
        patch.setattr(SelStore, "__init__", test_store)
        try:
            yield close_under
        finally:
            close_under(base)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch, fixture_resources):
    """Every test gets its own data dir so nothing touches the real one."""
    root = tmp_path / "home"
    monkeypatch.setenv("LIVE_CLIPPER_HOME", str(root))
    monkeypatch.setitem(sys.modules, "keyring", None)  # vault key file, never the OS keyring
    try:
        yield root
    finally:
        fixture_resources(tmp_path)


@pytest.fixture
def upstream():
    """The shared fake upstream, put back to "current" and a clean count after the test."""
    UPSTREAM.version, UPSTREAM.mode, UPSTREAM.hits, UPSTREAM.not_modified = __version__, "", 0, 0
    yield UPSTREAM
    UPSTREAM.version, UPSTREAM.mode = __version__, ""
