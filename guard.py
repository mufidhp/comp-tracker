#!/usr/bin/env python3
"""
guard.py — the filter's safety test, run before every scan publishes.

Every futures/derivative leak that ever reached the dashboard, every genuine
spot comp a filter change once wrongly dropped, and every page wording that once
produced wrong dates, is recorded in regression_cases.yaml. scanner.run_once() calls assert_filter_ok() first; if
any case gives the wrong answer the scan raises, Telegram gets the crash
alert, and the commit step never runs — so a broken filter can't quietly
refill the dashboard with futures comps.

Run by hand:  python guard.py
"""
from __future__ import annotations

import os
import sys
import datetime as dt

import yaml

import classify
import parsers

HERE = os.path.dirname(os.path.abspath(__file__))
CASES_FILE = os.path.join(HERE, "regression_cases.yaml")


def run_cases(cfg: dict, cases: dict | None = None) -> tuple[int, list[str]]:
    """Return (number of cases checked, list of failure descriptions)."""
    if cases is None:
        with open(CASES_FILE, "r", encoding="utf-8") as f:
            cases = yaml.safe_load(f) or {}
    failures, n = [], 0

    for c in cases.get("title_cases") or []:
        n += 1
        v = classify.classify_item(c["title"], c.get("body") or c["title"], cfg,
                                   link=c.get("link") or "")
        want_keep = c["expect"] == "keep"
        if v["keep"] != want_keep:
            failures.append(f"{'KEPT' if v['keep'] else 'DROPPED'} but expected "
                            f"{c['expect']}: \"{c['title'][:70]}\" ({v['reason']})")
        elif want_keep and c.get("type") and v["type"] != c["type"]:
            failures.append(f"type {v['type']} but expected {c['type']}: \"{c['title'][:70]}\"")

    for c in cases.get("date_cases") or []:
        n += 1
        anchor = None
        if c.get("anchor"):
            anchor = dt.datetime.fromisoformat(str(c["anchor"]))
        start, end, conf = parsers.extract_dates(c["text"], anchor=anchor)
        if c.get("end") and (end or "")[:16] != c["end"]:
            failures.append(f"date: end {end} but expected {c['end']}: \"{c['text'][:60]}\"")
        elif c.get("start") and (start or "")[:16] != c["start"]:
            failures.append(f"date: start {start} but expected {c['start']}: \"{c['text'][:60]}\"")
        elif c.get("conf") and conf != c["conf"]:
            failures.append(f"date: confidence {conf} but expected {c['conf']}: \"{c['text'][:60]}\"")

    for c in cases.get("chance_cases") or []:
        n += 1
        got = bool(classify.chance_only_evidence(c["text"], cfg))
        if got != bool(c["expect_chance"]):
            failures.append(f"chance check said {'luck-based' if got else 'competition'}: {c['name']}")

    # two rounds of one series are two competitions; two spellings of one are not
    import scanner  # here, not at the top: scanner imports guard
    for c in cases.get("dedup_cases") or []:
        n += 1
        recs = [{"id": str(i), "venue": "X", "name": t, "official_link": f"https://x.test/{i}"}
                for i, t in enumerate(c["names"])]
        got = len(scanner.dedup(recs))
        if got != int(c["expect"]):
            failures.append(f"dedup kept {got} but expected {c['expect']}: {c['names'][0][:60]}")

    # the publishing gate: new-user-only, futures, VIP-only, and "no proof = no show"
    for c in cases.get("verdict_cases") or []:
        n += 1
        got, why = classify.judge_event(c.get("title") or "", c["text"], cfg)
        if got != c["expect"]:
            failures.append(f"gate said {got} but expected {c['expect']}: "
                            f"\"{(c.get('title') or c['text'])[:60]}\" ({why})")

    # restricted / closed venues never reach the page, whichever source lists them
    for c in cases.get("blocked_cases") or []:
        n += 1
        got = bool(classify.blocked_reason(c["venue"], c.get("link") or "", cfg))
        if got != bool(c["expect_blocked"]):
            failures.append(f"venue {'blocked' if got else 'allowed'} but expected the "
                            f"opposite: {c['venue']} {c.get('link') or ''}")

    # calendar / wallet pages: which cards become candidates
    for c in cases.get("card_cases") or []:
        n += 1
        src = {"name": "t", "venue": c["venue"], "method": "html", "url": c["url"]}
        got = [r["name"] for r in (parsers.build_record(x, src, cfg, "2026-12-27T00:00:00+00:00")
                                   for x in parsers.parse_source(src, c["html"], cfg)) if r]
        if got != c["expect_names"]:
            failures.append(f"cards gave {got} but expected {c['expect_names']}: {c['name']}")

    # rounds inside one event; prize read from the title; finished cards not re-added
    for c in cases.get("round_cases") or []:
        n += 1
        got = [r["end"][:16] for r in parsers.extract_rounds(c["text"], c["start"], c["end"])]
        if got != c["expect_ends"]:
            failures.append(f"rounds {got} but expected {c['expect_ends']}: {c['text'][:60]}")

    for c in cases.get("prize_cases") or []:
        n += 1
        r = parsers.build_record({"name": c["title"], "url": "https://x.test/a"},
                                 {"name": "t", "venue": "Bitget"}, cfg, "2026-12-27T00:00:00+00:00")
        if (r or {}).get("prize") != c["expect"]:
            failures.append(f"prize {(r or {}).get('prize')} but expected {c['expect']}: {c['title'][:60]}")

    for c in cases.get("finished_cases") or []:
        n += 1
        rec = {"id": "x", "name": "Event", "venue": "OKX Web3 Wallet", "first_seen_utc": c["now"],
               "end_utc": None, "claim_phase": c.get("finished", True), "official_link": "https://x.test/x"}
        prev = [dict(rec, **c["prev"])] if c.get("prev") else []
        fresh = [] if c.get("source_down") else [rec]
        out = scanner.merge_and_retain(fresh, {"competitions": prev}, cfg,
                                       dt.datetime.fromisoformat(c["now"]), c.get("seen") or {})
        got = out[0].get("end_utc") if out else "removed"
        if got != c["expect_end"]:
            failures.append(f"finished card: {got} but expected {c['expect_end']}: {c['name']}")

    for c in cases.get("payout_cases") or []:
        n += 1
        got = classify.payout_evidence(c["venue"], cfg)[0]
        if got != c["expect"]:
            failures.append(f"payout label {got} but expected {c['expect']}: {c['venue']}")

    for c in cases.get("url_cases") or []:
        n += 1
        if parsers.clean_url(c["url"]) != c["expect"]:
            failures.append(f"url became {parsers.clean_url(c['url'])}: {c['url']}")

    for c in cases.get("okx_cases") or []:
        n += 1
        cards = parsers._extract_okx_web3(c["html"], {"venue": "OKX Web3 Wallet"}, cfg)
        if not cards:
            failures.append(f"OKX card not parsed: {c['html'][:60]}")
            continue
        card = cards[0]
        if bool(card.get("finished")) != bool(c["expect_finished"]):
            failures.append(f"OKX card finished={card.get('finished')}: {c['html'][:70]}")
        elif c.get("expect_end") and not card.get("end_utc"):
            failures.append(f"OKX live card lost its countdown end date: {c['html'][:70]}")

    for c in cases.get("page_cases") or []:
        n += 1
        text = parsers.article_text(c["html"])
        if c.get("min_length") and len(text) < int(c["min_length"]):
            failures.append(f"page text unreadable ({len(text)} chars): {c['name']}")
            continue
        found = bool(classify.derivative_page_evidence(text, cfg))
        if found != bool(c["expect_futures"]):
            failures.append(f"page check said {'FUTURES' if found else 'clean'} but expected "
                            f"{'futures' if c['expect_futures'] else 'clean'}: {c['name']}")
    return n, failures


def assert_filter_ok(cfg: dict) -> None:
    n, failures = run_cases(cfg)
    if failures:
        raise RuntimeError(
            f"Filter safety test failed — {len(failures)} of {n} known cases wrong; "
            f"not publishing. First: {failures[0]}")
    print(f"[guard] filter safety test passed ({n} known cases)")


if __name__ == "__main__":
    with open(os.path.join(HERE, "config.yaml"), "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    n, failures = run_cases(cfg)
    for msg in failures:
        print("FAIL", msg)
    print(f"{n - len(failures)} of {n} cases pass")
    sys.exit(1 if failures else 0)
