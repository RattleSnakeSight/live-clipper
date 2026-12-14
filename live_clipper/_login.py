"""Run from base pythonw with -I -S only when the virtual environment lacks its own pythonw."""

import subprocess
import sys

if __name__ == "__main__":
    # The original interpreter owns Live Clipper and its dependencies. Keep the argument
    # boundaries intact and return the startup result to Task Scheduler.
    result = subprocess.run(sys.argv[1:], creationflags=subprocess.CREATE_NO_WINDOW)
    raise SystemExit(result.returncode)
