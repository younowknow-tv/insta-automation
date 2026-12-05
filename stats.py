#!/usr/bin/env python3
"""Reel Factory — record what every post is doing, once a day, forever.

    python stats.py              # pull every post, append a dated row each
    python stats.py --show       # table of the latest row per post
    python stats.py --post 22-idli
    python stats.py --curve 08-dolby

WHY THIS EXISTS, AND WHY IT COLLECTS BUT DOES NOT CONCLUDE
----------------------------------------------------------
Nineteen posts went out before this script was written and not one number was
ever saved. Instagram hands you the lifetime total as it stands today; it does
not hand you last month's. Every 24-hour curve up to now is gone for good.
That is the whole reason this is the first thing built and not the last: data
not collected is not recoverable later, and no amount of analysis fixes it.

It deliberately writes numbers and nothing else. With a sample this small, any
summary is noise wearing a suit — dolby did 6,254 and bata did 118, so a theme
average today is one outlier dragging a six-post bucket behind it. CLAUDE.md
already settles this for the tuning loop: arms switch on at ~40 posts. The same
threshold applies to drawing any conclusion from this file.

The output is `assets/insights.jsonl`, append-only, one JSON object per post
per run. Append-only matters: a row is a measurement at a moment, and rewriting
history would defeat the point of keeping it.
"""
import argparse, datetime as dt, json, sys
from pathlib import Path

from pipeline import config as C
from pipeline.publish import token as T, instagram as ig

LEDGER = C.ASSETS / "published.json"
SERIES = C.ASSETS / "insights.jsonl"

FIELDS = ("views", "reach", "likes", "comments", "shares", "saved")


def _ledger():
    return json.loads(LEDGER.read_text()) if LEDGER.exists() else {}


def _rows():
    if not SERIES.exists():
        return []
    return [json.loads(l) for l in SERIES.read_text().splitlines() if l.strip()]


def _append(row):
    with SERIES.open("a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def pull_one(tok, sid, rec, now):
    media_id = rec.get("media_id")
    if not media_id:
        return None
    row = {"at": now.isoformat(), "id": sid, "media_id": media_id}

    posted = rec.get("at")
    if posted:
        age = now - dt.datetime.fromisoformat(posted)
        row["age_h"] = round(age.total_seconds() / 3600, 1)

    try:
        info = ig.media_info(tok, media_id)
        row["media_type"] = info.get("media_type")
        row["product"] = info.get("media_product_type")
    except RuntimeError as e:
        # A deleted post 404s here. Record that it is gone rather than dropping
        # the row — "this post no longer exists" is itself a measurement.
        row["error"] = str(e)[:160]
        _append(row)
        return row

    wanted = (ig.REEL_METRICS if row.get("media_type") == "VIDEO"
              else ig.PHOTO_METRICS)
    got = None
    while wanted and got is None:
        try:
            got = ig.insights(tok, media_id, wanted)
        except RuntimeError as e:
            # One unsupported metric fails the whole request, and Meta changes
            # which are supported without warning. Drop the last one and retry
            # rather than losing the entire reading.
            row.setdefault("dropped", []).append(wanted[-1])
            wanted = wanted[:-1]
            if not wanted:
                row["error"] = str(e)[:160]
    row.update(got or {})
    _append(row)
    return row


def pull_all():
    tok, uid = T.current()
    led = _ledger()
    now = dt.datetime.now(dt.timezone.utc)
    n = 0
    for sid, rec in led.items():
        r = pull_one(tok, sid, rec, now)
        if r is None:
            continue
        n += 1
        if "error" in r:
            print(f"  {sid:<18} !! {r['error'][:70]}")
        else:
            print(f"  {sid:<18} views={r.get('views','?'):<7} reach={r.get('reach','?'):<7} "
                  f"likes={r.get('likes','?'):<4} shares={r.get('shares','?'):<4} "
                  f"saved={r.get('saved','?')}")
    print(f"\n  {n} posts -> {SERIES}  ({len(_rows())} rows total)")


def show():
    rows = _rows()
    if not rows:
        print("no readings yet — run `python stats.py` first")
        return
    latest = {}
    for r in rows:
        latest[r["id"]] = r
    led = _ledger()
    order = sorted(latest.values(), key=lambda r: -(r.get("views") or 0))

    print(f"{'post':<18}{'posted':<12}{'views':>8}{'reach':>8}{'likes':>7}"
          f"{'shar':>6}{'save':>6}{'per 1k':>8}")
    print("-" * 73)
    for r in order:
        if r.get("error"):
            print(f"{r['id']:<18}{'—':<12}{'gone':>8}")
            continue
        posted = (led.get(r["id"], {}).get("at") or "")[:10]
        v = r.get("views") or 0
        sh, sv = r.get("shares") or 0, r.get("saved") or 0
        # shares+saves per 1,000 views: the only number here that says anything
        # about the CONTENT rather than about how far the algorithm pushed it
        per = f"{(sh + sv) / v * 1000:.1f}" if v else "—"
        print(f"{r['id']:<18}{posted:<12}{v:>8}{r.get('reach') or 0:>8}"
              f"{r.get('likes') or 0:>7}{sh:>6}{sv:>6}{per:>8}")
    print("\n  'per 1k' = (shares + saves) per 1,000 views.")
    print(f"  {len(latest)} posts, {len(rows)} readings. Treat any pattern under")
    print("  ~40 posts as a hunch, not a finding.")


def curve(sid):
    rows = [r for r in _rows() if r["id"] == sid]
    if not rows:
        print(f"no readings for {sid}")
        return
    print(f"{sid}\n{'age_h':>8}{'views':>9}{'reach':>9}{'shares':>8}{'saved':>7}")
    for r in rows:
        print(f"{r.get('age_h', 0):>8.1f}{r.get('views') or 0:>9}"
              f"{r.get('reach') or 0:>9}{r.get('shares') or 0:>8}{r.get('saved') or 0:>7}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true", help="latest reading per post")
    ap.add_argument("--curve", metavar="ID", help="every reading for one post")
    ap.add_argument("--post", metavar="ID", help="pull one post only")
    a = ap.parse_args()

    if a.show:
        show()
    elif a.curve:
        curve(a.curve)
    elif a.post:
        tok, _ = T.current()
        led = _ledger()
        if a.post not in led:
            sys.exit(f"{a.post} is not in {LEDGER.name}")
        r = pull_one(tok, a.post, led[a.post], dt.datetime.now(dt.timezone.utc))
        print(json.dumps(r, indent=1, ensure_ascii=False))
    else:
        pull_all()
