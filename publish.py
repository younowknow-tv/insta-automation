#!/usr/bin/env python3
"""Reel Factory — publish a rendered MP4 to Instagram Reels.

    python publish.py --login <short-lived-token>   # once, then never again
    python publish.py --check                       # verify creds + quota
    python publish.py 01-samosa --dry-run           # host + build container, stop
    python publish.py 01-samosa                     # publish for real
    python publish.py --card shabd-shampoo          # publish a static card / carousel

Renders come from make_video.py; this only ships what is already in output/.
"""
import argparse, json, re, subprocess, sys, datetime as dt
from pathlib import Path
from pipeline import config as C
from pipeline.publish import token as T, host, instagram as ig
from pipeline.qc import qc

LEDGER = C.ASSETS / "published.json"
CAPTION_MAX = 2200
COMMENT_MAX = 2200


def _ledger():
    return json.loads(LEDGER.read_text()) if LEDGER.exists() else {}


def _record(sid, **row):
    l = _ledger(); l[sid] = row; LEDGER.write_text(json.dumps(l, indent=1, ensure_ascii=False))


def caption_for(spec):
    body = spec["caption"].strip()
    tags = " ".join(spec.get("hashtags", []))
    full = f"{body}\n\n{tags}".strip()
    if len(full) > CAPTION_MAX:
        raise RuntimeError(f"caption {len(full)} chars, over Instagram's {CAPTION_MAX}")
    return full


PROVIDERS = {"pexels": "Pexels", "pixabay": "Pixabay"}


def broll_credit(sid):
    """Credit only the stock providers this video actually used.

    Pexels' API guidelines ask for credit where practical. The channel already
    pins its sources, so the b-roll line rides along in the same comment.
    """
    if not C.LEDGER.exists():
        return ""
    assets = json.loads(C.LEDGER.read_text()).get("assets", {})
    used = {uid.split(":")[0] for f, uid in assets.items() if f.startswith(f"{sid}-")}
    names = [PROVIDERS[p] for p in sorted(used) if p in PROVIDERS]
    return f"B-roll: {' · '.join(names)}" if names else ""


def commons_credits(sid):
    """CC BY / BY-SA files oblige us to name creator and licence. Museum material
    is credited in full; stock only needs the blanket provider line."""
    if not C.LEDGER.exists():
        return []
    creds = json.loads(C.LEDGER.read_text()).get("credits", {})
    return [v for f, v in sorted(creds.items()) if f.startswith(f"{sid}-")]


def caption_with_credits(sid, spec):
    """The caption exactly as posted: body, hashtags, and — when CC BY or CC BY-SA
    material is used — a pointer line naming the licence family.

    Shared by pack.py (notes for hand-posting) and publish_one (the API). The
    attribution line used to live only in pack.py, so an API post would have
    silently dropped a licence obligation that a hand post carried.
    """
    cap = caption_for(spec)
    must = [v for v in commons_credits(sid) if "cc by" in v.lower()]
    if must:
        lic = {m.group(1) for v in must for m in [re.search(r"\(([^)]+)\), via", v)] if m}
        fam = sorted({"CC BY-SA" if "by-sa" in l.lower() else "CC BY" for l in lic})
        cap += f"\n\nचित्र: Wikimedia Commons ({' / '.join(fam)}) · पूरी सूची पिन किए कमेंट में"
    if len(cap) > CAPTION_MAX:
        raise RuntimeError(f"caption {len(cap)} chars, over Instagram's {CAPTION_MAX}")
    return cap


def source_comment(sid, spec):
    """The pinned comment: the story's sources, then every required credit."""
    body = spec["pinned_comment"].strip()
    parts = [body]
    credit = broll_credit(sid)
    if credit:
        parts.append(credit)
    cc = commons_credits(sid)
    if cc:
        parts.append("\n".join(cc))
    full = "\n\n".join(parts)
    if len(full) > COMMENT_MAX:
        raise RuntimeError(f"source comment {len(full)} chars, over Instagram's {COMMENT_MAX}")
    return full


RELEASE = C.ASSETS / "release.json"


def _staged(sid):
    """-> the staging manifest row for sid, or None. Written by `factory.py stage`."""
    if not RELEASE.exists():
        return None
    return json.loads(RELEASE.read_text()).get(sid)


