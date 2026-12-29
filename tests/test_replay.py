"""The decisive replay: one keyword, one shared folder, five steps, offline.

Day 1: orchard.example ranks 4th for "winter pears".
Day 1: a rerun fails (every attempt answers 502).
Day 2: the answer carries no measurement (items null).
Day 2: another site, rival.example, runs the same keyword into the same folder,
       and its search fails.
Day 3: a complete result set in which orchard.example is genuinely absent.

The history must never show a site with another site's rank, an outage must
never read as a ranking loss, and the last reliable date must survive.
"""
import datetime

from tests.stub_api import error, ok, organic
from tests.test_track import Base

Q = "winter pears"
D1, D2, D3 = (datetime.date(2026, 12, d) for d in (28, 29, 30))
RANKS_4TH = ok([organic(1, "https://pears.example/"), organic(2, "https://b.example/"),
                organic(3, "https://c.example/"), organic(4, "https://orchard.example/winter")])
ABSENT = ok([organic(1, "https://pears.example/"), organic(2, "https://b.example/")])
DOWN = error(502, "upstream_error")


class DecisiveReplay(Base):
    def go(self, day, domain, reply):
        self.stub.script[Q] = [reply]
        return self.run_action((Q,), day=day, INPUT_DOMAIN=domain)

    def latest(self):
        return {(r.get("domain"), r["query"]): r for r in self.rows()}

    def test_replay(self):
        # Step 1: a real rank.
        self.assertEqual(self.go(D1, "orchard.example", RANKS_4TH), 0)
        row = self.latest()[("orchard.example", Q)]
        self.assertEqual((row["status"], row["rank"], row["date"]), ("ranked", 4, "2026-12-28"))

        # Step 2: a rerun while the API is down. The keyword was measured
        # today, so the rerun does not search it: no call, no credit, and the
        # answer stays.
        calls = len(self.stub.calls)
        self.assertEqual(self.go(D1, "orchard.example", DOWN), 0)
        self.assertEqual(len(self.stub.calls), calls)
        day1 = self.rows("2026-12-28.json")
        self.assertEqual([(r["status"], r["rank"]) for r in day1], [("ranked", 4)])

        # Step 3: no measurement. The day records no_data; latest keeps the
        # last reliable rank and its date.
        self.go(D2, "orchard.example", ok(None))
        self.assertEqual(self.rows("2026-12-29.json")[0]["status"], "no_data")
        row = self.latest()[("orchard.example", Q)]
        self.assertEqual((row["status"], row["rank"], row["date"]), ("ranked", 4, "2026-12-28"))
        calls_before_rival = len(self.stub.calls)

        # Step 4: another site, same folder. It must never inherit orchard's
        # rank or overwrite orchard's history, and must not spend a credit
        # finding out it is in the wrong folder.
        code = self.go(D2, "rival.example", DOWN)
        self.assertEqual(code, 1)
        self.assertEqual(len(self.stub.calls), calls_before_rival, "rival made calls")
        self.assertNotIn(("rival.example", Q), self.latest())
        for name in ("latest.json", "2026-12-29.json"):
            for r in self.rows(name):
                self.assertNotEqual(r.get("domain"), "rival.example", name)
        self.assertIn("rival.example", self.log)
        row = self.latest()[("orchard.example", Q)]
        self.assertEqual((row["status"], row["rank"], row["date"]), ("ranked", 4, "2026-12-28"))

        # Step 5: genuinely absent. not_ranked, dated today -- distinguishable
        # from the outage (error) and the gap (no_data) above.
        self.assertEqual(self.go(D3, "orchard.example", ABSENT), 0)
        row = self.latest()[("orchard.example", Q)]
        self.assertEqual((row["status"], row["rank"], row["date"]), ("not_ranked", None, "2026-12-30"))
        self.assertEqual(self.rows("2026-12-30.json")[0]["status"], "not_ranked")
        self.assertEqual(self.rows("2026-12-29.json")[0]["status"], "no_data")
