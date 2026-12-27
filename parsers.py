"""
parsers.py — turn raw source payloads into normalized competition records.

Also holds:
  * extract_dates(): pure-code date finder used by Mode A. It only marks dates
    'confirmed' when the source text states a timezone (UTC / UTC+8 / SGT ...),
    because an 8-hour timezone guess on a "ends in 6 hours" alert is worse than
    honestly saying "verify".
  * stable_id(): the permanent per-competition key (cleaned official URL) that
    lets Mode A preserve Mode B enrichment across runs.

No network here. fetchers.py fetches; scanner.py orchestrates.
"""
from __future__ import annotations

import re
import json
import datetime as dt
from urllib.parse import urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

import classify

UTC = dt.timezone.utc

# --------------------------------------------------------------------------- #
#  Stable identity
# --------------------------------------------------------------------------- #
_TRACK_PARAMS = ("utm_", "gclid", "fbclid", "ref", "_cb", "spm", "channel")


def clean_url(url: str) -> str:
    if not url:
        return ""
    try:
        p = urlparse(url.strip())
        host = p.netloc.lower()
        path = p.path.rstrip("/")
        # Binance serves one article under /announcement/{id} and /announcement/detail/{id}
        if host.endswith("binance.com"):
            path = path.replace("/support/announcement/detail/", "/support/announcement/")
        # drop tracking query params, keep meaningful ones
        return urlunparse((p.scheme or "https", host, path, "", "", ""))
    except Exception:
        return url.strip()


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:80]


def stable_id(url: str, venue: str, name: str) -> str:
    cu = clean_url(url)
    if cu and urlparse(cu).path not in ("", "/"):
        return cu
    return f"{slugify(venue)}::{slugify(name)}"


# --------------------------------------------------------------------------- #
#  Date extraction (timezone-aware, confirmed only when TZ stated)
# --------------------------------------------------------------------------- #
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

_NAMED_TZ = {
    "utc": 0, "gmt": 0, "z": 0, "sgt": 8, "hkt": 8, "cst": 8,  # china standard
    "kst": 9, "jst": 9, "ist": 5.5, "cet": 1, "eet": 2,
    "est": -5, "edt": -4, "pst": -8, "pdt": -7,
}

_TZ_OFFSET_RE = re.compile(r"\b(?:utc|gmt)\s*([+-]\s*\d{1,2})(?::?(\d{2}))?", re.I)
_TZ_NAME_RE = re.compile(r"\b(utc|gmt|sgt|hkt|kst|jst|cet|eet|est|edt|pst|pdt)\b", re.I)

# ---- date token patterns -------------------------------------------------
# ISO-ish: 2026-07-28 08:00 | 2026/07/28T08:00
_ISO_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?")
# Numeric US-style: 05/21/2026 (also accepts 21/05/2026 when first number > 12)
_NUM_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")
_MON_PAT = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?"
            r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
# "July 22" — year/time (if any) found by scanning just after; (?!\d) stops "may 2026" -> day 20
_CORE_MDY = re.compile(r"\b" + _MON_PAT + r"\.?\s{0,3}(\d{1,2})(?:st|nd|rd|th)?(?!\d)", re.I)
# "22 July [2026]"
_CORE_DMY = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?(?!\d)\s{0,3}" + _MON_PAT + r"\b\.?", re.I)
_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})")
# "12:00pm", "2 PM", "10:30 a.m." — a bare "2 PM" has no colon, so _TIME_RE
# alone missed it, and the unread "pm" broke the range between two dates
# ("March 12th 12:00pm UTC - March 27th" was never seen as a range)
_TIME12_RE = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s?m\b\.?", re.I)
_YEAR_RE = re.compile(r"\b(20\d{2})\b")

# bump when date parsing changes in a way that makes earlier stored dates
# untrustworthy — records hunted by an older version are re-read once
DATE_PARSER_VERSION = 3


def _find_time(s: str):
    """First time in s as (hh, mm, start, end) on a 24h clock, or None."""
    m12 = _TIME12_RE.search(s)
    m24 = _TIME_RE.search(s)
    if m12 and (not m24 or m12.start() <= m24.start()):
        hh = int(m12.group(1)) % 12 + (12 if m12.group(3).lower() == "p" else 0)
        return hh, int(m12.group(2) or 0), m12.start(), m12.end()
    if m24:
        return int(m24.group(1)), int(m24.group(2)), m24.start(), m24.end()
    return None


_PUB_JSONLD = re.compile(r'"datePublished"\s*:\s*"([^"]+)"')
_PUB_META = re.compile(
    r'<meta[^>]+(?:property|name|itemprop)\s*=\s*"(?:article:published_time|datePublished|'
    r'publish(?:ed)?[_-]?date|date)"[^>]*content\s*=\s*"([^"]+)"', re.I)
_PUB_META_REV = re.compile(
    r'<meta[^>]+content\s*=\s*"([^"]+)"[^>]+(?:property|name|itemprop)\s*=\s*"'
    r'(?:article:published_time|datePublished|publish(?:ed)?[_-]?date)"', re.I)


def page_published(html: str):
    """
    The article's PUBLISH date from its metadata (JSON-LD datePublished or
    article:published_time), as a naive UTC datetime — never the "updated" date.
    Used to give year-less dates the right year: Trust Wallet's 2025 PancakeSwap
    comp says only "March 12th - March 27th", and guessing the year from today
    made it a 2027 competition.
    """
    if not html:
        return None
    for rx in (_PUB_JSONLD, _PUB_META, _PUB_META_REV):
        m = rx.search(html)
        if not m:
            continue
        raw = m.group(1).strip()
        d = None
        try:
            d = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            d = d.astimezone(UTC).replace(tzinfo=None) if d.tzinfo else d
        except ValueError:
            m2 = re.search(_MON_PAT + r"\.?\s+(\d{1,2}),?\s+(20\d{2})", raw, re.I)
            if m2:
                d = _mk(m2.group(3), _MONTHS[m2.group(1)[:3].lower()], m2.group(2), 0, 0)
        # placeholder metadata exists (KuCoin's VAYLA page claims 1792) — a
        # nonsense publish date must not steer the year of real dates
        if d and 2015 <= d.year <= 2035:
            return d
    return None

# ---- context patterns ----------------------------------------------------
# Dates right after these words are ARTICLE metadata, not competition dates.
_META_BACK = re.compile(r"(publish|updated|posted|modified|edited|released)", re.I)
# Words that mark a date as part of the event period.
_PERIOD_HINT = re.compile(
    r"(period|phase|runs?|running|from|start|begin|launch|end|until|till|through|"
    r"between|duration|campaign|event|deadline|clos\w*|expir\w*|live|held)", re.I)
# A lone date preceded by these is an END date.
_END_BACK = re.compile(
    r"(end(?:s|ed|ing)?(?:\s+on)?|until|till|through|deadline|clos(?:es|ing|ed)?|expir\w*)"
    r"[\s:\-–]{0,4}$", re.I)
# Connector between two dates of a range: "– | to | until | and", possibly after a tz.
_GAP_RANGE = re.compile(
    r"^[\s,()]*(?:(?:utc|gmt|sgt|hkt|kst|jst|cet|eet|est|edt|pst|pdt)\b[\s,()]*)?"
    r"(?:[+\-]\s?\d{1,2}(?::?\d{2})?[\s,()]*)?"
    r"(?:(?:to|until|till|through|and)\b|[–—−~→➡>-])[\s,()]*$", re.I)
# Chars allowed between a date core and its own year token (time digits, tz words).
_CLEAN_GAP = re.compile(r"^[\s\d:.,()]*(?:(?:utc|gmt|sgt|hkt|kst|jst|am|pm)\b[\s\d:.,()+\-]*)*$",
                        re.I)


def _detect_offset(text: str):
    """Return (offset_hours, tz_label) if a timezone is stated, else (None, None)."""
    m = _TZ_OFFSET_RE.search(text)
    if m:
        hrs = int(m.group(1).replace(" ", ""))
        mins = int(m.group(2)) if m.group(2) else 0
        lbl = f"UTC{hrs:+d}" + (f":{mins:02d}" if mins else "")
        return hrs + (mins / 60.0) * (1 if hrs >= 0 else -1), lbl
    m = _TZ_NAME_RE.search(text)
    if m:
        name = m.group(1).lower()
        return _NAMED_TZ.get(name, 0), name.upper()
    return None, None


