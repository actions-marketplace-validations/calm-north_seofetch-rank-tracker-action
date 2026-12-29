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
                    "url": "https://www.a.com/page", "status": "ranked", "domain": "a.com"}
        # CONTRACT CHANGE (1.1.0): domain is the last column; latest.json alone
        # adds when the keyword was last checked and what that check found.
        self.assertEqual(self.rows(), [{**expected, "checked": "2026-12-28",
                                        "checked_status": "ranked"}])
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

    def test_same_day_rerun_keeps_ranks_and_skips_measured_keywords(self):
        """Why: a second run must not search a keyword measured today again
        (the answer would be the same stored one) or lose rows for keywords
        since removed from the file.
        Falsified by: writing the dated file from this run's rows only, or
        searching every keyword on a rerun."""
        self.stub.script["shoes"] = [RANKED]
        self.stub.script["boots"] = [ok([organic(3, "https://a.com/b")])]
        self.run_action(("shoes", "boots"), INPUT_CONCURRENCY="1")
        self.assertEqual(self.run_action(("shoes",)), 0, self.log)
        self.assertEqual({r["query"]: r["rank"] for r in self.rows("2026-12-28.json")},
                         {"shoes": 2, "boots": 3})
        self.assertEqual(len(self.stub.calls), 2)
        self.assertIn("1 keywords already measured today; 0 to search", self.log)

    def test_rerun_after_no_data_reuses_the_key(self):
        """Why: an unmeasured keyword is asked again under the same key, so a
        stored answer is replayed rather than bought twice.
        Falsified by: a fresh key on every run."""
        self.stub.script["shoes"] = [ok(None), RANKED]
        self.run_action()
        self.run_action()
        self.assertEqual(len(self.stub.calls), 2)
        self.assertEqual(self.stub.keys()[0], self.stub.keys()[1])
        self.assertEqual(self.rows("2026-12-28.json")[0]["rank"], 2)

    def test_409_never_blanks_an_earlier_answer(self):
        """Why: after 6 h the same key answers 409 with no result; the earlier
        answer is still the day's answer. (A measured keyword is not asked
        again at all; no_data is, so it can meet the 409.)
        Falsified by: letting an error row replace any existing row."""
        self.stub.script["shoes"] = [ok(None), error(409, "idempotency_key_result_expired")]
        self.run_action()
        self.assertEqual(self.run_action(), 0, self.log)
        self.assertIn("kept the earlier result", self.log)
        self.assertEqual(self.rows("2026-12-28.json")[0]["status"], "no_data")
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
        self.assertEqual(self.output(), "credits-charged=1\nuncertain-calls=0\n")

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


class Ownership(Base):
    def test_a_second_site_in_the_same_folder_stops_before_any_call(self):
        """Why: rows are keyed by site; a second site writing into the folder
        would either overwrite the first site's rank or show it as its own.
        Falsified by: leaving the domain out of identity() and the guard."""
        self.stub.script["shoes"] = [RANKED]
        self.run_action()
        before = (self.out / "latest.json").read_text(encoding="utf-8")
        calls = len(self.stub.calls)
        self.assertEqual(self.run_action(INPUT_DOMAIN="b.com"), 1)
        self.assertEqual(len(self.stub.calls), calls)
        self.assertIn("holds results for a.com, not b.com", self.log)
        self.assertEqual((self.out / "latest.json").read_text(encoding="utf-8"), before)

    def test_www_and_case_are_the_same_site(self):
        """Why: configuring www.A.com after a.com is the same site, not a
        foreign one.
        Falsified by: storing the domain exactly as typed."""
        self.stub.script["shoes"] = [RANKED]
        self.run_action()
        self.assertEqual(self.run_action(INPUT_DOMAIN="www.A.com"), 0, self.log)
        self.assertEqual({r["domain"] for r in self.rows()}, {"a.com"})

    def test_version_1_0_0_rows_without_a_domain_stop_the_run(self):
        """Why: such rows cannot say which site they belong to; adopting them
        silently could attach another site's rank.
        Falsified by: treating a missing domain as the configured one."""
        self.out.mkdir()
        legacy = [{"date": "2026-12-27", "query": "shoes", "device": "desktop",
                   "location": "2840", "language": "en", "depth": 10, "rank": 2,
                   "url": "https://a.com/", "status": "ranked"}]
        (self.out / "latest.json").write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(self.run_action(), 1)
        self.assertEqual(self.stub.calls, [])
        self.assertIn("without a domain, written by version 1.0.0", self.log)
        self.assertEqual(self.rows(), legacy)

    def test_two_sites_in_two_folders_share_the_paid_search(self):
        """Why: the search is the same for every site; a second site on the
        same day reuses the request key, so seofetch replays it.
        Falsified by: adding the domain to the request key."""
        self.stub.script["shoes"] = [RANKED]
        self.run_action()
        self.out = self.dir / "ranks-other"
        self.run_action(INPUT_DOMAIN="other.com", INPUT_OUTPUT_DIR=str(self.out))
        self.assertEqual(self.stub.keys()[0], self.stub.keys()[1])
        self.assertEqual((self.rows()[0]["domain"], self.rows()[0]["rank"]), ("other.com", 1))


