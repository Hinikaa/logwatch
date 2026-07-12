"""Run with: python3 test_logwatch.py -- runs the real script as a subprocess
against a real file on disk, including a rotation mid-run."""

import os
import subprocess
import sys
import tempfile
import time

SCRIPT = os.path.join(os.path.dirname(__file__), "logwatch.py")


def test_matches_trigger_exec_and_survive_rotation():
    with tempfile.TemporaryDirectory() as tmp:
        log_path = os.path.join(tmp, "app.log")
        hits_path = os.path.join(tmp, "hits.txt")
        open(log_path, "w").close()

        proc = subprocess.Popen(
            [sys.executable, SCRIPT, log_path, r"ERROR",
             "--exec", f"echo '{{line}}' >> {hits_path}", "--poll-interval", "0.1"],
        )
        try:
            time.sleep(0.3)  # let it seek to EOF before we start appending

            with open(log_path, "a") as f:
                f.write("INFO starting up\n")
                f.write("ERROR disk full\n")
            time.sleep(0.5)

            # simulate logrotate: rename the old file away, create a fresh one at the same path
            os.rename(log_path, log_path + ".1")
            with open(log_path, "w") as f:
                f.write("ERROR after rotation\n")
            time.sleep(0.5)

            assert os.path.exists(hits_path), "expected at least one match to have run the --exec hook"
            with open(hits_path) as f:
                hits = f.read()
            assert "disk full" in hits, "expected the pre-rotation match to be caught"
            assert "after rotation" in hits, "expected the post-rotation match to be caught (rotation handling)"
        finally:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    test_matches_trigger_exec_and_survive_rotation()
    print("ok")
