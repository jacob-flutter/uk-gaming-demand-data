#!/usr/bin/env python3
"""
UKI Gaming Search Demand - Google Trends and calendar-drivers fetcher, and page builder (United Kingdom only).

Same Google Trends client, rate limiting and single-file build as the UK Betting Demand dashboard,
for gaming: casino, slots, bingo, poker, lottery and instant win, general gambling and top games.

  * topics are Google Trends topic IDs, or plain search terms ("kind": "query") where Trends has no topic
  * every topic gets a five-year weekly series, a 120-day daily series with the same days one and two
    years earlier (YOY / 2YOY), and exact week / month-to-date compares for the Overview
  * calendar drivers for the Demand Drivers tab: GOV.UK bank holidays, EuroMillions and Lotto jackpots
    and rollovers (lottery.co.uk results archive), plus school holidays and UK TV moments from config.json

What it writes
  data/trends.json        all Google Trends data (source of truth)
  data/drivers.json       bank holidays, lottery draws, school holidays and TV moments
  data/status.json        last success / error per dataset (drivers:calendar for the drivers)
  data/topic_ids.json     topic IDs looked up through Trends autocomplete (config.json is never rewritten)
  data/topic_resolution.json  what each lookup matched, to check by hand
  data/trends.js, data/drivers.js   what index.html loads
  data/latest.json, data/latest.js   copied to the public data repo for the "Get latest data" button
  dashboard.html          the whole dashboard in one self-contained file (Chart.js and data inlined)

No third-party packages: standard-library Python 3.9+ only.

Usage
  python3 scripts/fetch_trends.py              # refresh whatever is stale
  python3 scripts/fetch_trends.py --force      # refresh everything
  python3 scripts/fetch_trends.py --only topic_bingo,yoy:/m/01dknw,drivers   # named datasets only
  python3 scripts/fetch_trends.py --build-only # no network, just rebuild the page files

Environment (all optional)
  SERPAPI_KEY       SerpApi Google Trends as a fallback when Google rate-limits us
                    (weekly series only; the daily and compare pulls need Google's
                    compare-time-periods mode)
  TRENDS_PROVIDER   "google" (default), "serpapi" or "auto" (default when SERPAPI_KEY is set)
  HTTPS_PROXY       standard proxy variable, honoured by urllib
  TRENDS_MIN_SLEEP / TRENDS_MAX_SLEEP   seconds between requests (default 6/14)
  TRENDS_RELAX_X509_STRICT=1   for local runs behind a company TLS-inspection proxy:
                    keeps certificate checking on but drops Python 3.13's extra strict flag

How it avoids getting blocked
  * one warm-up page load to collect Google's cookie, then reuse it
  * browser-like headers, a single session, no parallel requests
  * a randomised 6-14 s pause between every request
  * on HTTP 429 it backs off (60 s, 120 s, 240 s, with jitter) and retries
  * a circuit breaker: after 3 blocked requests in a row it stops calling Google for the run
  * each dataset has a time-to-live, so a back-up run only pulls what is out of date
  * a failed pull never overwrites good data: the last good copy is kept and marked stale
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import http.cookiejar
import json
import os
import random
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CONFIG = ROOT / "config.json"
TRENDS_JSON = DATA / "trends.json"
STATUS_JSON = DATA / "status.json"
DRIVERS_JSON = DATA / "drivers.json"
TOPIC_IDS_JSON = DATA / "topic_ids.json"
RESOLUTION_JSON = DATA / "topic_resolution.json"
LATEST_VAR = "UKGD_LATEST"  # global the page's "Get latest data" button looks for in latest.js

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
MIN_SLEEP = float(os.environ.get("TRENDS_MIN_SLEEP", "6"))
MAX_SLEEP = float(os.environ.get("TRENDS_MAX_SLEEP", "14"))
BACKOFF = [60, 120, 240]
BREAKER_LIMIT = 3


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if os.environ.get("TRENDS_RELAX_X509_STRICT") == "1" and hasattr(ssl, "VERIFY_X509_STRICT"):
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


SSL_CTX = _ssl_context()
HTTPS = urllib.request.HTTPSHandler(context=SSL_CTX)


class Blocked(Exception):
    """Google answered 429 (or similar) after all retries."""


def log(msg: str) -> None:
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today_utc() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def pause() -> None:
    time.sleep(random.uniform(MIN_SLEEP, MAX_SLEEP))


def strip_xssi(text: str) -> dict:
    """Trends prefixes JSON with )]}' to stop hijacking; drop it."""
    i = text.find("{")
    if i < 0:
        raise ValueError("no JSON object in response")
    return json.loads(text[i:])


