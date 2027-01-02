"""Time the solution inside its prepared runtime."""

import signal
import subprocess
import sys
import time
from pathlib import Path


def run(command, measurement):
    started = time.monotonic_ns()
    child = subprocess.Popen(command)

    def stop(_signal, _frame):
        child.kill()

    # Docker signals this supervisor if the scorer finishes first.
    signal.signal(signal.SIGTERM, stop)
    status = child.wait()
    elapsed = time.monotonic_ns() - started
    Path(measurement).write_text(str(elapsed))
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[2:], sys.argv[1]))
