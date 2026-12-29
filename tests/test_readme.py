"""The README's workflow, run as a new user would: one workflow file, an empty
repository, a commit step that pushes the results."""
import contextlib
import datetime
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import track
from tests.stub_api import Stub, error, ok, organic

ROOT = Path(__file__).resolve().parent.parent
try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


def workflow():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    block = re.search(r"```yaml\n(.*?)```", text, re.S).group(1)
    return yaml.safe_load("\n".join(line[3:] for line in block.splitlines()))


@unittest.skipIf(yaml is None or shutil.which("git") is None, "needs PyYAML and git")
class ReadmeWorkflow(unittest.TestCase):
    def test_workflow_matches_the_action(self):
        """Why: the README is the product's front door; a wrong input name or a
        commit step that skips on cancel loses a user's first run.
        Falsified by: `if: !cancelled()` on the commit step, or an input the
        action does not declare."""
        steps = workflow()["jobs"]["ranks"]["steps"]
        action = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
        tracker = next(s for s in steps if "seofetch-rank-tracker-action" in s.get("uses", ""))
        self.assertEqual(tracker["uses"], "calm-north/seofetch-rank-tracker-action@v1")
        self.assertLessEqual(set(tracker["with"]), set(action["inputs"]))
        required = {k for k, v in action["inputs"].items() if v.get("required")}
        self.assertLessEqual(required, set(tracker["with"]))
        commit = next(s for s in steps if s.get("name") == "Commit results")
        self.assertEqual(commit["if"], "${{ always() }}")
        self.assertEqual(workflow()["permissions"], {"contents": "write"})

    def test_first_run_commits_and_pushes_the_results(self):
        """Why: a measurement only counts once it is in the repository.
        Falsified by: a results folder the commit step does not add."""
        stub = Stub()
        self.addCleanup(stub.close)
        stub.script["winter pears"] = [ok([organic(4, "https://orchard.example/winter")])]
        stub.script["pear jam"] = [error(502, "upstream_error")]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            remote, repo = tmp / "remote.git", tmp / "repo"
            git = lambda *a, cwd=repo: subprocess.run(  # noqa: E731
                ["git", *a], cwd=cwd, check=True, capture_output=True, text=True)
            git("init", "-q", "--bare", str(remote), cwd=tmp)
            git("init", "-q", "-b", "main", str(repo), cwd=tmp)
            (repo / "keywords.txt").write_text("winter pears\npear jam\n", encoding="utf-8")
            git("add", "keywords.txt")
            git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
            git("remote", "add", "origin", str(remote))
            git("push", "-q", "-u", "origin", "main")
            step = workflow()["jobs"]["ranks"]["steps"][1]["with"]
            env = {"SEOFETCH_API_KEY": "sof_live_TEST",
                   "INPUT_KEYWORDS_FILE": str(repo / step["keywords-file"]),
                   "INPUT_DOMAIN": "orchard.example", "INPUT_OUTPUT_DIR": str(repo / "ranks"),
                   "INPUT_MAX_CREDITS": str(step["max-credits"]),
                   "GITHUB_STEP_SUMMARY": str(tmp / "summary.md")}
            with contextlib.redirect_stdout(io.StringIO()):
                code = track.main(env, base_url=stub.url, today=datetime.date(2026, 12, 28),
                                  sleep=lambda s: None)
            self.assertEqual(code, 1)  # one keyword failed; the commit step still runs
            commit = next(s for s in workflow()["jobs"]["ranks"]["steps"]
                          if s.get("name") == "Commit results")
            subprocess.run(["bash", "-e", "-c", commit["run"]], cwd=repo, check=True,
                           capture_output=True, env={**os.environ, "HOME": str(tmp)})
            pushed = git("ls-tree", "-r", "--name-only", "main", cwd=remote).stdout.split()
            self.assertEqual(sorted(pushed), ["keywords.txt", "ranks/2026-12-28.csv",
                                              "ranks/2026-12-28.json", "ranks/latest.json"])
            summary = (tmp / "summary.md").read_text(encoding="utf-8")
            self.assertIn("| Measured today (ranked or not ranked) | 1 |", summary)
            self.assertIn("| Failed (an earlier answer, if any, is kept) | 1 |", summary)

    def test_cost_preview_spends_nothing(self):
        """Why: the README promises max-credits: 1 shows the cost of a list of
        two or more keywords without spending anything.
        Falsified by: checking the budget after the first call."""
        stub = Stub()
        self.addCleanup(stub.close)
        with tempfile.TemporaryDirectory() as tmp:
            kw = Path(tmp) / "kw.txt"
            kw.write_text("a\nb\nc\n", encoding="utf-8")
            log = io.StringIO()
            with contextlib.redirect_stdout(log):
                code = track.main({"SEOFETCH_API_KEY": "sof_live_TEST",
                                   "INPUT_KEYWORDS_FILE": str(kw), "INPUT_DOMAIN": "a.com",
                                   "INPUT_OUTPUT_DIR": str(Path(tmp) / "r"),
                                   "INPUT_MAX_CREDITS": "1", "INPUT_DEPTH": "100"},
                                  base_url=stub.url)
        self.assertEqual((code, stub.calls), (1, []))
        self.assertIn("3 keywords at depth 100 cost 30 credits", log.getvalue())