def slug(s: str) -> str:
    """Same rule as slugQ() in index.html: lower case, runs of other characters -> '_'."""
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def http_json(url: str, timeout: int = 60) -> dict | list:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.build_opener(HTTPS).open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# --------------------------------------------------------------------------- #
# Provider 1: Google Trends web endpoints (free)
# --------------------------------------------------------------------------- #
class GoogleTrends:
    BASE = "https://trends.google.com/trends/api"

    def __init__(self, hl: str, geo: str):
        self.hl = hl
        self.geo = geo
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), HTTPS)
        self.warmed = False

    def _get(self, url: str) -> str:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": UA,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": f"{self.hl},en;q=0.8",
                "Referer": f"https://trends.google.com/trends/explore?geo={self.geo}&hl={self.hl}",
            },
        )
        for attempt in range(len(BACKOFF) + 1):
            try:
                with self.opener.open(req, timeout=40) as r:
                    return r.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                if e.code in (429, 503) and attempt < len(BACKOFF):
                    wait = BACKOFF[attempt] + random.uniform(0, 20)
                    log(f"  HTTP {e.code}, backing off {wait:.0f}s")
                    time.sleep(wait)
                    continue
                if e.code in (429, 503):
                    raise Blocked(f"HTTP {e.code}") from e
                raise
        raise Blocked("retries exhausted")

    def warm_up(self) -> None:
        if self.warmed:
            return
        try:
            self._get(f"https://trends.google.com/trends/explore?geo={self.geo}&hl={self.hl}")
        except Blocked:
            raise
        except Exception as e:  # cookie page failing is not fatal
            log(f"  warm-up page failed ({e}); continuing")
        self.warmed = True
        pause()

    def _explore(self, terms: list[str], time_range) -> list[dict]:
        times = time_range if isinstance(time_range, list) else [time_range] * len(terms)
        req = {
            "comparisonItem": [{"keyword": t, "geo": self.geo, "time": tm} for t, tm in zip(terms, times)],
            "category": 0,
            "property": "",
        }
        url = f"{self.BASE}/explore?hl={self.hl}&tz=0&req=" + urllib.parse.quote(json.dumps(req))
        return strip_xssi(self._get(url))["widgets"]

    def _widget(self, kind: str, widget: dict) -> dict:
        url = (
            f"{self.BASE}/widgetdata/{kind}?hl={self.hl}&tz=0&req="
            + urllib.parse.quote(json.dumps(widget["request"]))
            + "&token="
            + widget["token"]
        )
        return strip_xssi(self._get(url))

    def timeseries(self, terms: list[str], time_range: str) -> dict:
        self.warm_up()
        widgets = self._explore(terms, time_range)
        w = next(x for x in widgets if x["id"] == "TIMESERIES")
        pause()
        d = self._widget("multiline", w)
        rows = d["default"]["timelineData"]
        return {
            "t": [int(r["time"]) for r in rows],
            "v": [r["value"] for r in rows],
            "p": [1 if r.get("isPartial") else 0 for r in rows],
        }

    def multirange(self, term: str, ranges: list[str]) -> dict:
        """One term over several date ranges on ONE shared scale (Trends' compare-time-periods)."""
        self.warm_up()
        widgets = self._explore([term] * len(ranges), ranges)
        w = next(x for x in widgets if x["id"] == "TIMESERIES")
        pause()
        rows = self._widget("multirange", w)["default"]["timelineData"]
        n = len(ranges)
        return {
            "ranges": ranges,
            "t": [int(rows[0]["columnData"][i]["time"]) for i in range(n)],
            "v": [[r["columnData"][i]["value"] for r in rows] for i in range(n)],
            "p": [[1 if r["columnData"][i].get("isPartial") else 0 for r in rows] for i in range(n)],
        }

    def autocomplete(self, text: str) -> list[dict]:
        """Topic suggestions Google Trends shows in its search box: [{mid, title, type}]."""
        self.warm_up()
        d = strip_xssi(self._get(f"{self.BASE}/autocomplete/{urllib.parse.quote(text)}?hl={self.hl}&tz=0"))
        return d.get("default", {}).get("topics", [])

    def related(self, term: str, time_range: str) -> dict:
        """Related queries for one term: top and rising (for the Rising games card)."""
        self.warm_up()
        widgets = self._explore([term], time_range)
        out: dict = {"top": [], "rising": []}
        for w in widgets:
            if w["id"] == "RELATED_QUERIES":
                pause()
                d = self._widget("relatedsearches", w)
                lists = d["default"]["rankedList"]
                out["top"] = [[k["query"], k["value"]] for k in (lists[0]["rankedKeyword"] if lists else [])][:20]
                out["rising"] = [[k["query"], k["formattedValue"]] for k in (lists[1]["rankedKeyword"] if len(lists) > 1 else [])][:20]
        return out