def _mk(y, mo, d, hh, mm):
    try:
        # "Nov 02, 2025, 24:00" = midnight at the END of that day. Rejected as
        # invalid before, so KuCoin's Mario Challenge never got its end date.
        if int(hh or 0) == 24 and int(mm or 0) == 0:
            return dt.datetime(int(y), int(mo), int(d)) + dt.timedelta(days=1)
        return dt.datetime(int(y), int(mo), int(d), int(hh or 0), int(mm or 0))
    except Exception:
        return None


def _mk_infer(y, mo, d, hh, mm, now, had_year):
    """
    Build a datetime; if the year is missing, pick the year closest to `now` —
    which is the page's publish date (+30 days) when known, else today.
    """
    if had_year:
        d0 = _mk(y, mo, d, hh, mm)
        return d0 if d0 and 2020 <= d0.year <= 2035 else None
    best = None
    for yy in (now.year - 1, now.year, now.year + 1):
        d0 = _mk(yy, mo, d, hh, mm)
        if d0 and (best is None
                   or abs((d0 - now).total_seconds()) < abs((best - now).total_seconds())):
            best = d0
    return best


def _scan_tail(text, endpos):
    """
    After a "Month Day" core, look just ahead for a time (10:00) and/or a year (2026)
    that belong to THIS date — i.e. nothing but time digits / tz words in between.
    Returns (year|None, hh, mm, span_end).
    """
    tail = text[endpos:endpos + 34]
    span = endpos
    hh = mm = None
    yr = None
    tm = _find_time(tail)
    if tm and re.fullmatch(r"[\s,(@]*(?:at\s*)?", tail[:tm[2]], re.I):
        hh, mm = tm[0], tm[1]
        span = endpos + tm[3]
    ym = _YEAR_RE.search(tail)
    if ym and _CLEAN_GAP.match(tail[:ym.start()]):
        yr = int(ym.group(1))
        span = max(span, endpos + ym.end())
        if hh is None:  # "28 July 2026 [at] 08:00" — time sits after the year
            after = text[endpos + ym.end():endpos + ym.end() + 16]
            t2 = _find_time(after)
            # the word "at" must be allowed here: "July 30, 2026 at 23:59 UTC"
            # otherwise lost its 23:59 and became midnight, so the competition
            # read as ending a full day early
            if t2 and re.fullmatch(r"[\s,(@]*(?:at\s+)?", after[:t2[2]], re.I):
                hh, mm = t2[0], t2[1]
                span = endpos + ym.end() + t2[3]
    return yr, hh, mm, span


# A time written BEFORE its date: KuCoin's "From 10:00 on October 23, 2026 to
# 10:00 on October 30, 2026 (UTC)". Unread, the "10:00 on" sat between the two
# dates and hid the range, so KuCoin Web3 comps never got an end date and ended
# ones (MemeX, 22 Sep) stayed on the dashboard as "dates TBD".
_TIME_BEFORE = re.compile(
    r"(\d{1,2})(?::(\d{2}))?\s*(?:([ap])\.?\s?m\.?)?\s*(?:on|,)?\s*$", re.I)
# "Oct 16-29, 2026": one month, a day range, then the year
_DAY_RANGE_AFTER = re.compile(r"^\s?[-–]\s?(\d{1,2})(?:st|nd|rd|th)?(?!\d)(?:,?\s*(20\d{2}))?")


_APR_TOKEN = re.compile(r"[($（]\s?APR\b|%\s?APR\b|\bAPR\s?[/)）]")


def _scan_head(text, pos):
    """A time just before a date ("10:00 on October 23") -> (hh, mm, new_pos) or None."""
    head = text[max(0, pos - 16):pos]
    m = _TIME_BEFORE.search(head)
    if not m or (m.group(2) is None and m.group(3) is None):
        return None          # a bare number isn't a time ("Phase 2 October 23")
    hh = int(m.group(1))
    if m.group(3):
        hh = hh % 12 + (12 if m.group(3).lower() == "p" else 0)
    if hh > 23:
        return None
    return hh, int(m.group(2) or 0), pos - (len(head) - m.start())


def _collect_candidates(text, now):
    """Find every date mention with its text span. Returns sorted, de-overlapped list."""
    cands = []

    def add(pos, endpos, y, mo, d, hh, mm, had_year):
        if hh is None:
            before = _scan_head(text, pos)
            if before:
                hh, mm, pos = before
        d0 = _mk_infer(y, mo, d, hh, mm, now, had_year)
        if d0:
            cands.append({"pos": pos, "end": endpos, "dt": d0, "had_year": bool(had_year)})

    # "APR" can be a token (Capricorn: "1st APR Trading Competition" was read as
    # 1 April and stretched the end date to 2 Apr 2027) or a yield ("8% APR").
    apr_not_month = bool(_APR_TOKEN.search(text))

    for m in _ISO_RE.finditer(text):
        y, mo, d, hh, mm = m.groups()
        add(m.start(), m.end(), y, mo, d, hh, mm, True)
    for m in _NUM_RE.finditer(text):
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        mo, d = (a, b) if a <= 12 else (b, a)
        if 1 <= mo <= 12 and 1 <= d <= 31:
            add(m.start(), m.end(), y, mo, d, None, None, True)
    for m in _CORE_MDY.finditer(text):
        if apr_not_month and m.group(1) == "APR":
            continue
        mo = _MONTHS.get(m.group(1)[:3].lower())
        if mo:
            dr = _DAY_RANGE_AFTER.match(text[m.end():m.end() + 14])
            if dr and int(dr.group(1)) > int(m.group(2)):
                # "Oct 16-29, 2026" -> two dates; the gap between them is the "-",
                # which the range check below recognises
                yr = int(dr.group(2)) if dr.group(2) else None
                add(m.start(), m.end(), yr, mo, m.group(2), None, None, yr is not None)
                second = m.end() + dr.start(1)
                add(second, m.end() + dr.end(), yr, mo, dr.group(1), None, None, yr is not None)
                continue
            yr, hh, mm, span = _scan_tail(text, m.end())
            add(m.start(), span, yr, mo, m.group(2), hh, mm, yr is not None)
    for m in _CORE_DMY.finditer(text):
        if apr_not_month and m.group(2) == "APR":
            continue
        mo = _MONTHS.get(m.group(2)[:3].lower())
        # "Phase 2 October 23" / "Round 3 July 10": the month is followed by its
        # own day, so the number in front is a phase/round, not the day
        if mo and re.match(r"\s{0,3}\d{1,2}(?!\d)", text[m.end():m.end() + 5]):
            continue
        if mo:
            yr, hh, mm, span = _scan_tail(text, m.end())
            add(m.start(), span, yr, mo, m.group(1), hh, mm, yr is not None)

    cands.sort(key=lambda c: (c["pos"], -(c["end"] - c["pos"])))
    out, last_end = [], -1
    for c in cands:
        if c["pos"] < last_end:
            continue  # overlaps a date already taken
        out.append(c)
        last_end = c["end"]
    return out


def _repair_year_span(start, end, pool):
    """
    Fix ranges that cross New Year.

    "December 28 - January 5, 2026" gives December no year of its own, so it is
    guessed as the year nearest today; sorting then yields 5 Jan -> 28 Dec, an
    11-month span that reads as a live competition for the rest of the year.
    When a span is implausibly long and one end had no stated year, shift that
    end by a year and keep the result only if it becomes a sane, short period.
    """
    if not start or not end:
        return start, end
    if (end - start).days <= 180:
        return start, end

    def had_year(d):
        return any(c.get("had_year") for c in pool if c["dt"] == d)

    best = None
    if not had_year(end):                      # "…- January 5" was the guess
        try:
            cand_end = end.replace(year=end.year - 1)
            if 0 < (start - cand_end).days <= 180:
                best = (cand_end, start)       # the pair swaps roles
        except ValueError:
            pass
    if best is None and not had_year(start):   # "December 28 -…" was the guess
        try:
            cand_start = start.replace(year=start.year + 1)
            if 0 < (cand_start - end).days <= 180:
                best = (end, cand_start)
        except ValueError:
            pass
    return best if best else (start, end)


