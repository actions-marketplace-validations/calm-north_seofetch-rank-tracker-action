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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

VERSION = "1.0.0"
BASE_URL = "https://api.seofetch.com"
CLIENT_TIMEOUT_S = 195  # the API holds a search for up to 180 s
MAX_RETRIES = 2
DEFAULT_WAIT_S = 60
CREDITS_PER_CALL = {10: 1, 100: 10}
# The request failed and was refunded. Only these may be bought again under a
# new key; after anything else the first call may still be charged.
NEW_KEY_CODES = frozenset({"upstream_error", "upstream_blocked", "upstream_busy",
                           "upstream_timeout", "not_started", "data_not_ready"})
FIELDS = ("date", "query", "device", "location", "language", "depth",
          "rank", "url", "status")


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
    for attempt in range(MAX_RETRIES + 1):
        if run["stop"].is_set() or not run["limiter"].wait():
            break
        status, body, retry_after = post(run["url"], run["api_key"], key, payload)
        if status == 200 and body and isinstance(body.get("data"), dict):
            # Counted here, so a crash later cannot lose what was paid.
            run["charges"].append(body.get("credits", {}).get("charged", 0))
            return body, False
        code, text = describe(status, body)
        if status is not None:
            print(f"keyword {flat(query)!r}: {text}", flush=True)
        if status == 409:
            return None, True
        if code in NEW_KEY_CODES:
            suffix += 1
            key = f"{base}-r{suffix}"
        elif status is not None and 300 <= status < 500 and status != 429:
            run["stop"].set()
            raise Fatal(text)
        if attempt < MAX_RETRIES:
            run["sleep"](DEFAULT_WAIT_S if retry_after is None else retry_after)
    return None, False


def to_row(run, query, body):
    row = {"date": run["date"].isoformat(), "query": query, "device": run["device"],
           "location": run["location"], "language": run["language"],
           "depth": run["depth"], "rank": None, "url": None, "status": "error"}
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
    return tuple(str(row[f]) for f in ("query", "device", "location", "language", "depth"))


def better(old, new):
    """What to keep: a failure never replaces an answer, and no_data never
    replaces a rank."""
    if old is None:
        return new
    if new["status"] == "error" and old["status"] != "error":
        return old
    if new["status"] == "no_data" and old["status"] == "ranked":
        return old
    return new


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

    def one(query):
        if run["stop"].is_set():
            return None
        try:
            body, conflict = search(run, query)
        except Fatal as exc:
            return exc
        if body is None and run["stop"].is_set():
            return None
        return to_row(run, query, body), body, conflict

    with ThreadPoolExecutor(run["concurrency"]) as pool:
        results = list(pool.map(one, run["keywords"]))

    code, current = 0, {}
    for query, result in zip(run["keywords"], results):
        wanted = identity(to_row(run, query, None))
        if isinstance(result, Fatal):
            print(f"stopped: {result}", flush=True)
            code = 1
        if result is None or isinstance(result, Fatal):
            if wanted in latest:
                current[wanted] = latest[wanted]
            continue
        row, body, conflict = result
        dated[wanted] = better(dated.get(wanted), row)
        current[wanted] = better(latest.get(wanted), dated[wanted])
        if body is not None:
            print(f"keyword {flat(query)!r}: {row['status']} {row['rank'] or ''}"
                  f" request_id {flat(body.get('request_id'))}", flush=True)
        elif conflict and dated[wanted]["status"] != "error":
            print(f"keyword {flat(query)!r}: kept the earlier result", flush=True)
        else:
            code = 1

    if dated:
        write(out / f"{date}.json", as_json(list(dated.values())))
        write(out / f"{date}.csv", as_csv(list(dated.values())))
    if current:
        write(out / "latest.json", as_json(list(current.values())))
    return code


def main(env=os.environ, *, base_url=BASE_URL, today=None, sleep=None,
         clock=time.monotonic):
    # Mask first, one line at a time: a mask command ends at a newline.
    for line in env.get("SEOFETCH_API_KEY", "").split():
        print("::add-mask::" + line.replace("%", "%25"), flush=True)
    stop = threading.Event()
    sleep = sleep or stop.wait  # a fatal answer wakes the threads that wait
    charges, code = [], 1
    try:
        run = read_settings(env)
        run.update(url=base_url + "/v1/search", stop=stop, sleep=sleep, charges=charges,
                   limiter=Limiter(run["max_per_hour"], sleep, clock, stop),
                   date=today or datetime.datetime.now(datetime.timezone.utc).date())
        code = track(run)
    except Fatal as exc:
        print(f"error: {exc}", flush=True)
    finally:
        charged = sum(charges)
        print(f"credits charged in received responses: {charged}", flush=True)
        if env.get("GITHUB_OUTPUT"):
            with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
                fh.write(f"credits-charged={charged}\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