# --------------------------------------------------------------------------- #
# Provider 2: SerpApi (paid, optional) - same output shape, weekly series only
# --------------------------------------------------------------------------- #
class SerpApi:
    URL = "https://serpapi.com/search.json"

    def __init__(self, key: str, hl: str, geo: str):
        self.key, self.hl, self.geo = key, hl.split("-")[0], geo

    def _call(self, **params) -> dict:
        params.update({"engine": "google_trends", "api_key": self.key, "geo": self.geo, "hl": self.hl, "tz": "0"})
        d = http_json(self.URL + "?" + urllib.parse.urlencode(params))
        if "error" in d:
            raise RuntimeError(d["error"])
        return d

    def timeseries(self, terms: list[str], time_range: str) -> dict:
        d = self._call(q=",".join(terms), date=time_range, data_type="TIMESERIES")
        rows = d["interest_over_time"]["timeline_data"]
        return {
            "t": [int(r["timestamp"]) for r in rows],
            "v": [[int(x.get("extracted_value", 0)) for x in r["values"]] for r in rows],
            "p": [1 if r.get("partial_data") else 0 for r in rows],
        }

    def multirange(self, term: str, ranges: list[str]) -> dict:
        raise NotImplementedError("daily compare-time-periods pulls are Google-only")

    def autocomplete(self, text: str) -> list[dict]:
        raise NotImplementedError("topic lookup is Google-only")

    def related(self, term: str, time_range: str) -> dict:
        d = self._call(q=term, date=time_range, data_type="RELATED_QUERIES")
        rq = d.get("related_queries", {})
        return {"top": [[x["query"], x.get("extracted_value", 0)] for x in rq.get("top", [])][:20],
                "rising": [[x["query"], x.get("value", "")] for x in rq.get("rising", [])][:20]}



def http_text(url: str, timeout: int = 60) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"})
    with urllib.request.build_opener(HTTPS).open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


# --------------------------------------------------------------------------- #
# Calendar drivers (Demand Drivers tab)
# --------------------------------------------------------------------------- #
def fetch_bank_holidays(dcfg: dict) -> list[dict]:
    data = http_json(dcfg["bank_holidays_url"])
    events = data[dcfg.get("bank_holidays_division", "england-and-wales")]["events"]
    out = [{"date": e["date"], "title": e["title"]} for e in events]
    if len(out) < 8:
        raise ValueError("GOV.UK bank holidays response looks too short")
    return sorted(out, key=lambda e: e["date"])


ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)


def parse_lottery_archive(page: str, game: str) -> list[list]:
    """One row per draw: [date, jackpot in GBP rounded to the nearest 100k, code].
    Code: R = rolled over, D = roll down (Lotto must-be-won draw shared down), W = won.
    The archive writes the pound sign as &pound;, so cells are HTML-unescaped before parsing."""
    out = []
    for row in ROW_RE.findall(page):
        m = re.search(rf'href="/{game}/results-(\d\d)-(\d\d)-(\d{{4}})"', row)
        if not m:
            continue
        cells = CELL_RE.findall(row)
        if not cells:
            continue
        last = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", cells[-1]))).strip()
        amt = re.search(r"£\s*([\d,]+)", last)
        if not amt:
            continue
        gbp = int(amt.group(1).replace(",", ""))
        low = last.lower()
        code = "D" if "roll down" in low or "rolldown" in low else ("R" if "roll" in low else "W")
        out.append([f"{m.group(3)}-{m.group(2)}-{m.group(1)}", int(round(gbp / 100000.0)) * 100000, code])
    return out