# Dates that describe when PRIZES are paid, not when the competition runs:
# "Distribution Timeline: within 2 weeks after the campaign ends (March 28th -
# April 10th)". Taking that window as the period kept ended comps alive.
_PAYOUT_BACK = re.compile(
    r"(distribut\w*|pay-?outs?|paid out|rewards? (?:will be )?(?:sent|paid|credited|issued|"
    r"distributed|delivered)|claim(?:ing)? (?:period|window)|airdrop(?:ped)? (?:on|by|within)|"
    r"within \d+ (?:working |business )?(?:days|weeks) after)", re.I)


def extract_dates(text: str, anchor: "dt.datetime | None" = None):
    """
    Competition start/end extraction — context-aware.

    Rules (learned from real failures like Trust Wallet's Ondo comp, where
    'Published on: Jul 10 / Updated on: Jul 17' was mistaken for the period):
      * dates right after publish/update words are article METADATA -> ignored;
      * ranged pairs ("July 10 10:00 UTC – July 22", "Jul 17 - Jul 29") are the
        strongest signal; multi-phase events use earliest start -> latest end;
      * a lone date after "ends/ended on/until/deadline" is an END date;
      * year-less dates ("Jul 17") get the year closest to the page's publish
        date (`anchor`) when known, else closest to today;
      * prize-payout windows ("Distribution Timeline: March 28th - April 10th")
        are not the competition period;
      * numeric 05/21/2026 dates are understood;
      * confidence is 'confirmed' ONLY if the page states a timezone AND an end
        date was found AND its year is certain (stated, or anchored to the
        publish date) — a guessed year is never "confirmed".
    Returns (start_utc_iso|None, end_utc_iso|None, confidence).
    """
    if not text:
        return None, None, "unverified"
    text = re.sub(r"\s+", " ", text)[:8000]
    today = dt.datetime.now(UTC).replace(tzinfo=None)
    ref = (anchor + dt.timedelta(days=30)) if anchor else today
    offset, _label = _detect_offset(text)
    cands = _collect_candidates(text, ref)
    if not cands:
        return None, None, "unverified"

    # classify each date by its surrounding words
    for c in cands:
        back = text[max(0, c["pos"] - 40):c["pos"]]
        fwd = text[c["end"]:c["end"] + 12]
        c["meta"] = bool(_META_BACK.search(back[-32:])) and not _PERIOD_HINT.search(back[-22:])
        c["endh"] = bool(_END_BACK.search(back))
        c["period"] = bool(_PERIOD_HINT.search(back) or _PERIOD_HINT.search(fwd))
        c["payout"] = bool(_PAYOUT_BACK.search(text[max(0, c["pos"] - 90):c["pos"]]))
        c["ranged"] = False
    for i in range(len(cands) - 1):
        gap = text[cands[i]["end"]:cands[i + 1]["pos"]]
        if len(gap) <= 32 and _GAP_RANGE.match(gap):
            cands[i]["ranged"] = cands[i + 1]["ranged"] = True
            # the second date of a payout range inherits the payout flag
            if cands[i]["payout"]:
                cands[i + 1]["payout"] = True

    # keep plausible, non-metadata dates. The lower bound is deliberately WIDE
    # (420d): old stated dates must stay readable so long-ended archive events
    # get a past end_utc and retention removes them — a tight bound made them
    # resurrect forever as "dates TBD" zombies. With a publish date the window
    # sits around THAT date, so a 2025 post still yields its (past) 2025 dates.
    base = anchor if anchor else today
    lo, hi = base - dt.timedelta(days=420), base + dt.timedelta(days=400)
    # a range with a stated year is certain however old it is ("Oct 27, 2025 -
    # Nov 02, 2025"): it must stay readable so the event is seen as ended
    usable = [c for c in cands if not c["meta"] and c["dt"] <= hi
              and (c["dt"] >= lo or (c["ranged"] and c["had_year"]))]
    if not usable:
        return None, None, "unverified"
    # prize-payout windows only count when nothing else gives the period
    period_dates = [c for c in usable if not c["payout"]]
    if period_dates:
        usable = period_dates

    # strongest evidence first: ranges > hinted singles > anything left
    ranged = [c for c in usable if c["ranged"]]
    hinted = [c for c in usable if c["period"] or c["endh"]]
    pool = ranged or hinted or usable

    dts = sorted({c["dt"] for c in pool})
    if len(dts) >= 2:
        start, end = dts[0], dts[-1]
        start, end = _repair_year_span(start, end, pool)
    else:
        only = dts[0]
        if any(c["endh"] for c in pool if c["dt"] == only):
            start, end = None, only
        else:
            start, end = only, None

    def to_utc(naive):
        if naive is None:
            return None
        off = offset if offset is not None else 0.0
        as_utc = naive - dt.timedelta(hours=off)
        return as_utc.replace(tzinfo=UTC).replace(microsecond=0).isoformat()

    year_certain = anchor is not None or any(
        c.get("had_year") for c in pool if c["dt"] == end)
    conf = ("confirmed" if (offset is not None and end is not None and year_certain)
            else "unverified")
    return to_utc(start), to_utc(end), conf


# --------------------------------------------------------------------------- #
#  HTML helpers
# --------------------------------------------------------------------------- #
def _soup(html: str) -> BeautifulSoup:
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def _text(html: str) -> str:
    return _soup(html).get_text(" ", strip=True)


# Class/id TOKENS that mark page chrome. Matched per token, not as a substring of
# the whole class string — Tailwind classes like "[&_img]:inline-block" contain
# fragments of everything, and substring matching threw away KuCoin's article body.
_CHROME_TOKEN = re.compile(
    r"(?:^|[-_])(related|recommend(?:ed|ation)?s?|sidebar|breadcrumbs?|menu|navbar|"
    r"footer|header|share|social|cookie|banner|popular|latest)(?:$|[-_])", re.I)


def article_text(html: str) -> str:
    """
    The competition's own text, without the site menu, related-article lists and
    footer. Bitget pages list "Coin-M Futures Trading Challenge" in their related
    links on every article, so reading the whole page would make clean spot comps
    look like futures events.
    """
    soup = _soup(html)
    for t in soup(["script", "style", "noscript", "nav", "header", "footer", "aside",
                   "form", "svg"]):
        t.decompose()
    total = len(soup.get_text(" ", strip=True)) or 1
    for el in list(soup.find_all(True)):
        if el.attrs is None or el.parent is None:
            continue
        toks = list(el.get("class") or []) + ([el.get("id")] if el.get("id") else [])
        # never discard the block that holds most of the page — that IS the article
        if any(_CHROME_TOKEN.search(t) for t in toks) and \
                len(el.get_text(" ", strip=True)) < 0.6 * total:
            el.decompose()
    # Related-article lists carry hashed class names (Bitget), so catch them by
    # shape instead: a block that is almost all link text is a list of other pages,
    # not the rules of this competition.
    for el in list(soup.find_all(["div", "ul", "ol", "section"])):
        if el.attrs is None or el.parent is None:
            continue
        text = el.get_text(" ", strip=True)
        if len(text) < 80 or len(text) > 0.6 * total:
            continue
        linked = sum(len(a.get_text(" ", strip=True)) for a in el.find_all("a"))
        if linked > 0.7 * len(text):
            el.decompose()
    for sel in ("article", "[class*=article-content]", "[class*=ArticleContent]", "main"):
        el = soup.select_one(sel)
        if el:
            t = el.get_text(" ", strip=True)
            if len(t) > 300:
                return t
    return soup.get_text(" ", strip=True)