class Gaps(Base):
    def test_no_data_never_replaces_not_ranked(self):
        """Why: a complete result set without the site is a measurement; a
        later empty answer is not, and must not erase it.
        Falsified by: letting no_data replace anything but ranked."""
        self.stub.script["shoes"] = [ok([organic(1, "https://other.com/")]), ok(None)]
        self.run_action()
        self.run_action()
        self.assertEqual(self.rows("2026-12-28.json")[0]["status"], "not_ranked")
        self.run_action(day=datetime.date(2026, 12, 29))
        row = self.rows()[0]
        self.assertEqual((row["status"], row["date"], row["checked"], row["checked_status"]),
                         ("not_ranked", "2026-12-28", "2026-12-29", "no_data"))

    def test_latest_says_when_a_kept_rank_was_last_checked(self):
        """Why: a kept rank must not look like today's measurement; checked
        shows today's attempt and what it found.
        Falsified by: copying the kept row into latest.json unchanged."""
        self.stub.script["shoes"] = [RANKED, error(502, "upstream_error")]
        self.run_action()
        self.assertEqual(self.run_action(day=datetime.date(2026, 12, 29)), 1)
        row = self.rows()[0]
        self.assertEqual((row["status"], row["rank"], row["date"], row["checked"],
                          row["checked_status"]),
                         ("ranked", 2, "2026-12-28", "2026-12-29", "error"))
        self.assertNotIn("checked", self.rows("2026-12-28.json")[0])


class Interrupted(Base):
    def test_a_cancelled_run_keeps_what_it_already_paid_for(self):
        """Why: GitHub stops a job after 6 hours, or on a cancel; a run that
        writes only at the end loses every search it paid for (measured: 542
        paid searches, 0 rows saved, for 1,000 keywords at 90 an hour).
        Falsified by: writing the files only after the last keyword."""
        self.stub.script["a"] = [RANKED]
        cancel = KeyboardInterrupt()

        def sleep(seconds):
            raise cancel

        (self.dir / "keywords.txt").write_text("a\nb\nc\n", encoding="utf-8")
        env = {"SEOFETCH_API_KEY": KEY, "INPUT_KEYWORDS_FILE": str(self.dir / "keywords.txt"),
               "INPUT_DOMAIN": "a.com", "INPUT_OUTPUT_DIR": str(self.out),
               "INPUT_MAX_CREDITS": "100", "INPUT_MAX_PER_HOUR": "1",
               "INPUT_CONCURRENCY": "1"}
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            track.main(env, base_url=self.stub.url, today=DAY, sleep=sleep, clock=self.clock)
        self.assertEqual([(r["query"], r["rank"]) for r in self.rows("2026-12-28.json")],
                         [("a", 2)])
        self.assertEqual([r["query"] for r in self.rows()], ["a"])
        # The same-day rerun resumes: "a" is not searched again.
        self.stub.script["b"] = [RANKED]
        self.stub.script["c"] = [RANKED]
        calls = len(self.stub.calls)
        self.assertEqual(self.run_action(("a", "b", "c"), INPUT_CONCURRENCY="1"), 0, self.log)
        self.assertEqual(sorted(q for _, _, b in self.stub.calls[calls:] for q in [b["query"]]),
                         ["b", "c"])
        self.assertEqual([r["query"] for r in self.rows()], ["a", "b", "c"])

    def test_files_are_written_during_a_long_run(self):
        """Why: a hard kill skips every finally; checkpoints bound the loss to
        about a minute of results.
        Falsified by: removing the CHECKPOINT_S flush."""
        for q in "abc":
            self.stub.script[q] = [RANKED]
        seen, wrote = [], threading.Event()
        real_write = track.write

        def spy(path, text):
            seen.append((path.name, len(self.stub.calls)))
            wrote.set()
            real_write(path, text)

        def sleep(seconds):
            # The hour passes; the worker then holds until something is
            # written (2 s at most), so the order below is deterministic.
            self.clock.sleep(seconds)
            wrote.wait(2)

        (self.dir / "keywords.txt").write_text("a\nb\nc\n", encoding="utf-8")
        env = {"SEOFETCH_API_KEY": KEY, "INPUT_KEYWORDS_FILE": str(self.dir / "keywords.txt"),
               "INPUT_DOMAIN": "a.com", "INPUT_OUTPUT_DIR": str(self.out),
               "INPUT_MAX_CREDITS": "100", "INPUT_MAX_PER_HOUR": "1",
               "INPUT_CONCURRENCY": "1"}
        with mock.patch.object(track, "write", spy), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(track.main(env, base_url=self.stub.url, today=DAY, sleep=sleep,
                                        clock=self.clock), 0)
        # (file, searches sent so far): the first write follows the first search.
        self.assertEqual(seen[0], ("2026-12-28.json", 1), seen)


