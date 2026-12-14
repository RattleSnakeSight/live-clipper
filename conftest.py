"""Give each pytest invocation a private workspace, including runs with --basetemp."""

import gc
import os
import shutil
import tempfile
import warnings
from pathlib import Path

import pytest

_RUN = pytest.StashKey[Path]()


def _unchanged(folder: Path, original: os.stat_result) -> bool:
    return folder.resolve(strict=True) == folder and os.path.samestat(original, folder.lstat())


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    # pytest clears --basetemp on first use. Never pass a shared or pre-existing directory to it.
    parent = Path(config.option.basetemp or tempfile.gettempdir()).resolve()
    parent.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="lc-test-", dir=parent))
    identity = run.lstat()
    config.stash[_RUN] = run
    config.option.basetemp = str(run / "fixtures")

    def finish():
        try:
            if not _unchanged(run, identity):
                raise OSError("the run directory changed")
            run.rmdir()  # only if empty, including collection-only runs
        except (OSError, RuntimeError) as exc:
            warnings.warn(f"Test workspace retained at {run}: {exc}", pytest.PytestWarning, stacklevel=1)

    config.add_cleanup(finish)


@pytest.fixture(scope="session")
def tmp_path_factory(tmp_path_factory, pytestconfig):
    """Also clean session fixtures, failed tests and files held open during individual teardowns."""
    base = tmp_path_factory.getbasetemp()
    if base != pytestconfig.stash[_RUN] / "fixtures":
        raise pytest.UsageError("Expected an isolated test fixture directory.")
    identity = base.lstat()

    def cleanup():
        # Release cyclic references to SQLite connections before the final Windows cleanup.
        gc.collect()
        try:
            if _unchanged(base, identity):
                # A single locked file must not prevent cleanup of all other fixtures.
                shutil.rmtree(base, ignore_errors=True)
        except (OSError, RuntimeError):
            pass  # finish() reports a nonempty workspace without touching any other run

    pytestconfig.add_cleanup(cleanup)
    return tmp_path_factory


@pytest.fixture
def tmp_path(tmp_path, pytestconfig):
    """Release large media fixtures between tests instead of accumulating a whole suite on disk."""
    if tmp_path.parent != pytestconfig.stash[_RUN] / "fixtures":
        raise pytest.UsageError("Expected a private test directory.")
    identity = tmp_path.lstat()
    try:
        yield tmp_path
    finally:
        try:
            if _unchanged(tmp_path, identity):
                shutil.rmtree(tmp_path, ignore_errors=True)
        except (OSError, RuntimeError):
            pass  # already gone, or retried at session cleanup