def _anchor_candidates(html, base_url, href_needles, cfg, min_len=15):
    """Generic: every <a> whose href contains any needle and whose text looks like a title."""
    soup = _soup(html)
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if not any(n in href for n in href_needles):
            continue
        title = a.get_text(" ", strip=True)
        if len(title) < min_len:
            continue
        url = urljoin(base_url, href)
        key = (clean_url(url), title)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": title, "url": url, "body": title, "prize": None,
                    "published_utc": _anchor_published(a, title)})
    return out


# Listing rows print the post date next to the title ("… 2026-07-20 12:00").
# Capturing it is what makes the per-source staleness check work at all — without
# it newest_item_date stays None and a silently-dead source never reports "stale".
_LIST_DATE_RE = re.compile(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b")


def _anchor_published(a, title):
    """
    Find the post date that belongs to THIS row. Listings are often one flat
    container holding every article, so climbing to a "small enough" parent
    fails — instead locate the title inside the container text and read the
    first date in the short window right after it.
    """
    scope = a
    for _ in range(4):
        text = re.sub(r"\s+", " ", scope.get_text(" ", strip=True))
        if len(text) > len(title) + 4:
            idx = text.find(title[:60])
            window = text[idx + len(title[:60]): idx + len(title[:60]) + 70] if idx >= 0 else text
            m = _LIST_DATE_RE.search(window) or (_LIST_DATE_RE.search(text) if idx < 0 else None)
            if m:
                d0 = _mk(m.group(1), m.group(2), m.group(3), 0, 0)
                if d0 and 2020 <= d0.year <= 2035:
                    return d0.replace(tzinfo=UTC).isoformat()
        parent = scope.find_parent(["div", "li", "article", "tr"])
        if parent is None:
            break
        scope = parent
    return None


_PRIZE_RE = re.compile(
    r"(\$?\s?[\d][\d,\.]*\s?(?:k|m)?\s?(?:usdt|usdc|usd|bnb|eth|btc|sol|dollars?)\b|\$\s?[\d][\d,\.]*\s?(?:k|m)?)",
    re.I)

# Fallback: big number + arbitrary UPPERCASE token symbol ("200,000 AUC",
# "5,000,000 KITE", "100,000 $ZAMA"). Requires a comma or 4+ digits so tiny
# figures ("3-in-1", "24 JUL") don't match, and excludes month/word noise.
_PRIZE_TOKEN_RE = re.compile(r"\b(\d{1,3}(?:,\d{3})+|\d{4,})\s?\$?([A-Z][A-Z0-9]{1,7})\b")
_PRIZE_TOKEN_STOP = {"JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT",
                     "NOV", "DEC", "UTC", "GMT", "SGT", "HKT", "KST", "JST", "PKT", "AM",
                     "PM", "APR", "USD", "IN", "TO", "OF", "THE", "AND", "FOR", "WIN"}


# "Nov 19, 2026 Trade ..." — a post date in front of a title is not a prize
_LEAD_DATE = re.compile(r"^\s*[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+20\d\d\s+")


def _guess_prize(text: str):
    m = _PRIZE_RE.search(text or "")
    if m:
        return m.group(0).strip()
    for tm in _PRIZE_TOKEN_RE.finditer(text or ""):
        if tm.group(2) not in _PRIZE_TOKEN_STOP:
            return (tm.group(1) + " " + tm.group(2)).strip()
    return None


# --------------------------------------------------------------------------- #
#  Per-source extractors  ->  list of candidate dicts
#  candidate = {name, url, body, prize, published_utc, [start_utc,end_utc,date_confidence], [venue]}
# --------------------------------------------------------------------------- #
def _iso_from_ms(ms):
    try:
        return dt.datetime.fromtimestamp(int(ms) / 1000, UTC).replace(microsecond=0).isoformat()
    except Exception:
        return None


def _iso_from_any(ts):
    """Accept ms epoch, second epoch, or a naive datetime string (assumed UTC)."""
    if ts is None or ts == "":
        return None
    if isinstance(ts, (int, float)) or (isinstance(ts, str) and ts.isdigit()):
        n = int(ts)
        if n > 1e12:            # milliseconds
            return _iso_from_ms(n)
        if n > 1e9:             # seconds
            return dt.datetime.fromtimestamp(n, UTC).replace(microsecond=0).isoformat()
        return None
    if isinstance(ts, str):
        try:
            d = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=UTC)
            return d.astimezone(UTC).replace(microsecond=0).isoformat()
        except Exception:
            return None
    return None


def _binance_family(low_title: str):
    """(venue, forced type, structure) of a Binance event from its lowercase title."""
    if "alpha" in low_title:
        return ("Binance Alpha", None,
                "Binance Alpha platform — early-token volume competition")
    if "wallet" in low_title or "on-chain" in low_title or "onchain" in low_title:
        return "Binance Wallet", "onchain", "Binance Web3 Wallet onchain campaign"
    return "Binance", None, None


def _extract_binance(payload, source, cfg):
    out = []
    try:
        data = json.loads(payload)
    except Exception:
        # payload may be page-wrapped JSON from Playwright fallback
        m = re.search(r"\{.*\}", payload or "", re.S)
        if not m:
            return out
        data = json.loads(m.group(0))
    cats = (((data or {}).get("data") or {}).get("catalogs")) or []
    arts = []
    for c in cats:
        arts.extend(c.get("articles") or [])
    if not arts:
        arts = (((data or {}).get("data") or {}).get("articles")) or []
    for a in arts:
        code = a.get("code") or a.get("id")
        url = f"https://www.binance.com/en/support/announcement/{code}" if code else "https://www.binance.com/en/support/announcement"
        title = (a.get("title") or "").strip()
        low = title.lower()

        # Binance catalog 93 mixes three different products under one venue name.
        # Split them so the dashboard's venue grouping/filter tells them apart:
        #  - Alpha  : early-token trading inside the app (Alpha pairs, not normal spot)
        #  - Wallet : Binance Web3 Wallet onchain campaigns
        #  - Binance: ordinary CEX spot tournaments
        venue, forced_type, structure = _binance_family(low)

        cand = {
            "name": title,
            "url": url,
            "body": title,
            "prize": _guess_prize(title),
            "published_utc": _iso_from_ms(a.get("releaseDate")),
            "venue": venue,
        }
        if forced_type:
            cand["force_type"] = forced_type
        if structure:
            cand["structure"] = structure
        out.append(cand)
    return out


def _extract_bybit(payload, source, cfg):
    out = []
    try:
        data = json.loads(payload)
    except Exception:
        m = re.search(r"\{.*\}", payload or "", re.S)
        data = json.loads(m.group(0)) if m else {}
    lst = (((data or {}).get("result") or {}).get("list")) or []
    for a in lst:
        title = (a.get("title") or "").strip()
        start = _iso_from_ms(a.get("startDateTimestamp"))
        end = _iso_from_ms(a.get("endDateTimestamp"))
        cand = {
            "name": title,
            "url": a.get("url", ""),
            "body": f"{title}. {a.get('description', '')} [{a.get('type', {}).get('title', '')}]",
            "prize": _guess_prize(title + " " + (a.get("description") or "")),
            "published_utc": _iso_from_ms(a.get("dateTimestamp") or a.get("publishTime")),
        }
        if start:  # Bybit gives real UTC comp dates
            cand.update({"start_utc": start, "end_utc": end,
                         "date_confidence": "confirmed"})
        out.append(cand)
    return out


