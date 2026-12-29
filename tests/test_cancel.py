"""A real process and a real SIGINT, the first signal GitHub sends on a cancel
or when a job passes its time limit (then SIGTERM after 7.5 s, then a kill)."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.stub_api import Stub, ok, organic

ROOT = Path(__file__).resolve().parent.parent
RUNNER = """
import sys, datetime
sys.path.insert(0, {root!r})
import track
sys.exit(track.main(dict(__import__("os").environ), base_url={url!r},
                    today=datetime.date(2026, 12, 28)))
"""


@unittest.skipIf(os.name != "posix", "signals")
class Cancel(unittest.TestCase):
    def test_sigint_keeps_finished_rows_and_exits_before_sigterm(self):
        """Why: on a cancel the runner sends SIGINT and waits 7.5 s; a run that
        is waiting out its hourly limit must save what it has and exit in time.
        Falsified by: writing the files only after the last keyword."""
        stub = Stub()
        self.addCleanup(stub.close)
        stub.script["a"] = [ok([organic(3, "https://a.com/")])]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "kw.txt").write_text("a\nb\n", encoding="utf-8")
            env = {**os.environ, "SEOFETCH_API_KEY": "sof_live_TEST",
                   "INPUT_KEYWORDS_FILE": str(tmp / "kw.txt"), "INPUT_DOMAIN": "a.com",
                   "INPUT_OUTPUT_DIR": str(tmp / "ranks"), "INPUT_MAX_CREDITS": "10",
                   "INPUT_MAX_PER_HOUR": "1", "INPUT_CONCURRENCY": "1",
                   "GITHUB_OUTPUT": str(tmp / "out")}
            proc = subprocess.Popen(
                [sys.executable, "-c", RUNNER.format(root=str(ROOT), url=stub.url)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            deadline = time.monotonic() + 20
            while not stub.calls and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.5)  # "a" is answered; "b" is waiting out the hour
            started = time.monotonic()
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=7.5)
            took = time.monotonic() - started
            rows = json.loads((tmp / "ranks" / "2026-12-28.json").read_text(encoding="utf-8"))
            self.assertEqual([(r["query"], r["rank"]) for r in rows], [("a", 3)])
            self.assertIn("credits-charged=1\n", (tmp / "out").read_text())
            self.assertLess(took, 7.5)
            self.assertEqual(len(stub.calls), 1)