class Charges(Base):
    def run_with_summary(self, *keywords, **env):
        summary = self.dir / "summary.md"
        code = self.run_action(keywords or ("shoes",), GITHUB_STEP_SUMMARY=str(summary), **env)
        return code, summary.read_text(encoding="utf-8")

    def test_a_missing_charge_is_uncertain_never_free(self):
        """Why: an answer without credits.charged says nothing about cost;
        counting it as 0 would under-report spend.
        Falsified by: .get("charged", 0)."""
        self.stub.script["shoes"] = [(200, {"request_id": "req_x", "data": {"items": []}})]
        _, summary = self.run_with_summary()
        self.assertIn("credits-charged=0\nuncertain-calls=1\n", self.output())
        self.assertIn("| Searches with an unknown charge | 1 |", summary)

    def test_a_reconnect_counts_what_the_request_cost(self):
        """Why: after a dropped connection the retry is a replay, charged 0;
        request_charged is what this run's search cost (seofetch contract:
        count request_charged once per request_id).
        Falsified by: summing credits.charged only."""
        replay = (200, {"request_id": "req_x", "credits": {"charged": 0, "request_charged": 10,
                                                           "balance": 1}, "data": {"items": []}})
        self.stub.script["shoes"] = [error(502, "connection_timeout"), replay]
        self.run_action(INPUT_DEPTH="100")
        self.assertIn("credits-charged=10\nuncertain-calls=0\n", self.output())

    def test_a_search_that_never_answers_is_uncertain(self):
        """Why: a request the server may have started, with no answer, might
        have been charged.
        Falsified by: counting only received responses and nothing else."""
        self.stub.script["shoes"] = [DROP]
        self.run_action()
        self.assertIn("uncertain-calls=1\n", self.output())

    def test_a_refunded_failure_is_not_uncertain(self):
        """Why: upstream_error is refunded before it is answered; flagging it
        would make every outage look like unknown spend.
        Falsified by: marking every 5xx uncertain."""
        self.stub.script["shoes"] = [error(502, "upstream_error")]
        self.run_action()
        self.assertIn("uncertain-calls=0\n", self.output())

    def test_summary_counts_without_naming_keywords(self):
        """Why: the summary is visible to everyone who can see the run; it
        says what happened, not which keywords a business tracks.
        Falsified by: listing queries in the summary."""
        self.stub.script["secret plan"] = [RANKED]
        self.stub.script["gap"] = [ok(None)]
        self.stub.script["down"] = [error(502, "upstream_error")]
        code, summary = self.run_with_summary("secret plan", "gap", "down", INPUT_CONCURRENCY="1")
        self.assertEqual(code, 1)
        for line in ("| Measured today (ranked or not ranked) | 1 |",
                     "| No data reported (an earlier answer, if any, is kept) | 1 |",
                     "| Failed (an earlier answer, if any, is kept) | 1 |",
                     "| Credits charged in received responses | 2 |"):
            self.assertIn(line, summary)
        self.assertNotIn("secret", summary)
        _, again = self.run_with_summary("secret plan", "gap", "down", INPUT_CONCURRENCY="1")
        self.assertIn("| Already measured earlier today, not searched again | 1 |", again)


class Budget(Base):
    def test_exactly_at_max_credits_runs_and_repeats_are_not_counted(self):
        """Why: max-credits is the most a run may cost, so a run that costs
        exactly that may go ahead; a keyword listed twice is searched (and
        priced) once.
        Falsified by: `estimate >= max_credits`, or pricing raw lines."""
        self.assertEqual(self.run_action(("a", "b", "a", " b "), INPUT_DEPTH="100",
                                         INPUT_MAX_CREDITS="20"), 0, self.log)
        self.assertEqual(sorted(b["query"] for _, _, b in self.stub.calls), ["a", "b"])