def _extract_bybit_html(payload, source, cfg):
    """
    announcements.bybit.com scrape — recovery path for the datacenter-blocked API.
    The site is Next.js: walk its __NEXT_DATA__ JSON for article objects, which can
    carry the SAME startDateTimestamp/endDateTimestamp fields as the old API
    (=> confirmed dates). Falls back to /article/ anchor scraping.
    """
    out = []
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(\{.*?\})</script>', payload or "", re.S)
    if m:
        try:
            nd = json.loads(m.group(1))
        except Exception:
            nd = None
        if nd:
            def walk(node):
                if isinstance(node, dict):
                    title = node.get("title")
                    url = node.get("url") or node.get("route")
                    if (isinstance(title, str) and len(title.strip()) > 8
                            and isinstance(url, str) and "article" in url):
                        full = url if url.startswith("http") else urljoin(
                            "https://announcements.bybit.com", url)
                        desc = node.get("description") or ""
                        cand = {
                            "name": title.strip(),
                            "url": full,
                            "body": f"{title}. {desc}",
                            "prize": _guess_prize(title + " " + str(desc)),
                            "published_utc": _iso_from_any(
                                node.get("dateTimestamp") or node.get("publishTime")),
                        }
                        s = _iso_from_any(node.get("startDateTimestamp"))
                        e = _iso_from_any(node.get("endDateTimestamp"))
                        if s or e:
                            cand.update({"start_utc": s, "end_utc": e,
                                         "date_confidence": "confirmed"})
                        out.append(cand)
                    for v in node.values():
                        walk(v)
                elif isinstance(node, list):
                    for v in node:
                        walk(v)
            walk(nd)
    if not out:
        out = _anchor_candidates(payload, "https://announcements.bybit.com",
                                 ["/article"], cfg)
    # de-dup by url
    seen, uniq = set(), []
    for c in out:
        k = clean_url(c.get("url", ""))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(c)
    return uniq


# OKX Boost countdowns. Live DOM renders "Ends in: 03 D 09 h 17 m 10 s" — spaced,
# uppercase units — so every unit needs \s* on BOTH sides and must stay optional.
_COUNTDOWN_RE = re.compile(
    r"ends?\s*in[:\s]*(?:(\d{1,3})\s*d\b)?\s*(?:(\d{1,2})\s*h\b)?\s*(?:(\d{1,2})\s*m\b)?",
    re.I)
# "Ended on: 07/23/2026"
_ENDED_ON_RE = re.compile(r"ended\s*on[:\s]*(\d{1,2})/(\d{1,2})/(20\d{2})", re.I)
# A card in its prize-claim phase is FINISHED: "Claimable in: 01 D 18 h" counts
# down to when claiming opens, "Claim ongoing: 04 D" to when it closes. Neither
# carries the competition's end date, so these cards sat as "dates TBD" for weeks
# (Canopy ended 16 Oct, still shown 28 Oct) while the listing kept re-showing them.
_CLAIM_PHASE_RE = re.compile(r"\b(?:claimable\s*in|claim\s*ongoing)\b", re.I)


def _extract_okx_web3(payload, source, cfg):
    """
    OKX Boost hub (x-campaign + x-launch).

    OKX labels its own events in the URL — /boost/trading-competition/<slug> and
    /boost/x-launch/<slug> are real onchain volume competitions, while
    /boost/x-stake/<slug> is staking (excluded by spec). That label is far more
    reliable than the card text, which is just "Competition · X Layer · 100,000
    USDC" (no include-keyword, so keyword-only filtering dropped every card).

    Dates on cards are relative ("Ends in: 03D 09h") or "Ended on: MM/DD/YYYY";
    both are converted here. The detail pages carry exact dates, which Mode-A's
    date hunter confirms later.
    """
    soup = _soup(payload)
    base = "https://web3.okx.com"
    now = dt.datetime.now(UTC)
    out, seen = [], set()

    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/boost/" not in href:
            continue
        kind = None
        if "/boost/trading-competition/" in href:
            kind = "competition"
        elif "/boost/x-launch/" in href:
            kind = "launch"
        else:
            continue  # hub links, /boost/x-stake/ (staking), /boost/rewards ...

        url = urljoin(base, href)
        key = clean_url(url)
        if key in seen:
            continue
        seen.add(key)

        raw = a.get_text(" ", strip=True)
        text = re.sub(r"\s+", " ", raw)[:600]

        # slug -> readable fallback name ("xlayer-trading-campaign" -> "Xlayer Trading Campaign")
        slug = clean_url(url).rstrip("/").split("/")[-1]
        pretty = re.sub(r"[-_]+", " ", slug).strip().title()

        # card text minus the countdown/ended chatter is the best display name.
        # Strip whole timer phrases first ("Ends in: 03 D 09 h 59 m 35 s",
        # "Claim ongoing: 05 D 11 h ...") — digits and units together, so nothing
        # numeric survives to be mistaken for a token amount.
        # a timer that hasn't rendered yet shows "--" placeholders ("-- D -- h")
        _TIMER = r"(?:(?:\d{1,3}|--)\s*[dhms]\b[\s:]*)+"
        cleaned = re.sub(r"(?:ends?\s*in|starts?\s*in|claim\s*ongoing|claimable\s*in)[:\s]*"
                         + _TIMER, " ", text, flags=re.I)
        cleaned = _ENDED_ON_RE.sub(" ", cleaned)
        cleaned = re.sub(r"^" + _TIMER, " ", cleaned.strip(), flags=re.I)
        cleaned = re.sub(r"\b(view details|join now|competition|ended|participants)\b",
                         " ", cleaned, flags=re.I)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" ·-—|:")
        # de-duplicate an immediately repeated chain/token name ("X Layer X Layer")
        cleaned = re.sub(r"\b(.{3,20}?)\s+\1\b", r"\1", cleaned, flags=re.I)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" ·-—|:")

        label = "Trading Competition" if kind == "competition" else "X Launch"
        # X Launch cards append a long project description after the title — keep the
        # headline only (up to the first sentence / "is a|is an" blurb).
        cleaned = re.split(r"(?<=[a-z])\.\s|\bis an?\b", cleaned, maxsplit=1)[0].strip(" ·-—|:")
        name = f"{cleaned} — OKX {label}" if len(cleaned) >= 4 else f"{pretty} — OKX {label}"

        start_utc = end_utc = None
        conf = "unverified"
        finished = False
        em = _ENDED_ON_RE.search(text)
        if _CLAIM_PHASE_RE.search(text) and not _COUNTDOWN_RE.search(text):
            finished = True          # end date fixed in scanner.merge_and_retain
        elif em:
            mo, dd, yy = int(em.group(1)), int(em.group(2)), int(em.group(3))
            d0 = _mk(yy, mo, dd, 0, 0)
            if d0:
                end_utc = d0.replace(tzinfo=UTC).isoformat()
        else:
            cm = _COUNTDOWN_RE.search(text)
            if cm and any(cm.groups()):
                days = int(cm.group(1) or 0)
                hrs = int(cm.group(2) or 0)
                mins = int(cm.group(3) or 0)
                if days or hrs or mins:
                    end_utc = (now + dt.timedelta(days=days, hours=hrs, minutes=mins)) \
                        .replace(second=0, microsecond=0).isoformat()

        # The shared classifier never sees the URL, and OKX's card text carries no
        # include-keyword ("Cap X Launch", "Competition · X Layer"). Since the URL
        # already proved what this is, state it in the body in the classifier's own
        # vocabulary so keyword filtering agrees with OKX's labelling.
        kind_phrase = ("onchain swap trading competition" if kind == "competition"
                       else "onchain swap to share trading competition (volume ranked)")
        out.append({
            "name": name[:140],
            "url": url,
            "body": f"{name}. OKX Web3 Wallet {kind_phrase}. {text}",
            # guess the prize from the DE-DATED text so "Ended on: 07/04/2026 ... 2M RE"
            # can't yield a year as the amount ("2026 RE")
            "prize": _guess_prize(_ENDED_ON_RE.sub(" ", text)),
            "published_utc": None,
            "start_utc": start_utc,
            "end_utc": end_utc,
            "date_confidence": conf,
            "finished": finished,
        })
    return out


def _extract_bitget_events(payload, source, cfg):
    """
    Bitget's flagship events hub (bitget.com/events) — where the big ones launch
    (e.g. "2026 King of Traders … share of 2,000,000 USDT"), which the support
    section does NOT always announce.

    The cards are pure image tiles: no anchor text, no alt text, no embedded
    JSON titles. So this yields link-only candidates flagged `needs_detail_title`,
    and scanner.scan_source fetches each detail page for the real title (those
    pages are static HTML and parse cleanly, dates included).
    """
    # The tiles are rendered from client-side data, so these paths live in the
    # page's JS payload rather than in <a href> — pull them out by pattern.
    paths = re.findall(r"/events/(?:competitionNew|activities/new)/[0-9a-f]{16,}", payload or "")
    out, seen = [], set()
    for href in paths:
        url = urljoin("https://www.bitget.com", href)
        key = clean_url(url)
        if key in seen:
            continue
        seen.add(key)
        slug = href.rstrip("/").split("/")[-1]
        out.append({
            "name": f"Bitget event {slug[:10]}",   # replaced by the detail-page title
            "url": url,
            "body": "",
            "prize": None,
            "published_utc": None,
            "needs_detail_title": True,
        })
    return out


