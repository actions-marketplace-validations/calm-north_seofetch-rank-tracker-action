"""Track where a domain ranks for a list of keywords, one POST /v1/search each.

Standard library only. Settings arrive as environment variables (action.yml);
the API key is never printed except in the line that masks it.
"""
import collections
import csv
import datetime
import hashlib
import http.client
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlsplit

VERSION = "1.1.0"
BASE_URL = "https://api.seofetch.com"
CLIENT_TIMEOUT_S = 195  # the API holds a search for up to 180 s
MAX_RETRIES = 2
DEFAULT_WAIT_S = 60
CHECKPOINT_S = 60  # write the files at most this often during a run
CREDITS_PER_CALL = {10: 1, 100: 10}
# The request failed and was refunded. Only these may be bought again under a
# new key; after anything else the first call may still be charged.
NEW_KEY_CODES = frozenset({"upstream_error", "upstream_blocked", "upstream_busy",
                           "upstream_timeout", "not_started", "data_not_ready"})
FIELDS = ("date", "query", "device", "location", "language", "depth",
          "rank", "url", "status", "domain")
# latest.json only: when this keyword was last looked up, and what that lookup
# found, so a kept older answer still shows that today's attempt failed.
CHECKED_FIELDS = ("checked", "checked_status")


class Fatal(Exception):
    """Stop the run: a bad setting, or an answer every keyword would get."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib would resend the Authorization header to the redirect target.
    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def flat(value):
    """Server or file text on one line, so it cannot start a ::command."""
    return " ".join(str(value).split())


def request_key(date, device, location, depth, language, query):
    digest = hashlib.sha256((language + query).encode("utf-8")).hexdigest()[:24]
    key = f"rt-{date.isoformat()}-{device}-{location}-{depth}-{digest}"
    return re.sub(r"[^A-Za-z0-9_-]", "_", key)


def _host(value):
    value = value.lower().rstrip(".")
    try:
        value = value.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    return value.removeprefix("www.")


def same_site(host, domain):
    return _host(host) == _host(domain)


def site(domain):
    """The tracked site as stored in each row: www. and case do not matter."""
    return _host(domain)


class Limiter:
    """At most `limit` calls in any 3600 s. Shared by all threads."""

    def __init__(self, limit, sleep, clock, stop):
        self.limit, self.sleep, self.clock, self.stop = limit, sleep, clock, stop
        self.starts = collections.deque()
        self.lock = threading.Lock()

    def wait(self):
        """True when a call may start now, False when the run was stopped."""
        with self.lock:
            while True:
                now = self.clock()
                while self.starts and now - self.starts[0] >= 3600:
                    self.starts.popleft()
                if len(self.starts) < self.limit:
                    self.starts.append(now)
                    return True
                pause = 3600 - (now - self.starts[0])
                print(f"waiting {pause:.0f} s for max-per-hour", flush=True)
                self.sleep(pause)
                if self.stop.is_set():
                    return False


def post(url, api_key, key, body):
    """(HTTP status or None, parsed JSON object or None, Retry-After seconds)."""
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Idempotency-Key": key,
        "User-Agent": f"rank-tracker-action/{VERSION}",
        "X-Seofetch-Client": f"rank-tracker-action/{VERSION}",
    })
    retry_after = None
    try:
        try:
            with OPENER.open(request, timeout=CLIENT_TIMEOUT_S) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            retry_after = exc.headers.get("Retry-After")
            with exc:
                raw = exc.read()
    except (OSError, http.client.HTTPException) as exc:
        print(f"transport error: {type(exc).__name__}", flush=True)
        return None, None, None
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        parsed = None
    wait = int(retry_after) if retry_after and retry_after.strip().isdigit() else None
    return status, parsed, wait


def describe(status, body):
    error = body.get("error") if body else None
    error = error if isinstance(error, dict) else {}
    text = f"HTTP {status} {flat(error.get('code', ''))}: {flat(error.get('message', ''))}"
    credits = body.get("credits") if body else None
    if isinstance(credits, dict):
        text += (f" (required {flat(credits.get('required'))},"
                 f" balance {flat(credits.get('balance'))})")
    if body and body.get("request_id"):
        text += f" request_id {flat(body['request_id'])}"
    return error.get("code"), text


def search(run, query):
    """(response body or None, was it a 409). Raises Fatal on any other 4xx."""
    base = request_key(run["date"], run["device"], run["location"], run["depth"],
                       run["language"], query)
    location = run["location"]
    payload = json.dumps({
        "query": query,
        "location": int(location) if location.isdecimal() else location,
        "language": run["language"],
        "device": run["device"],
        "depth": run["depth"],
    }).encode("utf-8")
    key, suffix = base, 0
    # True while the current key may have started paid work this run that no
    # response has accounted for: no answer at all, or a 5xx that is not a
    # refund. Such a call is never counted as free.
    unknown = False
    for attempt in range(MAX_RETRIES + 1):
        if run["stop"].is_set() or not run["limiter"].wait():
            break
        status, body, retry_after = post(run["url"], run["api_key"], key, payload)
        if status == 200 and body and isinstance(body.get("data"), dict):
            # Counted here, so a crash later cannot lose what was paid.
            credits = body.get("credits") if isinstance(body.get("credits"), dict) else {}
            charged, total = credits.get("charged"), credits.get("request_charged")
            if unknown and charged == 0 and _count(total):
                # A reconnect to work this run's earlier attempt started:
                # charged is 0 on a replay, request_charged is what it cost.
                charged = total
            if _count(charged):
                run["charges"].append(charged)
            else:
                run["uncertain"].append(query)
            return body, False
        code, text = describe(status, body)
        if status is not None:
            print(f"keyword {flat(query)!r}: {text}", flush=True)
        if status == 409:
            return None, True
        if code in NEW_KEY_CODES:
            unknown = False  # refunded: the next key starts clean
            suffix += 1
            key = f"{base}-r{suffix}"
        elif status is None or status >= 500:
            unknown = True
        elif 300 <= status < 500 and status != 429:
            if unknown:
                run["uncertain"].append(query)
            run["stop"].set()
            raise Fatal(text)
        if attempt < MAX_RETRIES:
            run["sleep"](DEFAULT_WAIT_S if retry_after is None else retry_after)
    if unknown:
        run["uncertain"].append(query)
    return None, False


def _count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def to_row(run, query, body):
    row = {"date": run["date"].isoformat(), "query": query, "device": run["device"],
           "location": run["location"], "language": run["language"],
           "depth": run["depth"], "rank": None, "url": None, "status": "error",
           "domain": site(run["domain"])}
    if body is None:
        return row
    items = body["data"].get("items")
    if items is None:
        row["status"] = "no_data"
        return row
    row["status"] = "not_ranked"
    for item in items:
        if item.get("type") != "organic" or not item.get("url"):
            continue
        try:
            host = urlsplit(item["url"]).hostname or ""
        except ValueError:
            continue
        if same_site(host, run["domain"]):
            row.update(rank=item["rank"], url=item["url"], status="ranked")
            break
    return row


def identity(row):
    """One tracked observation: which site, for which search. The domain is
    part of it -- a search is shared by every site, a rank is not."""
    return tuple(str(row.get(f)) for f in ("domain", "query", "device", "location",
                                           "language", "depth"))


MEASURED = frozenset({"ranked", "not_ranked"})


def better(old, new):
    """What to keep: a failure never replaces an answer, and no_data never
    replaces a measurement (ranked or not_ranked)."""
    if old is None:
        return new
    if new["status"] == "error" and old["status"] != "error":
        return old
    if new["status"] == "no_data" and old["status"] in MEASURED:
        return old
    return new


def check_owner(path, rows, domain):
    """Stop before any call if this folder holds another site's results, or
    v1.0.0 results that do not say which site they are for."""
    others = {row.get("domain") for row in rows.values()} - {domain}
    if None in others:
        raise Fatal(f"{path} has results without a domain, written by version 1.0.0"
                    f" of this action. If they are all for {domain}, add"
                    f' "domain": "{domain}" to each row (and a domain column to'
                    " the CSV files); otherwise move them to another folder."
                    " Nothing was sent")
    if others:
        raise Fatal(f"{path} holds results for {flat(', '.join(sorted(others)))}, not"
                    f" {domain}. Give each site its own output-dir. Nothing was sent")


def load_rows(path):
    if not path.exists():
        return {}
    try:
        return {identity(row): row for row in json.loads(path.read_text(encoding="utf-8"))}
    except (ValueError, KeyError, TypeError):
        raise Fatal(f"{path} is not a results file; fix or remove it") from None


def write(path, text):
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8", newline="")
    os.replace(temp, path)


def as_json(rows):
    return json.dumps(rows, indent=2, ensure_ascii=False) + "\n"


def as_csv(rows):
    out = io.StringIO()
    writer = csv.DictWriter(out, FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


def positive(env, name, default=None):
    raw = env.get(name, "").strip() or default
    label = name.removeprefix("INPUT_").lower().replace("_", "-")
    if raw is None or not str(raw).isdecimal() or int(raw) < 1:
        raise Fatal(f"{label} must be a whole number of at least 1")
    return int(raw)


def read_settings(env):
    def text(name, default=""):
        return env.get(name, "").strip() or default

    api_key = env.get("SEOFETCH_API_KEY", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", api_key):
        raise Fatal("api-key is empty or has characters an API key cannot have")
    domain = text("INPUT_DOMAIN")
    if not domain or "/" in domain or ":" in domain:
        raise Fatal("domain must be a host name such as example.com")
    depth = positive(env, "INPUT_DEPTH", "10")
    if depth not in CREDITS_PER_CALL:
        raise Fatal("depth must be 10 or 100")
    path = Path(text("INPUT_KEYWORDS_FILE"))
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        raise Fatal(f"cannot read keywords-file {flat(path)} as UTF-8") from None
    keywords = list(dict.fromkeys(line.strip() for line in lines if line.strip()))
    if not keywords:
        raise Fatal("keywords-file has no keywords")
    max_credits = positive(env, "INPUT_MAX_CREDITS")
    estimate = len(keywords) * CREDITS_PER_CALL[depth]
    if estimate > max_credits:
        raise Fatal(f"{len(keywords)} keywords at depth {depth} cost {estimate} credits,"
                    f" more than max-credits {max_credits}; nothing was sent")
    return {"api_key": api_key, "domain": domain, "depth": depth, "keywords": keywords,
            "location": text("INPUT_LOCATION", "2840"),
            "language": text("INPUT_LANGUAGE", "en"),
            "device": text("INPUT_DEVICE", "desktop"),
            "output_dir": Path(text("INPUT_OUTPUT_DIR", "ranks")),
            "max_per_hour": positive(env, "INPUT_MAX_PER_HOUR", "90"),
            "concurrency": positive(env, "INPUT_CONCURRENCY", "2")}


def track(run):
    """Search every keyword and write the files; returns the exit code."""
    out, date = run["output_dir"], run["date"].isoformat()
    out.mkdir(parents=True, exist_ok=True)
    dated = load_rows(out / f"{date}.json")
    latest = load_rows(out / "latest.json")
    for name, rows in ((f"{date}.json", dated), ("latest.json", latest)):
        check_owner(out / name, rows, site(run["domain"]))

    order = {key: i for i, key in enumerate(dated)}
    position = {query: i for i, query in enumerate(run["keywords"])}

    def ordered(rows):
        # Same order as before checkpoints: rows already in the file keep
        # their place, new ones follow in keyword-file order.
        return sorted(rows.values(), key=lambda r: (order.get(identity(r), len(order)),
                                                    position.get(r["query"], 0)))

    def stamp(row, status):
        return {**{k: v for k, v in row.items() if k not in CHECKED_FIELDS},
                "checked": date, "checked_status": status}

    code, current, todo = 0, {}, []
    for query in run["keywords"]:
        wanted = identity(to_row(run, query, None))
        if dated.get(wanted, {}).get("status") in MEASURED:
            # Measured earlier today: asking again returns the same stored
            # answer, so a rerun resumes instead of spending the hour on it.
            current[wanted] = stamp(better(latest.get(wanted), dated[wanted]),
                                    dated[wanted]["status"])
            continue
        todo.append(query)
        if wanted in latest:
            current[wanted] = latest[wanted]
    if len(todo) < len(run["keywords"]):
        print(f"{len(run['keywords']) - len(todo)} keywords already measured today;"
              f" {len(todo)} to search", flush=True)
    hours = len(todo) / run["max_per_hour"]
    if hours > 5.5:
        print(f"warning: {len(todo)} searches at max-per-hour {run['max_per_hour']} need"
              f" about {hours:.0f} hours, and GitHub stops a job after 6. Results are"
              " saved as they arrive; raise max-per-hour if your seofetch limit"
              " allows, or split the keyword list", flush=True)

    def one(query):
        if run["stop"].is_set():
            return None
        try:
            body, conflict = search(run, query)
        except Fatal as exc:
            return exc
        if body is None and run["stop"].is_set():
            return None
        # Only the row and the request id are kept, not the whole answer.
        request_id = body.get("request_id") if body else None
        return to_row(run, query, body), request_id, body is not None, conflict

    def flush():
        if dated:
            write(out / f"{date}.json", as_json(ordered(dated)))
            write(out / f"{date}.csv", as_csv(ordered(dated)))
        if current:
            write(out / "latest.json", as_json(ordered(current)))

    def merge(query, result):
        nonlocal code
        wanted = identity(to_row(run, query, None))
        if isinstance(result, Fatal):
            print(f"stopped: {result}", flush=True)
            code = 1
        if result is None or isinstance(result, Fatal):
            return
        row, request_id, answered, conflict = result
        dated[wanted] = better(dated.get(wanted), row)
        current[wanted] = stamp(better(latest.get(wanted), dated[wanted]), row["status"])
        if answered:
            print(f"keyword {flat(query)!r}: {row['status']} {row['rank'] or ''}"
                  f" request_id {flat(request_id)}", flush=True)
        elif conflict and dated[wanted]["status"] != "error":
            print(f"keyword {flat(query)!r}: kept the earlier result", flush=True)
        else:
            code = 1

    last, merged = run["clock"](), set()
    with ThreadPoolExecutor(run["concurrency"]) as pool:
        futures = {pool.submit(one, query): query for query in todo}
        try:
            for future in as_completed(futures):
                merged.add(future)
                merge(futures[future], future.result())
                if run["clock"]() - last >= CHECKPOINT_S:
                    flush()
                    last = run["clock"]()
        finally:
            # Also on a cancel or a crash: keep every search that finished.
            if sys.exc_info()[0] is not None:
                run["stop"].set()
                for future, query in futures.items():
                    if (future not in merged and future.done() and not future.cancelled()
                            and future.exception() is None):
                        merge(query, future.result())
            flush()
            # What this run found for each keyword it searched; "" when the
            # run stopped before reaching it.
            found = collections.Counter(
                row.get("checked_status") if row and row.get("checked") == date else ""
                for row in (current.get(identity(to_row(run, q, None))) for q in todo))
            run["stats"].update(
                resumed=len(run["keywords"]) - len(todo),
                measured=found["ranked"] + found["not_ranked"], no_data=found["no_data"],
                failed=found["error"], not_run=found[""])
    return code


def main(env=os.environ, *, base_url=BASE_URL, today=None, sleep=None,
         clock=time.monotonic):
    # Mask first, one line at a time: a mask command ends at a newline.
    for line in env.get("SEOFETCH_API_KEY", "").split():
        print("::add-mask::" + line.replace("%", "%25"), flush=True)
    stop = threading.Event()
    sleep = sleep or stop.wait  # a fatal answer wakes the threads that wait
    charges, uncertain, stats, code, error = [], [], {}, 1, None
    try:
        run = read_settings(env)
        run.update(url=base_url + "/v1/search", stop=stop, sleep=sleep, charges=charges,
                   uncertain=uncertain, stats=stats, clock=clock,
                   limiter=Limiter(run["max_per_hour"], sleep, clock, stop),
                   date=today or datetime.datetime.now(datetime.timezone.utc).date())
        code = track(run)
    except Fatal as exc:
        error = str(exc)
        print(f"error: {exc}", flush=True)
    finally:
        charged = sum(charges)
        print(f"credits charged in received responses: {charged}", flush=True)
        if uncertain:
            print(f"{len(uncertain)} searches ended without a known charge; your seofetch"
                  " usage page shows what they cost", flush=True)
        if env.get("GITHUB_OUTPUT"):
            with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
                fh.write(f"credits-charged={charged}\nuncertain-calls={len(uncertain)}\n")
        if env.get("GITHUB_STEP_SUMMARY"):
            with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
                fh.write(summary(stats, charged, len(uncertain), error))
    return code


def summary(stats, charged, uncertain, error):
    """The job summary: counts only, never a keyword or a key."""
    lines = ["### Rank tracking", ""]
    if error:
        lines += [f"Stopped: {flat(error)}", ""]
    rows = [("Measured today (ranked or not ranked)", stats.get("measured", 0)),
            ("Already measured earlier today, not searched again", stats.get("resumed", 0)),
            ("No data reported (an earlier answer, if any, is kept)", stats.get("no_data", 0)),
            ("Failed (an earlier answer, if any, is kept)", stats.get("failed", 0)),
            ("Not searched: run stopped first", stats.get("not_run", 0)),
            ("Credits charged in received responses", charged),
            ("Searches with an unknown charge", uncertain)]
    lines += ["| | Count |", "|---|---|"] + [f"| {label} | {n} |" for label, n in rows]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