def preflight(sid, source="local"):
    """Hard gates. Everything that can fail cheaply fails here, before any upload.

    source="release" is the cloud path: there is no output/ on a runner, so the
    local-file gate and ffprobe QC cannot run. They are not skipped — they ran
    on this Mac at staging time and the verdict is recorded in the manifest.
    A reel reaches the manifest only by passing QC, so an absent or
    QC-failing row is a refusal, not a shrug.
    """
    spec_path = C.SCRIPTS / f"{sid}.json"
    if not spec_path.exists():
        raise RuntimeError(f"no script {spec_path}")
    spec = json.loads(spec_path.read_text())

    # The non-negotiable from CLAUDE.md: no source, no publish. This one is
    # checked from the script, so it holds identically in the cloud.
    if not spec.get("pinned_comment", "").strip():
        raise RuntimeError(f"{sid} has no pinned_comment — hard QC fail, not publishing")

    if sid in _ledger():
        raise RuntimeError(f"{sid} already published ({_ledger()[sid]['at']}) — "
                           f"delete its row from {LEDGER.name} to force a repost")

    if source == "release":
        row = _staged(sid)
        if not row:
            raise RuntimeError(f"{sid} is not staged — run `factory.py stage` on the Mac")
        if row.get("qc") != "pass":
            raise RuntimeError(f"{sid} staged with qc={row.get('qc')!r} — not publishing")
        if not row.get("url"):
            raise RuntimeError(f"{sid} staged with no url")
        print(f"  staged  {row['seconds']}s  {row['mb']}MB  (QC passed "
              f"{row['staged_at'][:10]} on the Mac)")
        return spec, None

    # pack.py moves a reel into output/<id>/ — that FINISHED file is what gets posted
    mp4 = next((c for c in (C.OUTPUT / sid / f"{sid}.mp4", C.OUTPUT / f"{sid}.mp4") if c.exists()), None)
    if mp4 is None:
        raise RuntimeError(f"no rendered mp4 for {sid} — run: python make_video.py {sid}")
    dur, mb, fails = qc(mp4)
    if fails:
        raise RuntimeError(f"{sid} fails QC: {'; '.join(fails)}")
    print(f"  QC pass  {dur:.1f}s  {mb:.1f}MB")
    return spec, mp4


def check():
    ok = True
    for name, val in (("IG_APP_ID", C.IG_APP_ID), ("IG_APP_SECRET", C.IG_APP_SECRET)):
        print(f"{name:16s}{'set' if val else 'MISSING — see .env.example'}")
        ok &= bool(val)
    try:
        tok, uid = T.current()
        print(f"{'token':16s}ok, {T.days_left():.0f} days left  (user {uid})")
        print(f"{'quota':16s}{ig.quota(tok, uid)} posts used of 100 in the last 24h")
    except Exception as e:
        print(f"{'token':16s}{e}")
        ok = False
    if C.VIDEO_HOST == "github":
        print(f"{'PUBLISH_REPO':16s}{C.PUBLISH_REPO or 'MISSING — needed for VIDEO_HOST=github'}")
        ok &= bool(C.PUBLISH_REPO)
    print("\n" + ("ready to publish" if ok else "not ready — fix the lines above"))
    return ok


CARDS = C.ROOT / "content" / "cards"
STATIC = C.OUTPUT / "static"


def _jpeg(png):
    """Instagram's photo endpoint takes JPEG only; cards are authored as PNG."""
    out = png.with_suffix(".jpg")
    subprocess.run([C.FFMPEG, "-y", "-loglevel", "error", "-i", str(png),
                    "-q:v", "3", str(out)], check=True)
    return out


def card_slides(cid):
    """The PNGs cards.py produced, in slide order."""
    single = STATIC / f"{cid}.png"
    if single.exists():
        return [single]
    many = sorted(STATIC.glob(f"{cid}-[0-9].png"))
    if not many:
        raise RuntimeError(f"no card images for {cid} — run: python cards.py {cid}")
    return many