def _extract_bitget_wallet_blog(payload, source, cfg):
    """
    Bitget Wallet's own blog (web3.bitget.com/en/blog/category/promotion).

    This is where Bitget Wallet actually announces its onchain competitions —
    e.g. "Trade Reserve Protocol DTFs to Share an $80,000 Prize Pool". The
    Telegram channel carries mostly news, so the blog is the real feed.
    Anchor text arrives as "Promotion<title><body…>", so the leading category
    label is stripped and the title is cut at the body.
    """
    soup = _soup(payload)
    # The same article is linked several times (featured tile, card, /en and
    # bare paths) and only ONE of those anchors carries the headline text —
    # keep the richest text per slug instead of the first one seen.
    best: dict[str, str] = {}
    pubs: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/blog/articles/" not in href:
            continue
        slug = href.split("?")[0].rstrip("/").split("/")[-1]
        if not slug:
            continue
        txt = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if len(txt) > len(best.get(slug, "")):
            best[slug] = txt
        # cards print an ISO post date (2026-07-20) — capture it so freshness
        # checking works for this source instead of reporting "newest: None"
        if slug not in pubs:
            scope = a.find_parent(["article", "li", "div"]) or a
            dm = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})\b",
                           scope.get_text(" ", strip=True))
            if dm:
                d0 = _mk(dm.group(1), dm.group(2), dm.group(3), 0, 0)
                if d0:
                    pubs[slug] = d0.replace(tzinfo=UTC).isoformat()

    out = []
    for slug, text in best.items():
        url = f"https://web3.bitget.com/en/blog/articles/{slug}"
        # drop the category chip the card renders before the headline
        text = re.sub(r"^(Promotion|Announcement|Product|Report|Guide|Event)\s*",
                      "", text, flags=re.I).strip()
        # headline ends where the body copy starts (first sentence-ish break)
        title = re.split(r"(?<=[a-z\)\!\?])\s+(?=[A-Z][a-z]{2,})", text, maxsplit=1)[0]
        if len(title) < 12 or len(title) > 150:
            title = text[:140] if len(text) >= 12 else re.sub(r"[-_]+", " ", slug).title()

        out.append({
            "name": title.strip()[:140],
            "url": url,
            "body": f"{title}. Bitget Wallet onchain swap campaign. {text[:400]}",
            "prize": _guess_prize(text),
            "published_utc": pubs.get(slug),
        })
    return out


def _extract_okx_api(payload, source, cfg):
    """OKX public v5 announcements API: {code, data:[{details:[{title,url,pTime}]}]}."""
    out = []
    try:
        data = json.loads(payload)
    except Exception:
        m = re.search(r"\{.*\}", payload or "", re.S)
        if not m:
            return out
        try:
            data = json.loads(m.group(0))
        except Exception:
            return out
    for page in (data.get("data") or []):
        for it in (page.get("details") or []):
            title = (it.get("title") or "").strip()
            if not title:
                continue
            url = (it.get("url") or "").strip() or "https://www.okx.com/help"
            out.append({
                "name": title,
                "url": url,
                "body": title,
                "prize": _guess_prize(title),
                "published_utc": _iso_from_any(it.get("pTime")),
            })
    return out


def _extract_kucoin_json(payload, source, cfg):
    out = []
    try:
        data = json.loads(payload)
    except Exception:
        m = re.search(r"\{.*\}", payload or "", re.S)
        data = json.loads(m.group(0)) if m else {}
    items = (data.get("items") or (data.get("data") or {}).get("items")
             or (data.get("data") or {}).get("list") or data.get("list") or [])
    for it in items:
        path = (it.get("path") or it.get("url") or "").strip()
        if path.startswith("http"):
            url = path
        elif path.startswith("/"):
            url = "https://www.kucoin.com/announcement" + path
        else:
            url = "https://www.kucoin.com/announcement/" + path
        title = (it.get("title") or "").strip()
        ts = (it.get("publish_at") or it.get("first_publish_at")
              or it.get("publish_ts") or it.get("publishTime") or it.get("cTime"))
        out.append({
            "name": title,
            "url": url,
            "body": f"{title}. {it.get('summary', '')}",
            "prize": _guess_prize(title + " " + (it.get("summary") or "")),
            "published_utc": _iso_from_any(ts),
        })
    return out


def _extract_kucoin_web3(payload, source, cfg):
    # Try __NEXT_DATA__ first, then fall back to anchors.
    out = []
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(\{.*?\})</script>', payload or "", re.S)
    if m:
        try:
            nd = json.loads(m.group(1))
            blob = json.dumps(nd)
            for am in re.finditer(r'"title":"([^"]{12,140})".*?"(?:path|url|slug)":"([^"]+)"', blob):
                title, path = am.group(1), am.group(2)
                url = path if path.startswith("http") else urljoin("https://www.kucoin.com/web3/", path)
                out.append({"name": title, "url": url, "body": title,
                            "prize": _guess_prize(title), "published_utc": None})
        except Exception:
            pass
    if not out:
        out = _anchor_candidates(payload, "https://www.kucoin.com",
                                 ["/web3/support/articles/", "/web3/"], cfg)
    return out


def _extract_telegram(payload, source, cfg):
    soup = _soup(payload)
    out = []
    # t.me/s markup nests .tgme_widget_message INSIDE .tgme_widget_message_wrap, so a
    # combined selector matches every post twice. Prefer the wrapper; only fall back
    # to the inner node when no wrappers exist.
    posts = soup.select(".tgme_widget_message_wrap") or soup.select(".tgme_widget_message")
    for wrap in posts:
        txt_el = wrap.select_one(".tgme_widget_message_text")
        text = txt_el.get_text(" ", strip=True) if txt_el else ""
        if not text:
            continue
        # prefer an external link inside the message, else the message permalink
        link = ""
        for a in wrap.select(".tgme_widget_message_text a[href]"):
            href = a["href"]
            # hashtags are links too ("?q=%23Bybit", x.com/hashtag/...): they made
            # cards that open nothing
            if not href.startswith("http") or "/hashtag/" in href:
                continue
            if "t.me" not in href:
                link = href
                break
        if not link:
            pl = wrap.select_one("a.tgme_widget_message_date[href]")
            link = pl["href"] if pl else source.get("url", "")
        t_el = wrap.select_one("time[datetime]")
        pub = None
        if t_el and t_el.get("datetime"):
            try:
                pub = dt.datetime.fromisoformat(t_el["datetime"].replace("Z", "+00:00")) \
                    .astimezone(UTC).replace(microsecond=0).isoformat()
            except Exception:
                pub = None
        out.append({"name": text[:120], "url": link, "body": text,
                    "prize": _guess_prize(text), "published_utc": pub})
    return out


# logo alt-text values on trading-tournaments cards that are NOT exchange names
_TT_ALT_IGNORE = {"trading-tournaments.com", "tournaments", "traders", "reviews",
                  "trading tournaments"}

# The aggregator also lists forex / prop-firm contests. Keep a card only if its venue
# is a KNOWN crypto exchange, or the card text shows a crypto signal.
_CRYPTO_SIGNALS = ("usdt", "usdc", "crypto", "token", "web3", "swap", "btc", "eth",
                   " bnb", " sol", "memecoin", "defi", "airdrop", "altcoin",
                   "on-chain", "onchain", "stablecoin")


def _known_venue_set(cfg):
    s = set()
    for names in (cfg.get("tiers") or {}).values():
        s |= {n.lower() for n in names}
    return s


