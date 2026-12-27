#!/usr/bin/env python3
"""
scanner.py — main entry point. Modes A (free, pure code) and B (manual, AI).

CLI:
  python scanner.py --once                     one Mode-A scan (used by scan.yml)
  python scanner.py --smart --model haiku|sonnet   Mode-B enrichment (smart-scan.yml)
  python scanner.py --test-sources             fetch every source, print health, write nothing
  python scanner.py --dry-run                  full Mode-A scan to a temp dir; no seen/alerts

Mode A is strictly LLM-free. Mode B is the only path that uses the Claude API.
"""
from __future__ import annotations

import os
import re
import sys
import json
import time
import argparse
import tempfile
import datetime as dt
from difflib import SequenceMatcher

import yaml

import fetchers
import parsers
import classify
import render
import notify
import smart
import guard

UTC = dt.timezone.utc
HERE = os.path.dirname(os.path.abspath(__file__))


def now_utc() -> dt.datetime:
    return dt.datetime.now(UTC).replace(microsecond=0)


def iso(d: dt.datetime) -> str:
    return d.replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------- #
#  IO helpers
# --------------------------------------------------------------------------- #
def load_yaml(name: str) -> dict:
    with open(os.path.join(HERE, name), "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path: str, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def write_text(path: str, text: str):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


# --------------------------------------------------------------------------- #
#  Fetch + parse one source
# --------------------------------------------------------------------------- #
_TITLE_TAIL = re.compile(r"\s*\|\s*Bitget.*$", re.I)


def _resolve_detail_titles(candidates: list, cfg: dict, cap: int = 12):
    """Fill in real titles for image-tile cards by reading their detail pages."""
    budget = cap
    for c in candidates:
        if not c.get("needs_detail_title") or budget <= 0:
            continue
        budget -= 1
        html = fetchers.fetch_detail_fast(c.get("url", ""), cfg)
        if not html:
            continue
        text = parsers._text(html)
        m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        title = _TITLE_TAIL.sub("", (m.group(1) if m else "")).strip()
        if len(title) >= 12:
            c["name"] = title[:140]
        c["body"] = re.sub(r"\s+", " ", text)[:1200]
        if not c.get("prize"):
            c["prize"] = parsers._guess_prize(c["name"] + " " + c["body"][:300])
        time.sleep(0.4)


def scan_source(source: dict, cfg: dict, now_iso: str):
    """Returns (records, health)."""
    payload, health = fetchers.fetch(source, cfg)
    if payload is None:
        return [], health

    try:
        candidates = parsers.parse_source(source, payload, cfg)
    except Exception as e:  # noqa: BLE001
        health["status"] = "failed"
        health["error"] = f"parse error: {str(e)[:160]}"
        return [], health

    # Some hubs render competitions as image tiles with no readable title
    # (Bitget's events hub). Those candidates ask for their title to be read
    # from the detail page, which is static HTML.
    _resolve_detail_titles(candidates, cfg)

    records, newest = [], None
    for cand in candidates:
        try:
            rec = parsers.build_record(cand, source, cfg, now_iso)
        except Exception as e:  # noqa: BLE001
            print(f"[scan] build_record error ({source.get('name')}): {e}")
            continue
        if rec:
            records.append(rec)
        # track newest published date for freshness, from ALL candidates
        pub = cand.get("published_utc")
        if pub and (newest is None or pub > newest):
            newest = pub

    health["newest_item_date"] = newest
    health["kept"] = len(records)
    health["seen_raw"] = len(candidates)

    # freshness -> stale
    stale_days = source.get("stale_days", cfg.get("thresholds", {}).get("stale_days_default", 5))
    if health["status"] == "ok" and newest:
        try:
            age = (now_utc() - dt.datetime.fromisoformat(newest)).days
            if age > stale_days:
                health["status"] = "stale"
                health["error"] = f"newest item {age}d old (> {stale_days}d)"
        except Exception:
            pass
    if health["status"] == "ok" and not candidates:
        health["status"] = "empty"
    return records, health


# --------------------------------------------------------------------------- #
#  Dedup: official URL first, then fuzzy (venue + name)
# --------------------------------------------------------------------------- #
def _fuzzy(a: str, b: str) -> float:
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def _name_tokens(name: str) -> set:
    """Comparison tokens of a comp name: alphanumeric words only (emoji, brackets,
    punctuation and word order all ignored)."""
    # "50,000" is one number: split into "50" + "000" the "50" looked like a round no.
    joined = re.sub(r"(?<=\d),(?=\d{3})", "", (name or "").lower())
    return set(re.findall(r"[a-z0-9]+", joined))


# Tokens that mark a DIFFERENT round/edition of a recurring competition.
_ROUND_TOKENS = {"round", "phase", "season", "part", "edition", "episode",
                 "ii", "iii", "iv", "v", "vi", "vii"}


def _round_extra(extra: set) -> bool:
    """True if the extra tokens indicate another round/phase (incl. small numbers)."""
    for t in extra:
        if t in _ROUND_TOKENS:
            return True
        if re.fullmatch(r"\d{1,2}(?:st|nd|rd|th)?", t):
            return True
    return False


_TICKER_RE = re.compile(r"\b[A-Z][A-Z0-9]{1,9}\b")


def _different_coin(a: str, b: str) -> bool:
    """
    True if each title names a ticker the other one doesn't. Series titles differ
    only in the coin ("Trade Capricorn (APR) and Share $200K" / "Trade Intuition
    (TRUST) and Share $200K" are 90%+ alike) and were merged into one event.
    """
    ta, tb = set(_TICKER_RE.findall(a or "")), set(_TICKER_RE.findall(b or ""))
    return bool(ta - tb) and bool(tb - ta)


_ROUND_NO = re.compile(r"(?:\b(?:round|phase|season|part|edition|episode|week|vol)\b|#)\W{0,3}"
                       r"(\d{1,4}|[ivx]{1,5})\b", re.I)


def _different_round(a: str, b: str) -> bool:
    """
    True if both names state a round/season/episode number and the numbers differ.
    "Onchain trading challenge round 142" and "round 143" are 97% the same text, so
    the similarity test merged them and one real competition disappeared.
    """
    x = [n.lower() for n in _ROUND_NO.findall(a or "")]
    y = [n.lower() for n in _ROUND_NO.findall(b or "")]
    return bool(x and y and x != y)


def dedup(records: list) -> list:
    kept, by_url = [], {}
    for r in records:
        cu = parsers.clean_url(r.get("official_link", ""))
        if cu and cu in by_url:
            _merge_dupe(by_url[cu], r)
            continue
        # fuzzy: same venue + very similar name, OR one name contained in the other
        # (aggregator often uses the short title: "Spot Trading Arena" vs
        #  "Spot Trading Arena: Pick your pair and compete for ...")
        dup = None
        rt = _name_tokens(r.get("name"))
        rname = (r.get("name") or "").lower()
        for k in kept:
            if (k["venue"] != r["venue"] or _different_round(k.get("name"), r.get("name"))
                    or _different_coin(k.get("name"), r.get("name"))):
                continue
            kt = _name_tokens(k.get("name"))
            small, big = (rt, kt) if len(rt) <= len(kt) else (kt, rt)
            # token-subset containment: the short title's words all appear in the
            # long one ("Spot Trading Arena" ⊂ "Spot Trading Arena: Pick your pair…",
            # emoji/word-order-proof). Guard: "X" vs "X Round II" are DIFFERENT
            # competitions — extra round/phase/number tokens block the merge.
            contained = (len(small) >= 3 and small <= big
                         and not _round_extra(big - small))
            if contained or _fuzzy((k.get("name") or "").lower(), rname) > 0.9:
                dup = k
                break
        if dup:
            _merge_dupe(dup, r)
            continue
        kept.append(r)
        if cu:
            by_url[cu] = r
    return kept


def _merge_dupe(keep: dict, other: dict):
    """Prefer confirmed dates / a real prize / native source over aggregator."""
    if keep.get("date_confidence") != "confirmed" and other.get("date_confidence") == "confirmed":
        keep["start_utc"] = other.get("start_utc")
        keep["end_utc"] = other.get("end_utc")
        keep["date_confidence"] = "confirmed"
    if not keep.get("prize") and other.get("prize"):
        keep["prize"] = other["prize"]
    if not keep.get("end_utc") and other.get("end_utc"):
        keep["end_utc"] = other["end_utc"]
        keep["start_utc"] = keep.get("start_utc") or other.get("start_utc")
    if not keep.get("note") and other.get("note"):
        keep["note"] = other["note"]


# --------------------------------------------------------------------------- #
#  Spot / open-to-all check on each competition's own page (once per competition)
# --------------------------------------------------------------------------- #
_PAGE_CACHE: dict[str, str] = {}
_HUNTED: set = set()          # record ids whose page the date hunter read this run


def _html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# bump when the page rules change: every live event is then read once more, and
# every remembered removal is reconsidered
PAGE_CHECK_VERSION = 4


def verify_records(records, held: dict, cfg, now: dt.datetime):
    """
    The publishing gate: read each competition's own page ONCE and keep it only if
    it is proven spot/onchain trading open to everyone (classify.judge_event).

    Returns the records to publish and updates `held` — the memory of what was not
    published and why, stored in data.json under "held_back":
      rejected  = proven unwanted; never looked at again (until the rules change)
      unproven  = page unreadable or silent; checked again on the next scan
    """
    th = cfg.get("thresholds", {})
    budget = int(th.get("deriv_check_cap", 60))
    skip = [h.lower() for h in (th.get("deriv_check_skip_hosts") or [])]
    trusted = th.get("spot_trusted_url_parts") or []
    delay = float(th.get("detail_fetch_delay_sec", 0.6))
    out = []

    for r in records:
        post = r.pop("post_text", None)
        if r.get("spot_check") == "ok" and r.get("page_check_v") == PAGE_CHECK_VERSION:
            out.append(r)
            continue
        url = r.get("official_link") or ""
        host = fetchers.host_of(url)
        text = ""
        if r.get("type") == "mixed":
            verdict, reason = "rejected", "mixes spot with futures"
        elif any(t in url for t in trusted):
            verdict, reason = "ok", "onchain swap event (OKX Boost)"
        else:
            if url.startswith("http") and not any(host == h or host.endswith("." + h) for h in skip):
                html = _PAGE_CACHE.get(url)
                if html is None and budget > 0:
                    budget -= 1
                    binance = fetchers.fetch_binance_article(url, cfg)
                    html = (("<html><body><article>" + _html_escape(binance[0]) + "</article></body></html>")
                            if binance else fetchers.fetch_detail_fast(url, cfg))
                    time.sleep(delay)
                text = parsers.article_text(html) if html else ""
            if len(text) < 300:
                text = ""
            # the Telegram post describes the event too, and may be all there is
            if post or "Telegram" in (r.get("source") or ""):
                text = f"{post or r.get('name', '')}\n{text}"
            if text:
                verdict, reason = classify.judge_event(r.get("name", ""), text, cfg)
            else:
                # the title alone can still prove an event unwanted, never wanted
                verdict, reason = "unproven", "event page could not be read"
        if verdict == "ok":
            r["spot_check"] = "ok"
            r["spot_evidence"] = reason
            r["page_check_v"] = PAGE_CHECK_VERSION
            r["futures_track"] = False
            for k in ("deriv_check", "deriv_checked_utc", "deriv_evidence"):
                r.pop(k, None)
            held.pop(r["id"], None)
            out.append(r)
        else:
            held[r["id"]] = {"id": r["id"], "name": r.get("name"), "venue": r.get("venue"),
                             "official_link": url, "verdict": verdict, "reason": reason,
                             "source": r.get("source"),
                             "v": PAGE_CHECK_VERSION, "last_seen_utc": iso(now)}
            print(f"[verify] {verdict}: {r.get('venue')} | {(r.get('name') or '')[:70]} | {reason}")
    return out


def load_held(prev_data: dict, cfg, now: dt.datetime) -> dict:
    """The remembered removals, minus ones no source has listed for a long time."""
    keep = dt.timedelta(days=cfg.get("thresholds", {}).get("held_back_keep_days", 60))
    return {h["id"]: h for h in prev_data.get("held_back") or []
            if h.get("id") and now - (_parse_iso(h.get("last_seen_utc")) or now) <= keep
            and not classify.blocked_reason(h.get("venue"), h.get("official_link"), cfg)}


def new_leads(held: dict, known_ids: set) -> list:
    """
    Events only the cross-check calendar knows about and whose own page could not
    prove them. They are not published; each is mentioned once so nothing is missed
    silently.
    """
    return [h for h in held.values()
            if h.get("verdict") == "unproven" and h["id"] not in known_ids
            and "cross-check" in (h.get("source") or "")]


def drop_rejected(records, held: dict, now: dt.datetime):
    """Remove events already proven unwanted, before spending any page fetch on them."""
    out = []
    for r in records:
        h = held.get(r["id"])
        if h and h.get("verdict") == "rejected" and h.get("v") == PAGE_CHECK_VERSION:
            h["last_seen_utc"] = iso(now)
            continue
        out.append(r)
    return out


# --------------------------------------------------------------------------- #
#  Mode-A free date extraction from detail pages (NEW items only, capped)
# --------------------------------------------------------------------------- #
def hunt_dates(records, cfg, only_old_parser=False):
    """
    Open detail pages and regex-extract competition dates (fast HTTP only, capped).
    Runs EVERY scan for any record whose dates aren't confirmed — not just new ones —
    so a wrong first guess (e.g. article publish dates mistaken for the period)
    self-corrects on the next scan instead of sticking forever.
    """
    cap = int(cfg.get("thresholds", {}).get("detail_fetch_cap", 40))
    delay = float(cfg.get("thresholds", {}).get("detail_fetch_delay_sec", 1.5))
    social = [h.lower() for h in (cfg.get("thresholds", {}).get("date_hunt_skip_hosts") or [])]
    budget = cap
    # date-less records first — they gain the most from a fetch
    ordered = sorted(records, key=lambda r: 0 if not r.get("end_utc") else 1)
    for r in ordered:
        if budget <= 0:
            break
        if r.get("tier") == "avoid":
            continue
        # second pass after the merge: retained records the first pass never saw —
        # ones whose dates came from an older parser (a wrong future end would
        # keep them until it passes) or that still have no end date at all
        # (Binance Alpha DGrid: ended, no longer listed, stuck as "dates TBD")
        if only_old_parser:
            if r.get("id") in _HUNTED:
                continue
            if r.get("dates_v", 1) >= parsers.DATE_PARSER_VERSION and r.get("end_utc"):
                continue
        _HUNTED.add(r.get("id"))
        # confirmed dates are trusted — but only if a CURRENT parser produced them.
        # Older versions guessed missing years from today and read prize-payout
        # windows as the period (Trust Wallet's 2025 PancakeSwap comp sat on the
        # dashboard as "confirmed, ends April 2027"); those get re-read once.
        if (r.get("date_confidence") == "confirmed" and r.get("end_utc")
                and (r.get("dates_v", 1) >= parsers.DATE_PARSER_VERSION or r.get("note"))):
            continue
        # A social-media link is the sponsor's profile, not the event page — its
        # dates are tweet dates. Bybit's ELSA Token Splash linked to x.com/HeyElsaAI
        # and showed "ends 20 Jan 2027" from old tweets, 2.5 months after Bybit
        # last listed it. Never read dates there; drop any an old parser took from it.
        host = fetchers.host_of(r.get("official_link", ""))
        if any(host == h or host.endswith("." + h) for h in social):
            if r.get("dates_v", 1) < parsers.DATE_PARSER_VERSION and not r.get("note"):
                r["start_utc"] = r["end_utc"] = None
                r["date_confidence"] = "unverified"
                r["dates_v"] = parsers.DATE_PARSER_VERSION
            continue
        link = r.get("official_link", "")
        budget -= 1
        time.sleep(delay)
        # Binance pages are CAPTCHA-walled; its public article API is not
        binance = fetchers.fetch_binance_article(link, cfg)
        if binance:
            text, anchor = binance
            html = "<html><body><article>" + _html_escape(text) + "</article></body></html>"
        else:
            html = fetchers.fetch_detail_fast(link, cfg)  # fast HTTP-only
            if not html:
                continue
            text = parsers._text(html) if "<" in html else html
            # the page's own publish date decides the year of year-less dates
            anchor = parsers.page_published(html)
        _PAGE_CACHE[link] = html   # reused by the futures check
        s, e, conf = parsers.extract_dates(text, anchor=anchor)
        r["dates_v"] = parsers.DATE_PARSER_VERSION
        if e:
            r["start_utc"] = s or r.get("start_utc")
            r["end_utc"] = e
            r["date_confidence"] = conf
            r["rounds"] = parsers.extract_rounds(text, r["start_utc"], e)
        elif s and not r.get("start_utc"):
            r["start_utc"] = s
    return records


# --------------------------------------------------------------------------- #
#  Merge with previous data.json — protect Mode-B enrichment + retention
# --------------------------------------------------------------------------- #
def _already_aged_out(r: dict, p: dict | None, seen: dict) -> bool:
    """
    A finished card that was already shown and removed. OKX keeps finished events on
    its page for weeks without an end date; after the 7-day retention removed one, the
    next scan re-added it as "ended just now", again and again (Market Spotlight ended
    27 Nov and still showed "ended 21 Dec").
    """
    if not r.get("claim_phase") or r.get("end_utc") or r["id"] not in seen:
        return False
    if p is None:
        return True
    # re-added by the old code: first seen already finished, long after the real first time
    first, orig = _parse_iso(p.get("first_seen_utc")), _parse_iso(seen[r["id"]])
    return bool(first and orig and p.get("first_seen_utc") == p.get("end_utc")
                and first - orig > dt.timedelta(days=1))


def merge_and_retain(fresh: list, prev_data: dict, cfg: dict, now: dt.datetime,
                     seen: dict | None = None):
    th = cfg.get("thresholds", {})
    retention = dt.timedelta(days=th.get("retention_days", 7))
    absent_drop = dt.timedelta(days=th.get("absent_drop_days", 7))
    now_iso = iso(now)

    prev = {c["id"]: c for c in prev_data.get("competitions", []) if c.get("id")}
    fresh_by_id = {}
    for r in fresh:
        r["last_seen_utc"] = now_iso
        p = prev.get(r["id"])
        if _already_aged_out(r, p, seen or {}):
            prev.pop(r["id"], None)
            continue
        # A card the venue shows as finished (OKX "Claimable in" / "Claim ongoing")
        # but without its end date: it ended no later than the first scan that
        # saw it finished. Keep that moment fixed across scans — otherwise "end =
        # now" would renew every scan and the card would never age out.
        if r.get("claim_phase") and not r.get("end_utc"):
            pe = _parse_iso(p.get("end_utc")) if p else None
            r["end_utc"] = p["end_utc"] if (pe and pe <= now) else now_iso
            r["date_confidence"] = "unverified"
        if p:
            # carry the earliest first_seen
            r["first_seen_utc"] = p.get("first_seen_utc", r["first_seen_utc"])
            # PROTECT Mode-B enrichment: keep note + confirmed dates from previous
            if p.get("note"):
                r["note"] = p["note"]
            # (only dates from the current parser or a smart scan — older parser
            # versions produced confident-looking wrong years)
            if (p.get("date_confidence") == "confirmed" and r.get("date_confidence") != "confirmed"
                    and (p.get("dates_v", 1) >= parsers.DATE_PARSER_VERSION or p.get("note"))):
                r["start_utc"] = p.get("start_utc")
                r["end_utc"] = p.get("end_utc")
                r["date_confidence"] = "confirmed"
            if p.get("smart_verdict"):
                r["smart_verdict"] = p["smart_verdict"]
            # page not readable this time: keep the known rounds of the same period
            if not r.get("rounds") and p.get("rounds") and p.get("end_utc") == r.get("end_utc"):
                r["rounds"] = p["rounds"]
            # the page check runs once per competition — keep its verdict
            for k in ("spot_check", "spot_evidence", "page_check_v"):
                if p.get(k) is not None:
                    r[k] = p[k]
        fresh_by_id[r["id"]] = r

    # retain previous items that dropped off this scan but shouldn't disappear yet
    for pid, p in prev.items():
        if pid in fresh_by_id:
            continue
        if classify.blocked_reason(p.get("venue"), p.get("official_link"), cfg):
            continue
        if _already_aged_out(dict(p, end_utc=None), p, seen or {}):
            continue                       # its source may be unreadable right now
        end = _parse_iso(p.get("end_utc"))
        last_seen = _parse_iso(p.get("last_seen_utc")) or _parse_iso(p.get("first_seen_utc")) or now
        keep = False
        if end and end > now:
            keep = True                                  # still live
        elif end and (now - end) <= retention:
            keep = True                                  # recently ended, grey card
        elif not end and (now - last_seen) <= absent_drop:
            keep = True                                  # unknown-date, seen recently
        if keep:
            # re-screen with the CURRENT filter: previously stored noise (e.g. World Cup
            # promos saved before a filter tightening) gets purged instead of lingering
            v = classify.classify_item(p.get("name", ""), "", cfg,
                                       link=p.get("official_link") or "")
            # Only the name is stored, not the full text, so "no include keyword"
            # proves nothing here: OKX X Launch cards ("Saturn X Launch") vanished
            # whenever OKX failed to load for one scan. Real exclusions still apply.
            if v["keep"] or v["reason"].startswith("no include keyword"):
                fresh_by_id[pid] = p

    return retention_filter(list(fresh_by_id.values()), cfg, now)


def retention_filter(records, cfg, now: dt.datetime):
    """
    Drop ended-beyond-retention, stale archive entries (started long ago, no end),
    and anything a smart scan verdicted as not-a-competition.
    """
    th = cfg.get("thresholds", {})
    retention = dt.timedelta(days=th.get("retention_days", 7))
    stale_start = dt.timedelta(days=th.get("stale_start_days", 45))
    absent_drop = dt.timedelta(days=th.get("absent_drop_days", 7))
    tbd_max = dt.timedelta(days=th.get("tbd_max_age_days", 30))
    out = []
    for c in records:
        # no end date and the sources stopped listing it — e.g. a record whose
        # fake end date was just cleared (Bybit ELSA, last listed 10 Aug)
        if not c.get("end_utc"):
            seen = _parse_iso(c.get("last_seen_utc")) or _parse_iso(c.get("first_seen_utc"))
            if seen and (now - seen) > absent_drop:
                continue
            # Safety net: still listed, but a month after it was posted nobody has
            # found an end date. Competitions run 1-4 weeks; an archive page that a
            # venue keeps listing would otherwise sit as "dates TBD" indefinitely.
            posted = _parse_iso(c.get("published_utc")) or _parse_iso(c.get("first_seen_utc"))
            if posted and (now - posted) > tbd_max:
                continue
        if c.get("smart_verdict") == "exclude":
            continue
        end = _parse_iso(c.get("end_utc"))
        if end and (now - end) > retention:
            continue
        if not end:
            start = _parse_iso(c.get("start_utc"))
            if start and (now - start) > stale_start:
                continue  # e.g. KuCoin Web3 archive events from months ago with no end date
        out.append(c)
    return out


def _parse_iso(s):
    if not s:
        return None
    try:
        d = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
#  Decorate records with live fields for dashboard/telegram
# --------------------------------------------------------------------------- #
def decorate(records, cfg, now: dt.datetime):
    soon = cfg.get("thresholds", {}).get("ending_soon_hours", 24)
    for c in records:
        c["payout"], c["payout_note"] = classify.payout_evidence(c.get("venue"), cfg)
        end = _parse_iso(c.get("end_utc"))
        if end:
            hl = (end - now).total_seconds() / 3600.0
            c["hours_left"] = round(hl, 2)
            c["ended"] = hl <= 0
            c["ends_soon"] = 0 < hl <= soon
        else:
            c["hours_left"] = None
            c["ended"] = False
            c["ends_soon"] = False
    return records


# --------------------------------------------------------------------------- #
#  MODE A
# --------------------------------------------------------------------------- #
def run_once(cfg, sources, out_dir, dry_run=False):
    now = now_utc()
    now_iso = iso(now)
    data_path = os.path.join(out_dir, "data.json")
    seen_path = os.path.join(out_dir, "seen.json")
    datajs_path = os.path.join(out_dir, "comp-data.js")  # dashboard reads this; index.html is static

    # Refuse to publish with a broken filter: every known futures leak must still be
    # dropped and every known-good spot comp still kept. A failure raises, main()
    # sends the crash alert, and the workflow skips the commit — the dashboard keeps
    # its last good data instead of filling with futures comps.
    guard.assert_filter_ok(cfg)

    prev_data = load_json(data_path, {})
    seen = load_json(seen_path, {})
    first_ever = len(seen) == 0

    all_records, health = [], []
    for src in sources:
        recs, h = scan_source(src, cfg, now_iso)
        all_records.extend(recs)
        health.append(h)
        print(f"[scan] {h['source']:<28} {h['status']:<8} kept={h.get('kept',0)} "
              f"raw={h.get('seen_raw',0)} newest={h.get('newest_item_date')}")

    all_records = dedup(all_records)
    held = load_held(prev_data, cfg, now)
    held_before = set(held)
    all_records = drop_rejected(all_records, held, now)

    # free date hunting (every scan, for anything without confirmed dates)
    all_records = hunt_dates(all_records, cfg)

    # merge with previous (protect Mode B) + retention
    merged = merge_and_retain(all_records, prev_data, cfg, now, seen)
    # dedup AGAIN post-merge: a retained old record (different id/url) can duplicate
    # a fresh one — e.g. the aggregator's short title vs the venue's full title.
    merged = dedup(merged)
    merged = hunt_dates(merged, cfg, only_old_parser=True)
    # re-apply retention: re-read dates can reveal a competition ended long ago
    merged = retention_filter(merged, cfg, now)

    # publish only what is proven spot and open to everyone
    merged = verify_records(merged, held, cfg, now)
    leads = new_leads(held, held_before)
    for h in leads:
        print(f"[lead] not confirmed: {h.get('venue')} | {h.get('name')} | {h.get('official_link')}")

    # is_new via seen memory
    new_ids = []
    for c in merged:
        if c["id"] not in seen:
            c["is_new"] = True
            new_ids.append(c["id"])
            seen[c["id"]] = now_iso
        else:
            c["is_new"] = False

    merged = decorate(merged, cfg, now)
    merged.sort(key=lambda c: (c.get("hours_left") is None, c.get("hours_left") if c.get("hours_left") is not None else 1e9))

    data = {
        "generated_utc": now_iso,
        "last_mode": "A",
        "timezone": cfg.get("timezone", "Asia/Karachi"),
        "smart_configured": smart.is_configured(),
        "competitions": merged,
        "held_back": sorted(held.values(), key=lambda h: h.get("last_seen_utc") or "", reverse=True),
        "source_health": health,
    }

    if dry_run:
        write_json(data_path, data)
        write_text(datajs_path, render.data_js(data, cfg))
        print(f"\n[dry-run] wrote {data_path} and {datajs_path} ({len(merged)} comps). "
              f"seen.json NOT updated, no alerts sent.")
        return data

    # prune old seen entries
    seen = prune_seen(seen, cfg, now)
    write_json(seen_path, seen)
    write_json(data_path, data)
    write_text(datajs_path, render.data_js(data, cfg))

    # Telegram — suppress the flood on the very first run
    notify.send_scan_alert(data, cfg, new_ids, suppress_new=first_ever,
                           prev_health=prev_data.get("source_health"), leads=leads)
    print(f"\n[scan] done: {len(merged)} competitions, {len(new_ids)} new"
          f"{' (first run — alert suppressed)' if first_ever else ''}.")
    return data


def prune_seen(seen: dict, cfg, now: dt.datetime):
    days = cfg.get("thresholds", {}).get("seen_prune_days", 180)
    cutoff = now - dt.timedelta(days=days)
    out = {}
    for k, v in seen.items():
        d = _parse_iso(v)
        if d is None or d >= cutoff:
            out[k] = v
    return out


# --------------------------------------------------------------------------- #
#  MODE B
# --------------------------------------------------------------------------- #
def run_smart_mode(cfg, model_key, out_dir):
    now = now_utc()
    data_path = os.path.join(out_dir, "data.json")
    datajs_path = os.path.join(out_dir, "comp-data.js")
    data = load_json(data_path, None)
    if not data:
        print("[smart] no data.json found — run a Mode-A scan first.")
        return None

    data, summary, n = smart.run_smart(data, cfg, model_key)
    # smart "exclude" verdicts remove the item immediately
    data["competitions"] = [c for c in data.get("competitions", [])
                            if c.get("smart_verdict") != "exclude"]
    data["competitions"] = decorate(data.get("competitions", []), cfg, now)
    data["generated_utc"] = iso(now)
    write_json(data_path, data)
    write_text(datajs_path, render.data_js(data, cfg))
    print(f"[smart] {summary}")
    if smart.is_configured():
        url = (cfg.get("dashboard_url") or "").strip()
        tail = f"\n📊 {url}" if url.startswith("http") else ""
        notify.send_text(f"🧠 Smart scan complete — {summary}. Dashboard updated.{tail}")
    return data


# --------------------------------------------------------------------------- #
#  --test-sources
# --------------------------------------------------------------------------- #
def test_sources(cfg, sources):
    now_iso = iso(now_utc())
    print(f"\n{'SOURCE':<30}{'STATUS':<10}{'KEPT':<6}{'RAW':<6}{'NEWEST ITEM':<22}ERROR")
    print("-" * 100)
    rows = []
    for src in sources:
        recs, h = scan_source(src, cfg, now_iso)
        rows.append(h)
        err = (h.get("error") or "")[:40]
        print(f"{h['source']:<30}{h['status']:<10}{h.get('kept',0):<6}"
              f"{h.get('seen_raw',0):<6}{str(h.get('newest_item_date'))[:19]:<22}{err}")
    ok = sum(1 for r in rows if r["status"] == "ok")
    stale = sum(1 for r in rows if r["status"] == "stale")
    bad = sum(1 for r in rows if r["status"] in ("blocked", "failed", "empty"))
    print("-" * 100)
    print(f"summary: {ok} ok, {stale} stale, {bad} blocked/failed/empty, of {len(rows)} sources")
    return rows


# --------------------------------------------------------------------------- #
#  main
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="Crypto Spot Competition Tracker")
    ap.add_argument("--once", action="store_true", help="one Mode-A scan (pure code)")
    ap.add_argument("--smart", action="store_true", help="Mode-B enrichment (uses Claude API)")
    ap.add_argument("--model", default="haiku", choices=["haiku", "sonnet"], help="Mode-B model")
    ap.add_argument("--test-sources", action="store_true", help="fetch all sources, print health, write nothing")
    ap.add_argument("--dry-run", action="store_true", help="full Mode-A scan to temp dir; no seen/alerts")
    args = ap.parse_args()

    cfg = load_yaml("config.yaml")
    sources = [s for s in (load_yaml("sources.yaml").get("sources") or [])]
    enabled = [s for s in sources if s.get("enabled", True)]

    try:
        if args.test_sources:
            test_sources(cfg, enabled)
        elif args.smart:
            run_smart_mode(cfg, args.model, HERE)
        elif args.dry_run:
            tmp = os.path.join(tempfile.gettempdir(), "comp_tracker_dryrun")
            os.makedirs(tmp, exist_ok=True)
            # seed with the real data.json so retention/merge behave realistically
            real = os.path.join(HERE, "data.json")
            if os.path.exists(real):
                write_json(os.path.join(tmp, "data.json"), load_json(real, {}))
            run_once(cfg, enabled, tmp, dry_run=True)
        elif args.once:
            run_once(cfg, enabled, HERE, dry_run=False)
        else:
            ap.print_help()
    except Exception as e:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        stage = "smart scan" if args.smart else "auto scan"
        try:
            notify.send_crash_alert(stage, e)
        except Exception:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
