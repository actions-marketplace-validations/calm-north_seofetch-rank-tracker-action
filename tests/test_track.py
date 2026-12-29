import contextlib
import csv
import datetime
import io
import json
import os
import re
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import track
from tests.stub_api import DROP, Stub, error, ok, organic

ROOT = Path(__file__).resolve().parent.parent
KEY = "sof_live_TESTKEY"
DAY = datetime.date(2026, 12, 28)
RANKED = ok([organic(1, "https://other.com/"), organic(2, "https://www.a.com/page")])


class Clock:
    def __init__(self):
        self.now = 0.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Base(unittest.TestCase):
    def setUp(self):
        self.stub = Stub()
        self.addCleanup(self.stub.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.out = self.dir / "ranks"
        self.clock = Clock()

    def run_action(self, keywords=("shoes",), day=DAY, **env):
        (self.dir / "keywords.txt").write_text("\n".join(keywords) + "\n", encoding="utf-8")
        values = {
            "SEOFETCH_API_KEY": KEY,
            "INPUT_KEYWORDS_FILE": str(self.dir / "keywords.txt"),
            "INPUT_DOMAIN": "a.com",
            "INPUT_OUTPUT_DIR": str(self.out),
            "INPUT_MAX_CREDITS": "100",
            "GITHUB_OUTPUT": str(self.dir / "gh_output"),
        }
        values.update(env)
        log = io.StringIO()
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            code = track.main(values, base_url=self.stub.url, today=day,
                              sleep=self.clock.sleep, clock=self.clock)
        self.log = log.getvalue()
        return code

    def rows(self, name="latest.json"):
        return json.loads((self.out / name).read_text(encoding="utf-8"))

    def output(self):
        return (self.dir / "gh_output").read_text()

    def all_files(self):
        return "".join(p.read_text(encoding="utf-8") for p in self.dir.rglob("*") if p.is_file())


class RequestKey(unittest.TestCase):
    def test_key_is_deterministic_and_covers_every_dimension(self):
        """Why: a re-run of the same day must replay, not buy the search again,
        and a different market or depth must not collide with it.
        Falsified by: adding a random suffix, or hashing the query without the
        language."""
        args = [DAY, "desktop", "2840", 10, "en", "shoes"]
        key = track.request_key(*args)
        self.assertEqual(key, track.request_key(*args))
        self.assertRegex(key, r"^rt-2026-12-28-desktop-2840-10-[0-9a-f]{24}$")
        for index, other in enumerate(
                [datetime.date(2026, 12, 29), "mobile", "2826", 100, "de", "boots"]):
            changed = list(args)
            changed[index] = other
            self.assertNotEqual(key, track.request_key(*changed), other)

    def test_key_stays_valid_for_a_location_name(self):
        """Why: location accepts a country name, and a space in the key is a
        400 idempotency_key_invalid from the API.
        Falsified by: putting the location into the key unsanitised."""
        key = track.request_key(DAY, "desktop", "United States", 10, "en", "shoes")
        self.assertRegex(key, r"^[A-Za-z0-9_-]{8,255}$")


class SameSite(unittest.TestCase):
    def test_www_is_the_same_site_and_other_subdomains_are_not(self):
        """Why: a blog subdomain ranking is not the tracked site ranking.
        Falsified by: matching with host.endswith(domain)."""
        self.assertTrue(track.same_site("www.a.com", "a.com"))
        self.assertTrue(track.same_site("A.com", "www.a.com"))
        self.assertFalse(track.same_site("blog.a.com", "a.com"))
        self.assertFalse(track.same_site("nota.com", "a.com"))


class Run(Base):
    def test_writes_dated_and_latest_files_and_sends_the_documented_request(self):
        """Why: these columns are the product, and the client header is how use
        of the Action is counted.
        Falsified by: dropping the X-Seofetch-Client header."""
        self.stub.script["shoes"] = [RANKED]
        self.assertEqual(self.run_action(), 0, self.log)
        expected = {"date": "2026-12-28", "query": "shoes", "device": "desktop",
                    "location": "2840", "language": "en", "depth": 10, "rank": 2,
                    "url": "https://www.a.com/page", "status": "ranked"}
        self.assertEqual(self.rows(), [expected])
        self.assertEqual(self.rows("2026-12-28.json"), [expected])
        with open(self.out / "2026-12-28.csv", newline="", encoding="utf-8") as fh:
            table = list(csv.DictReader(fh))
        self.assertEqual(list(table[0]), list(expected))
        self.assertEqual(table[0]["rank"], "2")
        path, headers, body = self.stub.calls[0]
        self.assertEqual(path, "/v1/search")
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertRegex(headers.get("X-Seofetch-Client", ""),
                         r"^rank-tracker-action/\d+\.\d+\.\d+$")
        self.assertEqual(body, {"query": "shoes", "location": 2840, "language": "en",
                                "device": "desktop", "depth": 10})
        self.assertIn("credits-charged=1\n", self.output())

    def test_client_timeout_outlives_the_search_ceiling(self):
        """Why: the server holds a search for up to 180 s; giving up first
        abandons a charged request.
        Falsified by: lowering the timeout to 60."""
        self.assertEqual(track.CLIENT_TIMEOUT_S, 180 + 15)

    def test_over_budget_makes_no_call(self):
        """Why: max-credits is the only thing between a long file and a bill.
        Falsified by: checking the budget after each call instead of before the
        first."""
        self.assertEqual(self.run_action(("a", "b"), INPUT_DEPTH="100",
                                         INPUT_MAX_CREDITS="19"), 1)
        self.assertEqual(self.stub.calls, [])
        self.assertIn("20 credits", self.log)

    def test_max_credits_is_required(self):
        """Why: action.yml's required flag is not enforced by GitHub.
        Falsified by: defaulting max-credits to a large number."""
        self.assertEqual(self.run_action(INPUT_MAX_CREDITS=""), 1)
        self.assertEqual(self.stub.calls, [])

    def test_blank_keyword_lines_are_skipped(self):
        """Why: a trailing blank line would be a 400 that stops the run.
        Falsified by: keeping empty lines."""
        self.assertEqual(self.run_action(("", "shoes", "   ", "boots", "")), 0, self.log)
        self.assertEqual(sorted(b["query"] for _, _, b in self.stub.calls), ["boots", "shoes"])

    def test_null_items_is_no_data_and_never_replaces_a_ranked_row(self):
        """Why: not reported is not the same as not ranked, and must not blank
        history.
        Falsified by: treating items null as an empty list."""
        self.stub.script["shoes"] = [RANKED, ok(None)]
        self.stub.script["boots"] = [ok(None)]
        self.run_action(("shoes", "boots"), INPUT_CONCURRENCY="1")
        self.run_action(("shoes", "boots"), INPUT_CONCURRENCY="1")
        by_query = {row["query"]: row for row in self.rows("2026-12-28.json")}
        self.assertEqual((by_query["shoes"]["status"], by_query["shoes"]["rank"]), ("ranked", 2))
        self.assertEqual((by_query["boots"]["status"], by_query["boots"]["rank"]), ("no_data", None))

    def test_latest_keeps_yesterdays_ranked_row_over_no_data(self):
        """Why: latest.json is what people chart; a gap upstream must not erase
        the last known rank. Its date column shows the row is older.
        Falsified by: building latest.json from today's rows only."""
        self.stub.script["shoes"] = [RANKED, ok(None)]
        self.run_action()
        self.run_action(day=datetime.date(2026, 12, 29))
        self.assertEqual(self.rows()[0]["date"], "2026-12-28")
        self.assertEqual(self.rows("2026-12-29.json")[0]["status"], "no_data")

    def test_same_day_rerun_keeps_ranks_and_reuses_the_key(self):
        """Why: a second run must not buy the day again or lose rows for
        keywords since removed from the file.
        Falsified by: writing the dated file from this run's rows only."""
        self.stub.script["shoes"] = [RANKED]
        self.stub.script["boots"] = [ok([organic(3, "https://a.com/b")])]
        self.run_action(("shoes", "boots"), INPUT_CONCURRENCY="1")
        self.run_action(("shoes",))
        self.assertEqual({r["query"]: r["rank"] for r in self.rows("2026-12-28.json")},
                         {"shoes": 2, "boots": 3})
        self.assertEqual(self.stub.keys()[0], self.stub.keys()[2])

    def test_409_never_blanks_a_ranked_row(self):
        """Why: after 6 h the same key answers 409 with no result; the earlier
        answer is still the day's answer.
        Falsified by: letting an error row replace any existing row."""
        self.stub.script["shoes"] = [RANKED, error(409, "idempotency_key_result_expired")]
        self.run_action()
        self.assertEqual(self.run_action(), 0, self.log)
        self.assertEqual(self.rows()[0]["rank"], 2)
        self.assertEqual(self.rows("2026-12-28.json")[0]["status"], "ranked")
        self.assertEqual(len(self.stub.calls), 2)  # no retry on 409

    def test_other_4xx_stops_with_code_message_and_balance(self):
        """Why: an empty balance or a bad key fails every keyword the same way.
        Falsified by: recording the error and carrying on."""
        self.stub.script["a"] = [error(402, "insufficient_credits", "Not enough credits.",
                                       credits={"required": 1, "balance": 0})]
        self.assertEqual(self.run_action(("a", "b", "c"), INPUT_CONCURRENCY="1"), 1)
        self.assertEqual(len(self.stub.calls), 1)
        for text in ("insufficient_credits", "Not enough credits.", "required 1", "balance 0"):
            self.assertIn(text, self.log)
        self.assertIn("credits-charged=0\n", self.output())


    def test_a_crash_after_paid_calls_does_not_report_zero_credits(self):
        """Why: the credits were taken whether or not the files got written;
        publishing 0 would hide the spend.
        Falsified by: publishing the total computed after the files are
        written."""
        self.stub.script["shoes"] = [RANKED]
        with mock.patch.object(track, "write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_action()
        self.assertEqual(self.output(), "credits-charged=1\n")

    def test_a_malformed_result_url_is_not_a_match(self):
        """Why: one unparsable URL in a result page must not lose a run that is
        already paid for.
        Falsified by: letting urlsplit's ValueError escape."""
        self.stub.script["shoes"] = [ok([organic(1, "http://[broken"),
                                         organic(2, "https://a.com/x")])]
        self.assertEqual(self.run_action(), 0)
        self.assertEqual(self.rows()[0]["rank"], 2)


class Retries(Base):
    def assert_retry(self, reply, new_key):
        self.stub.calls.clear()
        shutil.rmtree(self.out, ignore_errors=True)  # no rank left by an earlier subtest
        self.stub.script["shoes"] = [reply, RANKED]
        self.assertEqual(self.run_action(), 0, self.log)
        first, second = self.stub.keys()
        if new_key:
            self.assertEqual(second, f"{first}-r1")
        else:
            self.assertEqual(second, first)
        self.assertEqual(self.rows()[0]["rank"], 2)

    def test_definite_failures_get_a_new_key(self):
        """Why: the failed key replays its stored failure; only a new one runs.
        Falsified by: reusing the base key for every retry."""
        for status, code in [(502, "upstream_error"), (502, "upstream_blocked"),
                             (503, "upstream_busy"), (504, "upstream_timeout"),
                             (503, "not_started"), (503, "data_not_ready")]:
            with self.subTest(code=code):
                self.assert_retry(error(status, code), new_key=True)

    def test_uncertain_failures_keep_the_key(self):
        """Why: the call may have been charged; a new key would charge twice.
        A non-JSON 502 says nothing about the charge.
        Falsified by: minting a new key for every 5xx."""
        replies = {
            "html 502": (502, "<html>bad gateway</html>"),
            "connection_timeout": error(504, "connection_timeout"),
            "429": error(429, "rate_limited"),
            "unknown 500": error(500, "internal"),
            "dropped": DROP,
            "200 not json": (200, "<html></html>"),
        }
        for name, reply in replies.items():
            with self.subTest(name):
                self.assert_retry(reply, new_key=False)

    def test_waits_retry_after_else_sixty_seconds(self):
        """Why: retrying early earns a second 429.
        Falsified by: ignoring the Retry-After header."""
        self.stub.script["shoes"] = [error(429, "rate_limited", headers={"Retry-After": "7"}),
                                     error(502, "upstream_error"), RANKED]
        self.run_action()
        self.assertEqual(self.clock.slept, [7, 60])

    def test_at_most_two_retries_then_an_error_row(self):
        """Why: a sticky failure must not loop or hide, and each attempt after a
        definite failure needs its own key.
        Falsified by: raising the retry limit to three."""
        self.stub.script["shoes"] = [error(502, "upstream_error")]
        self.assertEqual(self.run_action(), 1)
        keys = self.stub.keys()
        self.assertEqual(keys, [keys[0], f"{keys[0]}-r1", f"{keys[0]}-r2"])
        self.assertEqual(self.rows()[0]["status"], "error")

    def test_redirects_are_not_followed(self):
        """Why: urllib would resend the Authorization header to the new host.
        Falsified by: using the default opener."""
        self.stub.script["shoes"] = [(302, "", {"Location": self.stub.url + "/elsewhere"})]
        self.assertEqual(self.run_action(), 1)
        self.assertEqual(len(self.stub.calls), 1)
        self.assertIn("302", self.log)


class Pacing(Base):
    def test_no_more_than_max_per_hour_calls_in_any_hour(self):
        """Why: the free tier allows 100 calls an hour.
        Falsified by: removing the wait in the limiter."""
        self.run_action(("a", "b", "c"), INPUT_MAX_PER_HOUR="2", INPUT_CONCURRENCY="1")
        self.assertEqual(self.clock.slept, [3600])


    def test_a_stopped_run_does_not_wait_out_the_hour(self):
        """Why: after a fatal answer the stop event wakes every sleep at once,
        so a limiter that keeps looping would spin until the hour passed.
        Falsified by: removing the stop check after the sleep."""
        stop = threading.Event()
        naps = []

        def woken(seconds):
            naps.append(seconds)
            stop.set()
            if len(naps) > 3:
                raise AssertionError("limiter is spinning")

        limiter = track.Limiter(1, woken, lambda: 0.0, stop)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(limiter.wait())
            self.assertFalse(limiter.wait())
        self.assertEqual(naps, [3600])


class Secrets(Base):
    def test_key_appears_only_in_the_mask_line(self):
        """Why: job logs and committed files of a public repository are public.
        Falsified by: logging the request headers."""
        self.stub.script["a"] = [error(502, "upstream_error")]
        self.stub.script["b"] = [DROP]
        self.stub.script["c"] = [error(401, "key_invalid")]
        self.run_action(("shoes", "a", "b", "c"), INPUT_CONCURRENCY="1")
        self.assertEqual(self.log.splitlines()[0], f"::add-mask::{KEY}")
        self.assertEqual(self.log.count(KEY), 1)
        self.assertNotIn(KEY, self.all_files())

    def test_malformed_key_is_refused_without_echoing_it(self):
        """Why: http.client puts a bad header value into its exception text.
        Falsified by: sending the key without checking its characters."""
        self.assertEqual(self.run_action(SEOFETCH_API_KEY=f"{KEY}\nSECONDLINE"), 1)
        self.assertEqual(self.stub.calls, [])
        unmasked = [line for line in self.log.splitlines() if not line.startswith("::add-mask::")]
        self.assertNotIn("SECONDLINE", "\n".join(unmasked))
        self.assertNotIn(KEY, "\n".join(unmasked))

    def test_request_ids_go_to_the_log_only(self):
        """Why: a request id is a replay handle and the files get committed.
        Falsified by: adding request_id to the row."""
        self.stub.script["shoes"] = [RANKED]
        self.stub.script["a"] = [error(502, "upstream_error")]
        self.run_action(("shoes", "a"))
        self.assertIn("req_stubok", self.log)
        self.assertIn("req_stuberr", self.log)
        self.assertNotIn("req_", self.all_files())

    def test_server_text_cannot_issue_workflow_commands(self):
        """Why: a newline in an error message would start a ::command line in
        the job log.
        Falsified by: printing the message unflattened."""
        self.stub.script["shoes"] = [error(400, "invalid_query", "bad\n::stop-commands::x")]
        self.run_action()
        self.assertFalse([l for l in self.log.splitlines() if l.startswith("::stop")])


class ActionFile(unittest.TestCase):
    def test_no_input_is_interpolated_into_a_run_block(self):
        """Why: ${{ }} inside run: is shell injection from workflow inputs.
        Falsified by: passing --domain "${{ inputs.domain }}" to the script."""
        lines = (ROOT / "action.yml").read_text().splitlines()
        blocks, indent = [], None
        for line in lines:
            match = re.match(r"(\s*)(?:- )?run:(.*)", line)
            if match:
                indent = len(match.group(1))
                blocks.append(match.group(2))
            elif indent is not None and len(line) - len(line.lstrip()) > indent:
                blocks.append(line)
            else:
                indent = None
        self.assertTrue(blocks)
        self.assertNotIn("${{", "\n".join(blocks))
        self.assertNotIn("pull_request_target", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