def _extract_aggregator(payload, source, cfg):
    """
    trading-tournaments.com — one record per CARD.
    The exchange name is the card's logo <img alt> (reliable); title/link come from
    the /tournaments/{slug} anchor; prize/dates from the card text. Falls back to the
    old anchor scan if the card layout changes.
    """
    soup = _soup(payload)
    base = source.get("url", "")
    cards = soup.select("div.group.relative.h-full")
    out = []
    for card in cards:
        # venue from the logo alt-text
        venue = None
        for img in card.find_all("img"):
            alt = (img.get("alt") or "").strip()
            if alt and alt.lower() not in _TT_ALT_IGNORE:
                venue = alt
                break
        # title + link from the /tournaments/{slug} anchor (skip the "View details" repeat)
        title, link = None, None
        for anc in card.find_all("a", href=True):
            href = anc["href"]
            txt = anc.get_text(" ", strip=True)
            if href.startswith("/tournaments/") and len(txt) > 8 and "view details" not in txt.lower():
                title, link = txt, urljoin(base, href)
                break
        if not link:  # fall back to the /go/ redirect link
            for anc in card.find_all("a", href=True):
                if anc["href"].startswith(("/go/", "/tournaments/")):
                    link = urljoin(base, anc["href"])
                    break
        ctext = card.get_text(" ", strip=True)[:700]
        low = ctext.lower()
        if "futures" in low and "spot" not in low:
            continue  # skip futures-only cards
        # drop forex / prop-firm noise: unknown venue AND no crypto signal
        canon = classify.normalize_venue(venue or "", cfg).lower()
        if canon not in _known_venue_set(cfg) and not any(k in low for k in _CRYPTO_SIGNALS):
            continue
        if not title:
            title = (venue or "competition") + " tournament"
        s, e, conf = extract_dates(ctext)
        out.append({
            "name": title[:140],
            "url": link or urljoin(base, "/tournaments"),
            "body": ctext,
            "prize": _guess_prize(ctext),
            "published_utc": None,
            "venue": venue or "Unknown",
            "start_utc": s, "end_utc": e, "date_confidence": conf,
        })
    if not out:
        out = _extract_aggregator_fallback(payload, source, cfg)
    # de-dup by (venue,name)
    seen, uniq = set(), []
    for c in out:
        k = (c.get("venue"), c["name"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(c)
    return uniq


def _extract_buycrypt(payload, source, cfg):
    """
    BuyCrypt's calendar — a cross-check, not an authority. Only LIVE cards labelled
    spot and/or dex (nothing else) that link to the organiser's page are candidates;
    the rest come back marked "skip" so source health still shows the page was read.
    """
    out = []
    for card in _soup(payload).select("article.ev"):
        h = card.find("h3")
        name = h.get_text(" ", strip=True) if h else ""
        if not name:
            continue
        markets = set((card.get("data-mk") or "").lower().split())
        go = card.select_one("a.ev-go[href]")
        url = clean_url(go["href"]) if go else ""
        if card.get("data-g") != "now" or not markets or markets - {"spot", "dex"} or not url:
            out.append({"name": name, "url": url, "skip": True})
            continue
        facts = {dtag.get_text(" ", strip=True).lower(): dtag.find_next_sibling("dd")
                 for dtag in card.select("dl.ev-kv dt")}
        dates = facts.get("dates")
        dates = dates.get_text(" ", strip=True) if dates else ""
        pool = card.select_one(".ev-pool .v")
        s, e, _ = extract_dates(dates) if dates else (None, None, None)
        venue = (card.get("data-org") or "").strip() or "Unknown"
        cand = {
            "name": name[:140], "url": url,
            # the calendar's own label is the trading signal; the organiser's page
            # still has to prove it before anything is published
            "body": f"{name} trading competition",
            "prize": pool.get_text(" ", strip=True) if pool else None,
            "published_utc": None, "venue": venue,
            # whole days only: the organiser's page supplies the exact times
            "start_utc": s, "end_utc": e, "date_confidence": "unverified",
        }
        if venue.lower() == "binance":
            cand["venue"], ftype, cand["structure"] = _binance_family(name.lower())
            if ftype:
                cand["force_type"] = ftype
        elif markets == {"dex"}:
            cand["force_type"] = "onchain"
        out.append(cand)
    return out


_KRAKEN_EVENT = re.compile(r"\b(?:challenge|competition|contest|tournament|championship|cup|"
                           r"showdown|trade|trading)\b", re.I)


def _extract_kraken(payload, source, cfg):
    """
    Kraken's blog, "Promotions" category (kraken.com/competitions itself refuses
    automated readers). Links only: each article states the full rules, and the page
    check decides — most Kraken challenges are futures and are rejected there.
    """
    titles = {}
    for a in _soup(payload).find_all("a", href=True):
        url = clean_url(urljoin("https://blog.kraken.com/", a["href"]))
        if "/product/promotions/" not in url:
            continue
        # the card repeats its title for small and large screens
        text = next(iter(a.stripped_strings), "")
        if len(text) > len(titles.get(url, "")):
            titles[url] = text
    out = []
    for url, title in titles.items():
        slug = url.rsplit("/", 1)[-1].replace("-", " ")
        if (not title or not _KRAKEN_EVENT.search(f"{title} {slug}")
                or re.search(r"sweepstakes|giveaway|predict", f"{title} {slug}", re.I)):
            out.append({"name": title or slug, "url": url, "skip": True})
            continue
        prize = _guess_prize(title)
        if prize and re.search(r"\bup to\s+" + re.escape(prize), title, re.I):
            prize = f"up to {prize}"
        out.append({
            "name": title[:140], "url": url, "body": f"{title} trading competition",
            "prize": prize, "published_utc": None, "venue": "Kraken",
            "structure": "Kraken Pro challenge — check in the rules whether you must enroll "
                         "before trading and how the prize pool is set",
        })
    return out


_WW_ACTIVITY = re.compile(r"\b(?:swaps?|swapping|trad(?:e|es|ing))\b", re.I)


def _extract_whitewallet(payload, source, cfg):
    """
    Whitewallet tournaments: cards grouped under headings (Upcoming / … / Finished).
    Finished, undated ("To be announced") and non-trading cards (holding, dApp
    quests) are returned marked "skip".
    """
    out = []
    for h in _soup(payload).find_all("h3"):
        title = h.get_text(" ", strip=True)
        card = h.find_parent("div", class_=re.compile(r"\brelative\b"))
        if not title or card is None:
            continue
        text = card.get_text(" ", strip=True)
        section = h.find_previous("h2")
        section = section.get_text(" ", strip=True).lower() if section else ""
        a = card.find("a", href=True)
        url = urljoin("https://whitewallet.app/", a["href"]) if a else ""
        period = re.search(r"Period:\s*(.{5,60}?UTC)", text)
        desc = " ".join(p.get_text(" ", strip=True) for p in card.find_all("p"))
        if (not url or not period or not _WW_ACTIVITY.search(desc)
                or "finished" in section or re.search(r"\bFinished\b", text)):
            out.append({"name": title, "url": url, "skip": True})
            continue
        s, e, conf = extract_dates(period.group(1))
        out.append({
            "name": f"Whitewallet tournament: {title}"[:140], "url": url,
            "body": desc, "prize": _guess_prize(text), "published_utc": None,
            "venue": "Whitewallet", "force_type": "onchain",
            "start_utc": s, "end_utc": e, "date_confidence": conf,
        })
    return out


def _extract_aggregator_fallback(payload, source, cfg):
    """Old anchor-based scan, used only if the card layout changes."""
    soup = _soup(payload)
    out = []
    for a in soup.find_all("a", href=True):
        title = a.get_text(" ", strip=True)
        if len(title) < 8 or "/tournaments/" not in a["href"]:
            continue
        container = a.find_parent(["article", "li", "div"]) or a
        ctext = container.get_text(" ", strip=True)[:700]
        low = ctext.lower()
        if "futures" in low and "spot" not in low:
            continue
        s, e, conf = extract_dates(ctext)
        out.append({
            "name": title[:140],
            "url": urljoin(source.get("url", ""), a["href"]),
            "body": ctext, "prize": _guess_prize(ctext), "published_utc": None,
            "venue": _aggregator_venue(ctext, cfg),
            "start_utc": s, "end_utc": e, "date_confidence": conf,
        })
    return out


def _aggregator_venue(text, cfg):
    low = text.lower()
    known = []
    for names in (cfg.get("tiers") or {}).values():
        known.extend(names)
    for v in sorted(known, key=len, reverse=True):
        if v.lower() in low:
            return v
    return "Unknown"


# Generic HTML sources -> anchor scraping with source-specific href filters
_HTML_NEEDLES = {
    "Gate": (["/announcements/article/"], "https://www.gate.com"),
    "KuCoin": (["/events/", "/activity/", "/announcement/"], "https://www.kucoin.com"),
    "OKX": (["/help/article/", "/announcements/"], "https://www.okx.com"),
    "Bitget": (["/support/articles/", "/support/article/"], "https://www.bitget.com"),
    "Trust Wallet": (["/blog/"], "https://trustwallet.com"),
    "OKX Web3 Wallet": (["/boost/trading-competition/", "/boost/x-campaign", "/campaign"], "https://web3.okx.com"),
    "Coin98": (["/blog/"], "https://coin98.com"),
    "1inch Wallet": (["/blog/"], "https://1inch.com"),
}


def parse_source(source: dict, payload: str, cfg: dict):
    """Dispatch to the right extractor; returns raw candidate dicts."""
    if not payload:
        return []
    method = source.get("method")
    venue = source.get("venue")
    # METHOD-specific parsers first: a venue can be served by several transports
    # (Bybit now has both a Telegram mirror and the WAF-blocked site), so the
    # transport decides the parser, not the venue name.
    if method == "bybit_api":
        return _extract_bybit(payload, source, cfg)
    if method == "telegram":
        return _extract_telegram(payload, source, cfg)
    if venue == "OKX" and method == "json_api":
        return _extract_okx_api(payload, source, cfg)
    if venue == "Bybit":
        return _extract_bybit_html(payload, source, cfg)
    if venue == "Binance":
        return _extract_binance(payload, source, cfg)
    if venue == "KuCoin" and method == "json_api":
        return _extract_kucoin_json(payload, source, cfg)
    if venue == "KuCoin Web3 Wallet":
        return _extract_kucoin_web3(payload, source, cfg)
    if venue == "OKX Web3 Wallet":
        return _extract_okx_web3(payload, source, cfg)
    if venue == "Bitget Wallet" and method == "playwright":
        return _extract_bitget_wallet_blog(payload, source, cfg)
    if venue == "Bitget" and "/events" in (source.get("url") or ""):
        return _extract_bitget_events(payload, source, cfg)
    if venue == "Kraken":
        return _extract_kraken(payload, source, cfg)
    if venue == "Whitewallet":
        return _extract_whitewallet(payload, source, cfg)
    if venue == "aggregator" and "buycrypt.com" in (source.get("url") or ""):
        return _extract_buycrypt(payload, source, cfg)
    if venue == "aggregator":
        return _extract_aggregator(payload, source, cfg)
    if venue in _HTML_NEEDLES:
        needles, base = _HTML_NEEDLES[venue]
        return _anchor_candidates(payload, base, needles, cfg)
    # default: generic anchor scrape
    return _anchor_candidates(payload, source.get("url", ""), ["/article", "/blog", "/campaign"], cfg)


# --------------------------------------------------------------------------- #
#  Build normalized records (classify + dates + identity)
# --------------------------------------------------------------------------- #
_ROUND_PERIOD = re.compile(
    r"\b(\d)(?:st|nd|rd|th)\s+[^:]{1,30}?\bTrading Competition Promotion Period:\s*"
    r"(20\d\d-\d\d-\d\d \d\d:\d\d)\s*\(UTC\)\s*to\s*(20\d\d-\d\d-\d\d \d\d:\d\d)\s*\(UTC\)", re.I)


def extract_rounds(text: str, start_utc: str | None, end_utc: str | None) -> list:
    """
    Separate rounds inside one event (Binance Alpha: "1st TRUST Trading Competition
    Promotion Period: ... 2nd ..."), each ranked on its own. Returned only when the
    rounds follow each other and exactly fill the event's period; otherwise [].
    """
    found = {}
    for n, s, e in _ROUND_PERIOD.findall(re.sub(r"\s+", " ", text or "")):
        found.setdefault(int(n), (s, e))
    nums = sorted(found)
    if len(nums) < 2 or nums != list(range(1, len(nums) + 1)):
        return []
    rounds = [{"start": found[n][0].replace(" ", "T") + ":00+00:00",
               "end": found[n][1].replace(" ", "T") + ":00+00:00"} for n in nums]
    if any(a["end"] != b["start"] for a, b in zip(rounds, rounds[1:])):
        return []
    if rounds[0]["start"] != start_utc or rounds[-1]["end"] != end_utc:
        return []
    return rounds


def build_record(cand: dict, source: dict, cfg: dict, now_iso: str):
    name = (cand.get("name") or "").strip()
    if not name or cand.get("skip"):
        return None
    body = cand.get("body") or name
    url = cand.get("url") or source.get("url", "")
    if classify.blocked_reason(cand.get("venue") or source.get("venue", ""), url, cfg):
        return None
    verdict = classify.classify_item(name, body, cfg, link=url)
    if not verdict["keep"]:
        return None

    venue = classify.normalize_venue(cand.get("venue") or source.get("venue", ""), cfg)

    # dates: use ones supplied by the extractor (e.g. Bybit confirmed, OKX countdowns),
    # else parse them out of the text. An extractor that supplies ONLY an end date
    # (countdown-derived) must win too — otherwise the generic parser overwrites it.
    if (cand.get("start_utc") or cand.get("end_utc")
            or cand.get("date_confidence") == "confirmed"):
        start_utc = cand.get("start_utc")
        end_utc = cand.get("end_utc")
        conf = cand.get("date_confidence", "unverified")
    else:
        pub = cand.get("published_utc")
        anchor = None
        if pub:
            try:
                p = dt.datetime.fromisoformat(str(pub).replace("Z", "+00:00"))
                anchor = p.astimezone(UTC).replace(tzinfo=None) if p.tzinfo else p
            except ValueError:
                anchor = None
        else:
            # Trust Wallet's list puts the post date in front of the title ("May 21,
            # 2026 $U Campaign ..."); without it "May 21 - 31" was guessed as 2027
            lead = re.match(r"\s*" + _MON_PAT + r"\.?\s+(\d{1,2}),?\s+(20\d{2})\b", name, re.I)
            if lead:
                anchor = _mk(lead.group(3), _MONTHS[lead.group(1)[:3].lower()],
                             lead.group(2), 0, 0)
                if anchor:
                    cand["published_utc"] = anchor.replace(tzinfo=UTC).isoformat()
        start_utc, end_utc, conf = extract_dates(body, anchor=anchor)

    rec = {
        "id": stable_id(url, venue, name),
        "name": name,
        "venue": venue,
        # an extractor that knows the product (e.g. Binance Wallet = onchain) wins
        # over the keyword guess — except "mixed", which must never be hidden
        "type": (verdict["type"] if verdict["type"] == "mixed"
                 else cand.get("force_type") or verdict["type"]),
        "futures_track": verdict["type"] == "mixed",
        "prize": cand.get("prize") or _guess_prize(_LEAD_DATE.sub("", name)),
        "start_utc": start_utc,
        "end_utc": end_utc,
        "date_confidence": conf,
        "dates_v": DATE_PARSER_VERSION,
        "claim_phase": bool(cand.get("finished")),
        "structure": cand.get("structure"),
        "entry": None,
        "eligibility": None,
        "fee": None,
        "official_link": url,
        "source": source.get("name", ""),
        "first_seen_utc": now_iso,
        "note": None,                     # Mode B only
        "tier": classify.venue_tier(venue, cfg),
        "classify_reason": verdict["reason"],
        "published_utc": cand.get("published_utc"),
    }
    # A Telegram post is often the only readable description of its event; the
    # spot/open-to-all check needs the full text. Removed again before publishing.
    if source.get("method") == "telegram":
        rec["post_text"] = body[:3000]
    return rec
