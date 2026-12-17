#!/usr/bin/python3
"""Rebuild and publish watch.json right after the app saves a link.

Started in the background by watch_store.rebuild_soon(). Only one runs at a time:
a second save while a rebuild is going just leaves a flag, and the running one
goes around again so the newest save always lands. Output goes to watch.log.
"""
import fcntl
import os
import subprocess
import time

HERE = os.path.dirname(os.path.abspath(__file__))
LOCK = os.path.join(HERE, ".rebuild.lock")
PENDING = os.path.join(HERE, ".rebuild-pending")
LOG = os.path.join(HERE, "watch.log")
SCRIPT = os.path.join(HERE, "cron-watch.sh")


def main():
    open(PENDING, "w").close()
    lf = open(LOCK, "a")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # one is already running; it will see the flag
    time.sleep(3)  # let a quick burst of saves land in one build
    for _ in range(5):
        if not os.path.exists(PENDING):
            break
        os.remove(PENDING)
        with open(LOG, "a") as log:
            log.write("(rebuild after a save)\n")
            log.flush()
            subprocess.run(["/bin/bash", SCRIPT], stdout=log, stderr=log, timeout=600,
                           env={**os.environ, "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                                "HOME": os.path.expanduser("~")})


if __name__ == "__main__":
    main()