def fetch_lottery(lcfg: dict, prev: dict) -> tuple[dict, list[str]]:
    """Re-reads the current year (and any year not held yet); keeps earlier years from the last good copy."""
    this_year = today_utc().year
    years = list(range(this_year - int(lcfg.get("years_back", 3)), this_year + 1))
    out, errors = {}, []
    for game in lcfg.get("games", ["euromillions", "lotto"]):
        rows = {r[0]: r for r in prev.get(game, [])}
        have_years = {r[0][:4] for r in rows.values()}
        for y in years:
            if y != this_year and str(y) in have_years:
                continue
            url = lcfg["archive_url"].format(game=game, year=y)
            try:
                draws = parse_lottery_archive(http_text(url), game)
                if not draws:
                    raise RuntimeError("no draws found in the page")
                for r in draws:
                    rows[r[0]] = r
                log(f"  {game} {y}: {len(draws)} draws")
            except Exception as e:  # noqa: BLE001
                errors.append(f"{game} {y}: {e}")
                log(f"  {game} {y}: {e}")
            time.sleep(random.uniform(1.5, 3.5))
        first = f"{years[0]}-01-01"
        out[game] = sorted((r for r in rows.values() if r[0] >= first), key=lambda r: r[0])
    return out, errors


def refresh_drivers(config: dict, status: dict) -> None:
    dcfg = config.get("drivers") or {}
    prev = load_json(DRIVERS_JSON, {})
    drivers = dict(prev)
    errors = []
    st = status.setdefault("drivers:calendar", {})
    st["tried_at"] = now_iso()
    try:
        drivers["bank_holidays"] = fetch_bank_holidays(dcfg)
        drivers["bank_holidays_source"] = f"GOV.UK bank holidays ({dcfg.get('bank_holidays_division', 'england-and-wales')})"
        log(f"  bank holidays: {len(drivers['bank_holidays'])}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"bank holidays: {type(e).__name__}: {e}")
        if not drivers.get("bank_holidays"):
            drivers["bank_holidays"] = dcfg.get("bank_holidays_fallback", [])
            drivers["bank_holidays_source"] = "fallback list in config.json"
    if dcfg.get("lottery"):
        lot, lerr = fetch_lottery(dcfg["lottery"], prev.get("lottery", {}))
        drivers["lottery"] = lot
        drivers["lottery_source"] = "lottery.co.uk results archive"
        if lerr:
            errors.append("RuntimeError: " + "; ".join(lerr))
    drivers.update(calendar_from_config(dcfg))
    drivers["updated"] = now_iso()
    DRIVERS_JSON.write_text(json.dumps(drivers, indent=1, ensure_ascii=False), encoding="utf-8")
    if errors:
        st["error"] = "; ".join(errors)
    else:
        st.update({"ok_at": now_iso(), "source": "gov.uk + lottery.co.uk", "error": None})


def calendar_from_config(dcfg: dict) -> dict:
    return {k: dcfg.get(k, []) for k in ("school_holidays", "tv_moments", "safer_gambling_week", "flags", "other")}


# --------------------------------------------------------------------------- #
# Config and scheduling
# --------------------------------------------------------------------------- #
def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def effective_config(config: dict) -> dict:
    """config.json plus topic IDs looked up earlier (data/topic_ids.json). config.json is never rewritten."""
    ids = load_json(TOPIC_IDS_JSON, {})
    for t in config["topics"]:
        hit = ids.get(t["id"])
        if not t.get("term") and hit:
            t["term"] = hit["term"]
            t.setdefault("trends_name", f'{hit["title"]} (Google Trends topic: {hit["type"]}, looked up automatically)')
        t.setdefault("queries", [])
    config["groups"] = build_groups(config)
    return config


def build_groups(config: dict) -> dict:
    """Every weekly five-year Google request, generated from topics and their example queries.
    Each group is ONE request with up to 5 terms on one 0-100 scale."""
    ttl = config.get("intervals", {}).get("weekly_ttl_hours", 144)
    groups: dict = {}
    for t in config["topics"]:
        if not t.get("term"):
            continue
        groups["topic_" + t["id"]] = {"family": "topic", "topic": t["id"], "terms": [t["term"]], "time": "today 5-y", "ttl_hours": ttl}
    topic_terms = {t["term"] for t in config["topics"] if t.get("term")}
    for t in config["topics"]:
        if not t.get("term"):
            continue
        for q in t.get("queries", []):
            if q in topic_terms:
                continue
            groups.setdefault("q_" + slug(q), {"family": "query", "topic": t["id"], "terms": [q], "time": "today 5-y", "ttl_hours": ttl})
    # Brand groups are always listed (the page knows the brand set), but only pulled while
    # "brand_intelligence" is true in config.json.
    a = config.get("anchor")
    if a:
        bterms = [b["term"] for b in config.get("brands", []) if b["term"] != a]
        for i in range(0, len(bterms), 4):
            groups[f"br{i // 4 + 1}"] = {"family": "brand", "terms": [a] + bterms[i:i + 4], "time": "today 5-y", "ttl_hours": ttl}
    return groups



def is_stale(status: dict, key: str, ttl_hours: float) -> bool:
    s = status.get(key, {})
    if not s.get("ok_at"):
        return True
    last = dt.datetime.strptime(s["ok_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    return dt.datetime.now(dt.timezone.utc) - last > dt.timedelta(hours=ttl_hours)


def yoy_ranges(days: int, years_back: int) -> list[str]:
    """Last `days` days to yesterday, plus the same weekdays 1..years_back years earlier (364-day steps)."""
    end = today_utc() - dt.timedelta(days=1)
    out = []
    for k in range(years_back + 1):
        e = end - dt.timedelta(days=364 * k)
        out.append(f"{(e - dt.timedelta(days=days - 1)).isoformat()} {e.isoformat()}")
    return out


def last_complete_day(trends: dict, config: dict) -> dt.date:
    """Last non-partial day of the first topic's daily series (what the page calls REF.last)."""
    yoy = trends.get("yoy", {})
    for t in config["topics"]:
        y = yoy.get(t.get("term"))
        if y and y.get("v"):
            n = len(y["v"][0])
            last = n - 1
            while last > 0 and y["p"][0][last]:
                last -= 1
            return dt.datetime.fromtimestamp(y["t"][0], dt.timezone.utc).date() + dt.timedelta(days=last)
    return today_utc() - dt.timedelta(days=2)


def compare_ranges(per: str, last: dt.date) -> list[str] | None:
    """The four exact periods the Overview compares: this period, the one before, and the same
    weekdays 364 and 728 days earlier. Week = last completed Monday-Sunday week; mtd = month to date."""
    r = lambda a, b: f"{a.isoformat()} {b.isoformat()}"  # noqa: E731
    if per == "week":
        sun = last - dt.timedelta(days=(last.weekday() + 1) % 7)
        mon = sun - dt.timedelta(days=6)
        spans = [(mon, sun), (mon - dt.timedelta(days=7), sun - dt.timedelta(days=7))]
    else:
        a = last.replace(day=1)
        n = (last - a).days + 1
        if n < 7:
            return None  # too short for a daily compare; the page uses the 120-day series instead
        spans = [(a, last), (a - dt.timedelta(days=n), a - dt.timedelta(days=1))]
    a, b = spans[0]
    spans += [(a - dt.timedelta(days=364 * k), b - dt.timedelta(days=364 * k)) for k in (1, 2)]
    return [r(x, y) for x, y in spans]


def looks_valid(series: dict, n_terms: int) -> bool:
    v = series.get("v") or []
    if len(v) < 20 or any(len(row) != n_terms for row in v):
        return False
    return any(any(x > 0 for x in row) for row in v)


# --------------------------------------------------------------------------- #
# Topic lookup for topics added with "term": null
# --------------------------------------------------------------------------- #
def resolve_topics(google: GoogleTrends, config: dict) -> None:
    ids = load_json(TOPIC_IDS_JSON, {})
    log_rows = load_json(RESOLUTION_JSON, [])
    todo = [t for t in config["topics"] if not t.get("term") and t["id"] not in ids and t.get("search")]
    for t in todo:
        try:
            cands = google.autocomplete(t["search"])
        except Exception as e:  # noqa: BLE001
            log(f"  topic lookup {t['id']}: {e}")
            continue
        titles = {x.lower() for x in t.get("titles", [t["search"]])}
        want_type = (t.get("type") or "").lower()
        hit = next((c for c in cands if c.get("title", "").lower() in titles and (not want_type or want_type in c.get("type", "").lower())), None)
        log_rows = [r for r in log_rows if r.get("id") != t["id"]]
        log_rows.append({"id": t["id"], "search": t["search"], "at": now_iso(),
                         "matched": ({"term": hit["mid"], "title": hit["title"], "type": hit["type"]} if hit else None),
                         "candidates": [[c.get("mid"), c.get("title"), c.get("type")] for c in cands[:8]]})
        if hit:
            ids[t["id"]] = {"term": hit["mid"], "title": hit["title"], "type": hit["type"], "at": now_iso()}
            log(f"  topic {t['id']} -> {hit['mid']} ({hit['title']}, {hit['type']})")
        else:
            log(f"  topic {t['id']}: no match for {t['search']!r}; set its term by hand in config.json")
        pause()
    TOPIC_IDS_JSON.write_text(json.dumps(ids, indent=1, ensure_ascii=False), encoding="utf-8")
    RESOLUTION_JSON.write_text(json.dumps(log_rows, indent=1, ensure_ascii=False), encoding="utf-8")



# --------------------------------------------------------------------------- #
# Page build
# --------------------------------------------------------------------------- #
PAGE_CONFIG_KEYS = ("geo", "title", "subtitle", "credit", "portfolio_label", "live_data_url", "live_data_scripts",
                    "topics", "brands", "our_brands", "anchor", "ambiguous_terms", "groups", "yoy_daily", "related",
                    "topic_categories", "brand_intelligence", "drivers", "headline_name", "context_categories",
                    "rising", "atl", "viewership", "events")


def build_js(trends: dict, status: dict, config: dict) -> None:
    payload = dict(trends)
    payload["status"] = status
    payload["config"] = {k: config[k] for k in PAGE_CONFIG_KEYS if k in config}
    trends_js = "window.TRENDS = " + json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + ";\n"
    (DATA / "trends.js").write_text(trends_js, encoding="utf-8")

    drivers = load_json(DRIVERS_JSON, {})
    dcfg = config.get("drivers") or {}
    if not drivers.get("bank_holidays"):
        drivers["bank_holidays"] = dcfg.get("bank_holidays_fallback", [])
        drivers.setdefault("bank_holidays_source", "fallback list in config.json")
    drivers.update(calendar_from_config(dcfg))  # edits to school / TV dates show up without a network refresh
    drivers_js = "window.DRIVERS = " + json.dumps(drivers, separators=(",", ":"), ensure_ascii=False) + ";\n"
    (DATA / "drivers.js").write_text(drivers_js, encoding="utf-8")

    # Public "latest data" files for the Get latest data button (copied to the data repo by the workflow).
    latest = {"trends": payload, "drivers": drivers}
    blob = json.dumps(latest, separators=(",", ":"), ensure_ascii=False)
    (DATA / "latest.json").write_text(blob, encoding="utf-8")
    (DATA / "latest.js").write_text(f"window.{LATEST_VAR} = " + blob + ";\n", encoding="utf-8")

    # One self-contained file (data and chart library inlined) that can be emailed, opened offline or hosted.
    try:
        page = (ROOT / "index.html").read_text(encoding="utf-8")
        lib = ROOT / "vendor" / "chart.umd.js"
        if lib.exists():
            page = re.sub(r'<script src="https://cdnjs[^"]*chart[^"]*"></script>',
                          lambda _: "<script>" + lib.read_text(encoding="utf-8").replace("</script", "<\\/script") + "</script>", page, flags=re.I)
        page = page.replace("<head>", "<head>\n<script>window.SNAPSHOT=true;</script>", 1)
        for name, text in (("trends.js", trends_js), ("drivers.js", drivers_js)):
            tag = f'<script src="data/{name}"></script>'
            page = page.replace(tag, "<script>\n" + text.replace("</", "<\\/") + "\n</script>")
        (ROOT / "dashboard.html").write_text(page, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log(f"  single-file build skipped: {e}")
    log("rebuilt data/trends.js, data/drivers.js, data/latest.* and dashboard.html")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--build-only", action="store_true")
    args = ap.parse_args()

    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    if config.get("geo") != "GB":
        log("config.json geo must be GB (United Kingdom); this dashboard is UK-only")
        return 2
    DATA.mkdir(exist_ok=True)
    trends = load_json(TRENDS_JSON, {})
    for k in ("groups", "yoy", "compare"):
        trends.setdefault(k, {})
    status = load_json(STATUS_JSON, {})

    if args.build_only:
        build_js(trends, status, effective_config(config))
        return 0

    iv = config.get("intervals", {})
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    want = lambda k, ttl: (k in only) if only else (args.force or is_stale(status, k, ttl))  # noqa: E731

    # Calendar drivers first: cheap, and not Google, so a Trends block never stops them.
    if config.get("drivers") and (("drivers" in only) if only else (args.force or is_stale(status, "drivers:calendar", iv.get("drivers_ttl_hours", 20)))):
        log("calendar drivers (GOV.UK bank holidays, lottery.co.uk jackpots)")
        try:
            refresh_drivers(config, status)
        except Exception as e:  # noqa: BLE001
            status.setdefault("drivers:calendar", {})["error"] = f"{type(e).__name__}: {e}"
            log(f"drivers failed: {e}")

    key = os.environ.get("SERPAPI_KEY", "").strip()
    mode = os.environ.get("TRENDS_PROVIDER", "auto" if key else "google").lower()
    google = GoogleTrends(config["hl"], config["geo"]) if mode in ("google", "auto") else None
    serp = SerpApi(key, config["hl"], config["geo"]) if key and mode in ("serpapi", "auto") else None
    if not google and not serp:
        log("TRENDS_PROVIDER=serpapi needs SERPAPI_KEY")
        return 2

    if google:
        try:
            resolve_topics(google, config)
        except Blocked as e:
            log(f"topic lookup blocked ({e}); carrying on")
    config = effective_config(config)

    # Jobs in priority order: topic daily series first (they drive the Overview), then the exact
    # compares, then weekly series, then the example queries.
    jobs: list[tuple] = []
    yd = config["yoy_daily"]
    ranges = yoy_ranges(yd["days"], yd["years_back"])
    topic_terms = list(dict.fromkeys(t["term"] for t in config["topics"] if t.get("term")))
    query_terms = [q for t in config["topics"] if t.get("term") for q in t["queries"] if q not in topic_terms]
    query_terms = list(dict.fromkeys(query_terms))
    for term in topic_terms:
        if want("yoy:" + term, iv.get("topic_daily_ttl_hours", yd.get("ttl_hours", 20))):
            jobs.append(("yoy", term, None))
    for per in ("week", "mtd"):
        for t in config["topics"]:
            if t.get("term") and t.get("compare", True) and want(f"cmp:{per}:{t['term']}", iv.get("compare_ttl_hours", 20)):
                jobs.append(("cmp", t["term"], per))
    for gid, g in config["groups"].items():
        if g["family"] == "brand" and not (config.get("brand_tab") or config.get("brand_intelligence")):
            continue
        if g["family"] in ("topic", "brand") and want(gid, g["ttl_hours"]):
            jobs.append(("ts", gid, g))
    for term in query_terms:
        if want("yoy:" + term, iv.get("query_daily_ttl_hours", 68)):
            jobs.append(("yoy", term, None))
    for gid, g in config["groups"].items():
        if g["family"] == "query" and want(gid, g["ttl_hours"]):
            jobs.append(("ts", gid, g))
    rcfg = config.get("rising") or {}
    rising_seeds = [x["term"] for x in rcfg.get("seeds", [])]
    for term in rising_seeds:
        if want("related:" + term, rcfg.get("ttl_hours", 68)):
            jobs.append(("rel", term, rcfg.get("time", "today 3-m")))

    log(f"{len(jobs)} Google Trends job(s) to run; provider mode = {mode}")
    blocked_in_a_row, google_off, changed = 0, False, 0
    for kind, ident, spec in jobs:
        if kind == "ts":
            skey = ident
        elif kind == "yoy":
            skey = "yoy:" + ident
        elif kind == "rel":
            skey = "related:" + ident
        else:
            skey = f"cmp:{spec}:{ident}"
        if kind == "cmp":
            cr = compare_ranges(spec, last_complete_day(trends, config))
            if cr is None:
                continue
        st = status.setdefault(skey, {})
        st["tried_at"] = now_iso()
        result, source, err = None, None, None
        providers = []
        if google and not google_off:
            providers.append(("google", google))
        if serp and kind in ("ts", "rel"):
            providers.append(("serpapi", serp))
        if not providers:
            st["error"] = st.get("error") or "skipped: Google stopped for this run (rate limit)"
            continue
        for name, prov in providers:
            try:
                log(f"{kind} {ident}{' ' + spec if kind == 'cmp' else ''} via {name}")
                if kind == "rel":
                    r = prov.related(ident, spec)
                    if not r.get("top") and not r.get("rising"):
                        raise ValueError("no related queries returned")
                elif kind == "ts":
                    r = prov.timeseries(spec["terms"], spec["time"])
                    if not looks_valid(r, len(spec["terms"])):
                        raise ValueError("response failed sanity checks (empty / all-zero / wrong width)")
                elif kind == "yoy":
                    r = prov.multirange(ident, ranges)
                    if len(r["v"][0]) < 28 or not any(r["v"][0]):
                        raise ValueError("daily response failed sanity checks (empty or all zero)")
                else:
                    r = prov.multirange(ident, cr)
                    if any(len(x) != len(r["v"][0]) for x in r["v"]) or len(r["v"][0]) < 7:
                        raise ValueError("compare response failed sanity checks")
                result, source = r, name
                if name == "google":
                    blocked_in_a_row = 0
                break
            except Blocked as e:
                err = f"{name}: blocked ({e})"
                log("  " + err)
                if name == "google":
                    blocked_in_a_row += 1
                    if blocked_in_a_row >= BREAKER_LIMIT:
                        google_off = True
                        log("  circuit breaker: no more Google calls this run")
            except Exception as e:  # noqa: BLE001
                err = f"{name}: {type(e).__name__}: {e}"
                log("  " + err)
        if result is not None:
            if kind == "ts":
                trends["groups"][ident] = {"terms": spec["terms"], "time": spec["time"], **result}
            elif kind == "yoy":
                trends["yoy"][ident] = result
            elif kind == "rel":
                trends.setdefault("related", {})[ident] = {**result, "time": spec, "at": now_iso()}
            else:
                trends["compare"].setdefault(spec, {})[ident] = result
            st.update({"ok_at": now_iso(), "source": source, "error": None})
            changed += 1
        else:
            st["error"] = err or "no provider available"
        if google and not google_off:
            pause()

    # Drop data for anything removed from config.json.
    for gid in list(trends["groups"]):
        if gid not in config["groups"]:
            trends["groups"].pop(gid)
    keep = set(topic_terms) | set(query_terms)
    for t in list(trends["yoy"]):
        if t not in keep:
            trends["yoy"].pop(t)
    cmp_terms = {t["term"] for t in config["topics"] if t.get("term") and t.get("compare", True)}
    for per in list(trends["compare"]):
        for t in list(trends["compare"][per]):
            if t not in cmp_terms:
                trends["compare"][per].pop(t)
    # status rows for datasets no longer pulled (removed topics, compare switched off, brands off)
    live = set(config["groups"]) | {"yoy:" + t for t in keep} | {f"cmp:{p}:{t}" for p in ("week", "mtd") for t in cmp_terms} \
        | {"related:" + t for t in rising_seeds} | {"drivers:calendar"}
    for k in list(status):
        if k not in live:
            status.pop(k)
    trends.setdefault("related", {})
    for t in list(trends["related"]):
        if t not in rising_seeds:
            trends["related"].pop(t)
    trends["geo"] = config["geo"]
    trends["pulled"] = now_iso()
    TRENDS_JSON.write_text(json.dumps(trends, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    STATUS_JSON.write_text(json.dumps(status, indent=1, sort_keys=True), encoding="utf-8")
    build_js(trends, status, config)

    failed = [k for k, v in status.items() if v.get("error")]
    log(f"done: {changed} updated, {len(failed)} with errors {failed if failed else ''}")
    # Exit 0 even with some failures so the workflow still publishes the last good data.
    return 0


if __name__ == "__main__":
    sys.exit(main())