def publish_card(cid, dry=False, comment=True):
    """Post a card as a photo, or several as a carousel. Same ledger, same credits."""
    print(f"\n=== publishing card {cid} ===")
    spec_path = CARDS / f"{cid}.json"
    if not spec_path.exists():
        raise RuntimeError(f"no card spec {spec_path}")
    spec = json.loads(spec_path.read_text())
    if cid in _ledger():
        raise RuntimeError(f"{cid} already published ({_ledger()[cid]['at']}) — "
                           f"delete its row from {LEDGER.name} to force a repost")
    pngs = card_slides(cid)
    print(f"  {len(pngs)} slide(s)")
    cap = caption_with_credits(cid, spec)
    tok, uid = T.current()

    urls = [host.public_url(_jpeg(p)) for p in pngs]
    if len(urls) == 1:
        container = ig.image_container(tok, uid, urls[0], caption=cap)
    else:
        kids = [ig.image_container(tok, uid, u, carousel_item=True) for u in urls]
        container = ig.carousel_container(tok, uid, kids, cap)
    try:
        ig.wait(tok, container)
    except Exception as e:                      # photo containers are usually instant
        print(f"  (status check skipped: {e})")

    if dry:
        print("  --dry-run: container built, stopping before publish")
        return None

    media_id = ig.publish(tok, uid, container)
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    _record(cid, media_id=media_id, permalink=None, comment_id=None, at=now,
            pinned=False, how="publish.py --card")
    print(f"  PUBLISHED media_id {media_id} (recorded)")

    try:
        link = ig.permalink(tok, media_id)
    except Exception as e:
        link = None
        print(f"  !! permalink lookup failed ({e}) — the post IS live")
    print(f"  permalink {link}")

    src = source_comment(cid, spec) if spec.get("pinned_comment") else ""
    cmt = None
    if comment and src:
        cmt = ig.comment(tok, media_id, src)
        print(f"  source comment {cmt}")
    _record(cid, media_id=media_id, permalink=link, comment_id=cmt, at=now,
            pinned=False, how="publish.py --card")

    if cmt:
        print(f"\n  ACTION REQUIRED — pin the source comment by hand:\n    {link}")
    elif src:
        print(f"\n  Comment NOT posted. Post this, then pin it:\n{src}")
    else:
        print("\n  No comment needed — the source line is printed on the card itself.")
    return media_id


def publish_one(sid, dry=False, video_url=None, comment=True, source="local"):
    print(f"\n=== publishing {sid} ===")
    spec, mp4 = preflight(sid, source=source)
    tok, uid = T.current()
    cap = caption_with_credits(sid, spec)
    how = "publish.py --source=release" if source == "release" else "publish.py"

    if video_url:
        url = video_url
    elif source == "release":
        url = _staged(sid)["url"]
        # Meta fetches this URL itself and reports only that the container
        # failed. Checking first turns "container ERROR" into a sentence that
        # names the cause, and catches an asset deleted off the release since
        # staging — the one way the manifest can lie.
        if not host._reachable(url):
            raise RuntimeError(f"staged url is not reachable, Meta will fail too:\n  {url}")
        print(f"  hosted {url}")
    else:
        url = host.public_url(mp4)
    cid = ig.container(tok, uid, url, cap)
    ig.wait(tok, cid)

    if dry:
        print("  --dry-run: container built and ready, stopping before publish")
        return None

    media_id = ig.publish(tok, uid, cid)
    # Record FIRST. Everything below can fail, and by now the reel is LIVE — an
    # unrecorded live reel would be posted a second time on retry.
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    _record(sid, media_id=media_id, permalink=None, comment_id=None, at=now,
            pinned=False, how=how)
    print(f"  PUBLISHED media_id {media_id} (recorded)")

    try:
        link = ig.permalink(tok, media_id)
    except Exception as e:
        link = None
        print(f"  !! permalink lookup failed ({e}) — the reel IS live")
    print(f"  permalink {link}")

    src = source_comment(sid, spec)
    cmt = None
    if comment:
        cmt = ig.comment(tok, media_id, src)
        print(f"  source comment {cmt}")
    _record(sid, media_id=media_id, permalink=link, comment_id=cmt, at=now,
            pinned=False, how=how)

    if cmt:
        print(f"\n  ACTION REQUIRED — pin the source comment by hand:\n    {link}")
    else:
        print(f"\n  Comment NOT posted (--no-comment). Post this on the reel, then pin it:\n{src}")
    return media_id


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("script_id", nargs="?")
    ap.add_argument("--login", metavar="SHORT_LIVED_TOKEN")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--video-url", help="skip hosting, use this public URL")
    ap.add_argument("--source", choices=("local", "release"), default="local",
                    help="'release' publishes from the staged URL with no local "
                         "mp4 — the cloud path; QC is read from the manifest")
    ap.add_argument("--card", action="store_true",
                    help="the id is a static card in content/cards/, not a reel")
    ap.add_argument("--no-comment", action="store_true",
                    help="publish without posting the source comment (you post and pin it)")
    a = ap.parse_args()

    if a.login:
        print(f"logged in as @{T.bootstrap(a.login)} — token good for 60 days, "
              f"auto-refreshed on every publish")
        sys.exit(0)
    if a.check:
        sys.exit(0 if check() else 1)
    if not a.script_id:
        ap.error("give a script id, --login, or --check")
    try:
        if a.card:
            publish_card(a.script_id, dry=a.dry_run, comment=not a.no_comment)
        else:
            publish_one(a.script_id, dry=a.dry_run, video_url=a.video_url,
                        comment=not a.no_comment, source=a.source)
    except Exception as e:
        print(f"\nFAILED: {e}")
        sys.exit(1)
