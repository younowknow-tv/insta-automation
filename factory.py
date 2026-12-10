#!/usr/bin/env python3
"""Reel Factory — the unattended loop: queue, parking lot, posting window, board.

    python factory.py board              # serve the board at localhost:8787
    python factory.py post               # the 9pm IST job (cron calls this)
    python factory.py post --id 25-amsterdam   # the board's Post now, by hand
    python factory.py post --cloud       # the Actions path: staged clean reels only
    python factory.py fill               # render + stage everything scripted
    python factory.py stage              # pre-upload the bank, record QC + URL
    python factory.py pinned 17-mirch    # record that you pinned its comment
    python factory.py queue              # print the queue as text
    python factory.py token              # check the IG token, act if it is low
    python factory.py token --refresh    # refresh it now, whatever the expiry
    python factory.py park 25-amsterdam --reason "sex-and-society"
    python factory.py approve 25-amsterdam
    python factory.py deny 25-amsterdam

STATES
------
    scripted -> rendered -> ready ------------> posted
                         \\-> parked -> approved -> posted
                                     \\-> denied

`ready` posts itself. `parked` never does, no matter how long it waits — it
needs a human decision first, taken on the board or with `approve`/`deny`.

WHAT GETS PARKED
----------------
Set by PARK_RULES below, and the standing instruction is wider than the rules:
park anything that looks like it needs a second pair of eyes. The cost of
parking something unnecessarily is that Gaurav clicks a button. The cost of
auto-posting something that should not have gone out is a strike on a Creator
account — and the API app, and therefore this whole pipeline, dies with that
account. Those costs are not close, so when in doubt, park it.

THE POSTING WINDOW
------------------
Every other day at 9pm IST. If the machine was asleep, the slot is MISSED, not
made up: posting a reel at 4am IST to an Indian audience wastes it. The miss is
written to the run ledger so the board can show it rather than it looking like
nothing happened.
"""
import argparse, datetime as dt, json, os, re, subprocess, sys, threading, time
from pathlib import Path
from zoneinfo import ZoneInfo

from pipeline import config as C
from pipeline.publish import token as T, host, instagram as ig

IST = ZoneInfo("Asia/Kolkata")
QUEUE = C.ASSETS / "queue.json"
RUNS = C.ASSETS / "runs.jsonl"
PUBLISHED = C.ASSETS / "published.json"
SERIES = C.ASSETS / "insights.jsonl"
SCRIPTS = C.SCRIPTS
BOARD_PORT = 8787

# Post only inside this window, IST. Outside it the slot is logged as missed.
WINDOW = (21, 0), (23, 30)
MIN_HOURS_BETWEEN = 40          # "every other day", with slack for a late run
BANK_FLOOR = 3                  # below this the board shouts
# Counted in DAYS, not reels: 3 reels sounds like 3 days and is actually 5, and
# the number that matters is how long this survives with the laptop shut.
# A week is the trigger Gaurav asked for — below it, the next open lid is when
# new scripts have to get written.
RUNWAY_WARN_DAYS = 7
WATCH = C.ASSETS / "token_watch.json"   # throttle state for the token watchdog
WATCH_EVERY = 1800              # seconds between token checks while the board is up

# Themes and words that always park. Deliberately broad — see the docstring.
PARK_THEMES = {"sex-and-society", "body-and-science", "mythology-and-ritual"}
# A token is a run of ASCII letters/digits or Devanagari — and the Devanagari
# range must include the matras (U+093E onwards), which is exactly what \w drops.
SPLIT = re.compile(r"[^0-9a-zऀ-ॿ]+")
PARK_WORDS = ("sex", "red light", "लिंग", "यौन", "वेश्या", "देह", "शरीर",
              "मृत्यु", "धर्म", "जाति", "शराब", "ड्रग", "नशा")


def _load(p, default):
    return json.loads(p.read_text()) if p.exists() else default


def _save(p, obj):
    p.write_text(json.dumps(obj, indent=1, ensure_ascii=False))


def _log(**row):
    row["at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    with RUNS.open("a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _runs():
    if not RUNS.exists():
        return []
    return [json.loads(l) for l in RUNS.read_text().splitlines() if l.strip()]


def why_park(spec):
    """-> a reason string, or None. Erring towards parking is the point.

    The `review` field on the script comes FIRST and is the real mechanism.
    Everything below it is a backstop. Learned the hard way: 25-amsterdam, a
    reel about sex work, came out `ready` because it was filed under
    money-and-trade and written with euphemism, so neither the theme list nor
    the word list caught it. A heuristic cannot be the thing standing between
    an unattended poster and a sensitive topic — whoever writes the script has
    to be able to say so outright.
    """
    if spec.get("review"):
        return str(spec["review"])
    if spec.get("theme") in PARK_THEMES:
        return f"theme '{spec['theme']}' needs a look"
    blob = " ".join([spec.get("title_hi", ""), spec.get("title_en", ""),
                     spec.get("caption", "")] +
                    [b.get("line", "") for b in spec.get("beats", [])]).lower()
    # Match at word starts, not anywhere inside a word. A plain substring test
    # parked the Bluetooth reel because जेलिंग — Jelling, the Danish town with
    # Harald's runestone — contains लिंग. प्रजाति (species) would have tripped
    # जाति the same way. Over-parking is cheap once; a parking lot full of
    # false alarms teaches you to rubber-stamp it, and then a real one rides
    # through on the same click.
    # Split on separators rather than tokenising with \w+: Python's \w leaves
    # out Unicode combining marks, so re.findall(r"\w+") shears the matras off
    # Devanagari and turns लिंग into ['ल', 'ग']. Every keyword test then fails
    # silently — the net reports clean because it never saw a whole word.
    tokens = [t for t in SPLIT.split(blob) if t]
    for w in PARK_WORDS:
        w = w.lower()
        hit = (w in blob) if " " in w else any(t.startswith(w) for t in tokens)
        if hit:
            return f"mentions '{w}'"
    return None


def sync():
    """Fold every script on disk into the queue, and mark what is rendered."""
    q = _load(QUEUE, {})
    pub = _load(PUBLISHED, {})
    for f in sorted(SCRIPTS.glob("*.json")):
        spec = json.loads(f.read_text())
        sid = spec["id"]
        row = q.setdefault(sid, {"added": dt.datetime.now(IST).isoformat()})
        row["theme"] = spec.get("theme", "?")
        row["title"] = spec.get("title_hi") or spec.get("title_en", sid)
        # pack.py moves a finished reel into output/<id>/, so a bank reel has
        # no loose mp4 at the top level. Checking only the top level marked the
        # whole bank as unrendered.
        # ...and a staged reel counts as rendered even with no local file at
        # all. output/ is gitignored, so on a cloud runner every reel looked
        # unrendered and the bank read as empty. The manifest is committed and
        # says the same thing the file does: there is a finished MP4, it passed
        # QC, and here is the URL Meta will fetch it from.
        rendered = ((C.OUTPUT / f"{sid}.mp4").exists()
                    or (C.OUTPUT / sid / f"{sid}.mp4").exists()
                    or sid in _load(RELEASE, {}))

        # The six earliest posts went out before the API path and carry no
        # media_id. They are still posted; absence of an id is not absence of
        # a post.
        if sid in pub:
            row["state"] = "posted"
            row["permalink"] = pub[sid].get("permalink", "")
            row["pinned"] = pub[sid].get("pinned", False)
            row["tracked"] = bool(pub[sid].get("media_id"))
        elif row.get("state") in ("parked", "approved", "denied"):
            pass                                   # a human decided; leave it
        elif not rendered:
            row["state"] = "scripted"
        else:
            reason = why_park(spec)
            if reason:
                row["state"] = "parked"
                row["reason"] = reason
            else:
                row["state"] = "ready"

    # Decisions are replayed from the run ledger, not just held in queue.json.
    # Deleting that file to rebuild the queue silently threw away a Deny that
    # Gaurav had already clicked. A human decision is the most expensive data
    # in this system; it must survive losing the file that caches it.
    for ev in _runs():
        if ev.get("action") in ("approved", "denied") and ev.get("id") in q:
            row = q[ev["id"]]
            if row.get("state") in ("parked", "ready", "approved", "denied"):
                row["state"] = ev["action"]
                row["decided_at"] = ev["at"]
    _save(QUEUE, q)
    return q


def set_state(sid, state, reason=None):
    q = _load(QUEUE, {})
    if sid not in q:
        sys.exit(f"{sid} is not in the queue — run `factory.py queue` first")
    again = q[sid].get("state") == state
    q[sid]["state"] = state
    if reason:
        q[sid]["reason"] = reason
    q[sid]["decided_at"] = dt.datetime.now(IST).isoformat()
    _save(QUEUE, q)
    # sync() rebuilds the queue by replaying this ledger, so every row here is
    # read back as a decision. Re-affirming a state is not a new decision, and
    # logging it again just prints the same line twice on the board.
    if not again:
        _log(action=state, id=sid, reason=reason)
    return q[sid]


def video_path(sid):
    """pack.py moves a finished reel into output/<id>/, so look in both."""
    for c in (C.OUTPUT / f"{sid}.mp4", C.OUTPUT / sid / f"{sid}.mp4"):
        if c.exists():
            return c
    return None


def mark_pinned(sid):
    """The API cannot pin a comment, so Gaurav does it by hand and tells the
    board. Without this the 'needs pinning' count could only ever go up."""
    pub = _load(PUBLISHED, {})
    if sid in pub:
        pub[sid]["pinned"] = True
        _save(PUBLISHED, pub)
        _log(action="pinned", id=sid)


def bank(q=None):
    """Reels that may post themselves, oldest first."""
    q = q or _load(QUEUE, {})
    return sorted([s for s, r in q.items() if r.get("state") in ("ready", "approved")])


def cloud_bank(q=None):
    """The bank an unattended runner may post from. Narrower than bank().

    Two filters, and the first is a standing instruction made structural:

    1. why_park() is RE-RUN against the script, not read off the queue state.
       Excluding state 'parked' is not enough — an approved reel's state is
       'approved', so 29-virya would sail through. Re-running the predicate
       means a decision file arriving in the cloud later cannot widen what the
       cloud will post. "Never post it unattended, I will always approve
       first" stops being a procedure and becomes a thing the runner has no
       path to do.
    2. It must be staged. No manifest row, no URL, nothing to hand Meta.
    """
    q = q or _load(QUEUE, {})
    man = _load(RELEASE, {})
    out = []
    for sid in bank(q):
        f = SCRIPTS / f"{sid}.json"
        if not f.exists() or why_park(json.loads(f.read_text())):
            continue
        if sid in man:
            out.append(sid)
    return out


def _live_gap():
    """Hours since the newest post ON THE ACCOUNT. -> (hours, note).

    The ledger is not a shared clock. The Mac writes an uncommitted
    published.json; the cloud reads the committed one. Both fire at 21:00 IST,
    neither sees the other's write, and both conclude the 40-hour floor has
    passed — two reels in one night. The account is the only state both can
    see, so the floor is checked against it.
    """
    try:
        tok, uid = T.current()
        when, link = ig.latest_post(tok, uid)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    if when is None:
        return 1e9, "account has no posts"
    hrs = (dt.datetime.now(dt.timezone.utc) - when).total_seconds() / 3600
    return hrs, f"{hrs:.0f}h ago, {link}"


def _in_window(now):
    (h1, m1), (h2, m2) = WINDOW
    start = now.replace(hour=h1, minute=m1, second=0, microsecond=0)
    end = now.replace(hour=h2, minute=m2, second=0, microsecond=0)
    return start <= now <= end


def _hours_since_last_post():
    """Newest of: a posted run, or a timestamp in the publish ledger.

    The run ledger starts empty, and every post made before this file existed
    lives only in published.json. Reading runs alone made a channel with 20
    posts look like it had never posted anything.
    """
    stamps = [r["at"] for r in _runs() if r.get("result") == "posted"]
    stamps += [v["at"] for v in _load(PUBLISHED, {}).values() if v.get("at")]
    if not stamps:
        return 1e9
    last = max(dt.datetime.fromisoformat(t) for t in stamps)
    return (dt.datetime.now(dt.timezone.utc) - last).total_seconds() / 3600


LOCAL = dt.datetime.now().astimezone().tzinfo


def _firing_times(days=16):
    """When the post job actually gets a chance, as IST datetimes.

    launchd fires it on LOCAL clock times (see AGENTS), which drift an hour
    against IST twice a year with US daylight saving. Projecting from the IST
    window instead would show the wrong time for half the year.
    """
    today = dt.datetime.now(LOCAL).replace(second=0, microsecond=0)
    for d in range(days):
        for c in AGENTS["post"]["cal"]:
            t = (today + dt.timedelta(days=d)).replace(
                hour=c["Hour"], minute=c["Minute"])
            yield t.astimezone(IST)


def next_slots(q=None, n=5):
    """-> [(sid, when_IST), ...]: when each banked reel is projected to post.

    This replays the real loop rather than assuming "every other day": walk
    the job's actual firing times, drop the ones post() would refuse, and hand
    the survivors to the bank in order. That way the board cannot claim a date
    the scheduler would not honour.
    """
    q = q or _load(QUEUE, {})
    ids = bank(q)
    if not ids:
        return []
    now = dt.datetime.now(IST)
    gap = _hours_since_last_post()
    last = None if gap > 1e6 else now - dt.timedelta(hours=gap)
    out = []
    for fire in _firing_times():
        if fire <= now or not _in_window(fire):
            continue
        if last and (fire - last).total_seconds() / 3600 < MIN_HOURS_BETWEEN:
            continue
        out.append((ids[len(out)], fire))
        last = fire
        if len(out) >= min(n, len(ids)):
            break
    return out


def _when(t):
    """'tonight 10:00pm IST' — a date he can check against his own evening."""
    days = (t.date() - dt.datetime.now(IST).date()).days
    word = {0: "tonight", 1: "tomorrow"}.get(days) or f"{t:%a %-d %b}"
    return f"{word} {t:%-I:%M%p}".replace("AM", "am").replace("PM", "pm") + " IST"


# Post now runs on a thread, so the single-threaded board does not freeze for
# the 30-60s an upload takes. One at a time: a double click must not double post.
_INFLIGHT = {"id": None, "since": None}


def post_now(sid):
    """-> (ok, note). Post one reel immediately, ignoring window and floor.

    Still refuses anything not in the bank: `parked` means a human has not
    decided yet, and a button on a board is not that decision.
    """
    import threading
    if _INFLIGHT["id"]:
        return False, f"already posting {_INFLIGHT['id']}"
    q = sync()
    if sid not in bank(q):
        return False, f"{sid} is '{q.get(sid, {}).get('state', 'unknown')}'"
    _INFLIGHT.update(id=sid, since=dt.datetime.now(IST).isoformat())

    def run():
        try:
            post(force=True, only=sid)
        finally:
            _INFLIGHT.update(id=None, since=None)

    threading.Thread(target=run, daemon=True).start()
    return True, sid


def _why(r):
    """The message a human needs out of a failed run, not whichever stream
    happened to be non-empty.

    `r.stderr or r.stdout` looked reasonable and was wrong: urllib3 prints a
    LibreSSL warning to stderr on this Python, so stderr was never empty and
    the real error was thrown away every time. The first unattended post
    failure recorded nothing but that warning.
    """
    noise = ("NotOpenSSLWarning", "warnings.warn", "urllib3/__init__.py")
    lines = [l.strip() for l in (r.stdout + "\n" + r.stderr).splitlines()
             if l.strip() and not any(n in l for n in noise)]
    loud = [l for l in lines if l.startswith("FAILED") or "rror" in l]
    return ((loud or lines or ["no output"])[-1])[:300]


def post(force=False, dry=False, only=None, cloud=False):
    """The scheduled job. `only` is the board's Post now: one named reel, now.

    cloud=True is the GitHub Actions path: no output/ on the runner, a bank
    narrowed to clean staged reels, and the posting floor checked against the
    account rather than a ledger the two schedulers do not share.
    """
    now = dt.datetime.now(IST)
    q = sync()
    ready = cloud_bank(q) if cloud else bank(q)

    if only:
        if only not in ready:
            state = q.get(only, {}).get("state", "not in the queue")
            _log(action="post", result="refused", id=only,
                 reason=f"state is '{state}'; only ready/approved reels post")
            print(f"  refused: {only} is '{state}'")
            return "refused"
        force, ready = True, [only]       # Post now means this one, now

    if not force and not _in_window(now):
        _log(action="post", result="missed",
             reason=f"ran at {now:%H:%M} IST, window is "
                    f"{WINDOW[0][0]:02d}:{WINDOW[0][1]:02d}-{WINDOW[1][0]:02d}:{WINDOW[1][1]:02d}")
        print(f"  missed: {now:%H:%M} IST is outside the posting window")
        return "missed"

    gap = _hours_since_last_post()
    # Fold in what the account itself says. min() is the conservative fold: if
    # EITHER the ledger or Instagram has seen a recent post, stand down. The
    # two schedulers run a week in parallel and cannot see each other's
    # ledger, so this is the only thing standing between them and a double
    # post on the same night.
    if not force:
        live, note = _live_gap()
        if live is None:
            # The cloud is the backup and a skipped cloud post costs a day, so
            # it refuses rather than guess. The Mac is the primary, has always
            # run off its own ledger, and keeps doing so with a warning.
            if cloud:
                _log(action="post", result="skipped", where="cloud",
                     reason=f"cannot read the account to check the floor — {note}")
                print(f"  skipped: cannot verify last post — {note}")
                return "blocked"
            print(f"  !! could not check the account ({note}); using the local ledger")
        else:
            if live < gap:
                print(f"  account says the last post was {live:.0f}h ago "
                      f"(ledger said {gap:.0f}h)")
            gap = min(gap, live)

    if not force and gap < MIN_HOURS_BETWEEN:
        _log(action="post", result="skipped", **({"where": "cloud"} if cloud else {}),
             reason=f"only {gap:.0f}h since the last post, floor is {MIN_HOURS_BETWEEN}h")
        print(f"  skipped: last post was {gap:.0f}h ago")
        return "skipped"

    if not ready:
        parked = [s for s, r in q.items() if r.get("state") == "parked"]
        if cloud:
            held = [s for s in bank(q) if s not in cloud_bank(q)]
            _log(action="post", result="empty", where="cloud",
                 reason=f"nothing clean and staged; {len(held)} held for the Mac")
            print(f"  nothing the cloud may post. {len(held)} held for the Mac: "
                  f"{', '.join(held) or '—'}")
            return "empty"
        _log(action="post", result="empty",
             reason=f"nothing ready; {len(parked)} parked awaiting approval")
        print(f"  nothing to post. {len(parked)} parked: {', '.join(parked) or '—'}")
        return "empty"

    sid = ready[0]
    if dry:
        print(f"  would post {sid}")
        return "dry"
    # by_hand on the ledger row: a forced post breaks the every-other-day
    # rhythm, and six months from now the gap in the cadence needs an answer.
    mark = {"by_hand": True} if force else {}
    if cloud:
        mark["where"] = "cloud"
    cmd = [sys.executable, "publish.py", sid]
    if cloud:
        cmd.append("--source=release")
    print(f"  posting {sid}{' (by hand)' if force else ''}{' from the release' if cloud else ''}")
    r = subprocess.run(cmd, cwd=str(C.ROOT), capture_output=True, text=True)
    sys.stdout.write(r.stdout[-1200:])
    if r.returncode != 0:
        _log(action="post", result="failed", id=sid, reason=_why(r), **mark)
        print(f"  FAILED {sid}")
        return "failed"
    _log(action="post", result="posted", id=sid, **mark)
    sync()
    return "posted"


# ------------------------------------------------------- token watchdog
# current() refreshes the Instagram token only when a publish happens to run with
# under IG_REFRESH_AT days left. That couples the token's life to posting
# traffic: an empty bank, a QC failure streak or a fortnight of sleep stalls
# refresh too, and the token dies at day 60 with nothing in any log. Same shape
# as the YouTube consent-screen trap. So refresh runs on a clock as well, off the
# board agent, which is alive whenever this Mac is.


def _open_board():
    """Put the board on screen — the nudge that cannot be switched off.

    `open` needs no notification permission and cannot be suppressed by
    Notification Centre, and the board already carries the full warning in its
    banner. Throttled to once a day by the caller: in the warn band this fires
    at most four times before the D-3 auto-refresh makes it moot.
    """
    try:
        subprocess.run(["/usr/bin/open", f"http://localhost:{BOARD_PORT}"],
                       capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"  could not open the board: {e}")


def _push_secrets(seen, st, force=False):
    """Mirror the token and its expiry into the Actions secrets. -> note.

    Pushed on CHANGE, not on a timer — the expiry only moves when a refresh
    happens. Seeding it on the first run matters: the next refresh is due at
    D-3, so a workflow landing before then would otherwise read an empty secret
    and warn about nothing. A failed push is not recorded, so it retries.
    """
    if not C.IG_TOKEN_SECRET:
        return ""
    if not force and seen.get("pushed_expires") == st.get("expires"):
        return ""
    ok1, n1 = host.gh_secret_set(C.IG_TOKEN_SECRET, T.token_value())
    ok2, n2 = host.gh_secret_set(C.IG_EXPIRY_SECRET, st.get("expires") or "")
    if ok1 and ok2:
        seen["pushed_expires"] = st.get("expires")
        _save(WATCH, seen)
        return "; secrets updated"
    return f"; secrets NOT updated — {n1 if not ok1 else n2}"


def token_watch(force=False):
    """Keep the Instagram token alive on a clock. -> the status dict.

        > IG_WARN_AT  (7)   nothing
        <= IG_WARN_AT (7)   say so once a day, take no action
        <= IG_AUTO_AT (3)   refresh unprompted, push it to the Actions secret

    force skips the thresholds and refreshes now. Read-only callers (the board
    renders on every page load) must use T.status() instead — a page view must
    never trigger a refresh.

    Everything reaches Gaurav through the board: _open_board() plus the banner.
    macOS notifications were tried on 2026-12-08 and do not arrive from a CLI or
    daemon context on this machine — `osascript` exits 0, nothing is delivered,
    and Script Editor never even appears in System Settings to be allowed. A
    channel that reports success while delivering nothing is worse than none, so
    it was removed rather than left in as a hopeful no-op.
    """
    st = T.status()
    today = dt.datetime.now(IST).date().isoformat()
    seen = _load(WATCH, {})

    if not st["ok"]:
        if seen.get("warned") != today:
            _open_board()
            _log(action="token", result="broken", reason=st["note"])
            seen["warned"] = today
            _save(WATCH, seen)
        return st

    # The cloud copy is kept current regardless of the thresholds: a healthy
    # local token with a stale secret breaks only the cloud, and silently.
    synced = _push_secrets(seen, st)
    if synced:
        print(f"  token{synced}")

    days = st["days"]
    if days > C.IG_WARN_AT and not force:
        return st

    if days <= C.IG_AUTO_AT or force:
        ok, left, note = T.refresh_now()
        # force: push even when the expiry did not move, because a stale secret
        # with a healthy local token breaks only the cloud, and silently.
        pushed = _push_secrets(seen, T.status(), force=True)
        _log(action="token", result="refreshed" if ok else "refresh-failed",
             reason=f"{note}{pushed}")
        if not ok:
            _open_board()
        seen["refreshed"], seen["warned"] = today, None
        _save(WATCH, seen)
        print(f"  token: {'refreshed' if ok else 'REFRESH FAILED'} — {note}{pushed}")
        return T.status()

    if seen.get("warned") != today:
        _open_board()
        _log(action="token", result="warned", reason=f"{days:.1f} days left")
        seen["warned"] = today
        _save(WATCH, seen)
        print(f"  token: {days:.1f} days left (warned)")
    return st


# ------------------------------------------------- filling the bank
# The bank is the only thing standing between a shut laptop and a dead
# channel: the cloud can post, but it cannot write or render. So the depth of
# the bank IS the number of days this can run unattended, and the board says
# so rather than making him count rows.

WIP = C.ASSETS / "wip.json"
TOKEN_FILE = C.ASSETS / "board_token"


def board_token():
    """-> the board's shared secret, creating it on first use.

    The board can publish to Instagram (`POST /postnow`) and approve a parked
    reel. Before this it accepted either from anyone who could reach the port,
    which was survivable only because the port was on loopback. Reaching it
    from a phone means that is no longer true, so the secret exists.

    Not in git: a secret in a public repo is not a secret. BOARD_TOKEN in the
    environment wins, so the launch agent can carry one if he'd rather.
    """
    env = os.getenv("BOARD_TOKEN", "").strip()
    if env:
        return env
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    import secrets
    tok = secrets.token_urlsafe(32)
    TOKEN_FILE.write_text(tok)
    TOKEN_FILE.chmod(0o600)
    return tok


def runway_days(q=None):
    """-> days of posting the bank covers, at the real cadence.

    MIN_HOURS_BETWEEN, not 24: the floor is 40 hours, so eight banked reels is
    a fortnight, not eight days. Counting in posts rather than days is how a
    bank that looks healthy turns out to be four days deep.
    """
    return len(bank(q)) * MIN_HOURS_BETWEEN / 24


def wip():
    """-> the work-in-progress row, or None. Checks the process is alive.

    A job killed with -9 cannot clear its own flag, and a WORK IN PROGRESS
    sign that outlives the work is worse than none: he leaves the Mac on for
    nothing and learns to ignore the next one. So the sign is only believed
    while its process is.
    """
    row = _load(WIP, None)
    if not row:
        return None
    pid = row.get("pid")
    if pid:
        try:
            os.kill(int(pid), 0)        # signal 0 asks, it does not kill
        except (OSError, ValueError, TypeError):
            return None
    return row


def fill(dry=False):
    """Render, finish, pack and stage everything scripted but not rendered.

    Deliberately NOT `make_video.py --all`: that globs the scripts folder and
    rebuilds all 32, the 21 already posted included. Hours of ffmpeg and a
    Sarvam bill for work already done, and it would overwrite finished reels.
    This renders only what the queue says is unrendered.

    It cannot write new scripts. That is research, sourcing and the editorial
    calls in content/topics.md — "the LLM writes language, never conclusions" —
    so an empty scripted list means the bank cannot be refilled unattended,
    and saying so is the useful output.
    """
    q = sync()
    todo = sorted(s for s, r in q.items() if r.get("state") == "scripted")
    if not todo:
        print(f"  nothing to render. Bank is {len(bank(q))} reels "
              f"({runway_days(q):.0f} days); refilling it needs new scripts.")
        return []
    print(f"  {len(todo)} to render: {', '.join(todo)}")
    if dry:
        return todo
    done = []
    for sid in todo:
        print(f"\n=== {sid} ===")
        for step in (["make_video.py", sid], ["pack.py", sid]):
            r = subprocess.run([sys.executable, *step], cwd=str(C.ROOT))
            if r.returncode != 0:
                # Carry on to the next reel. One bad render must not cost the
                # whole night's work, and the queue records what landed.
                print(f"  FAILED at {step[0]} — skipping {sid}")
                _log(action="render", result="failed", id=sid, reason=step[0])
                break
        else:
            _log(action="render", result="rendered", id=sid)
            done.append(sid)
    if done:
        print()
        stage()
    print(f"\n  rendered {len(done)}/{len(todo)}; bank is now "
          f"{len(bank(sync()))} reels ({runway_days():.0f} days)")
    return done


# -------------------------------------------------- staging for the cloud
# A cloud runner has no output/ — that directory is gitignored and the render
# never leaves this Mac. What it does have is the release the MP4 is already
# hosted on, because Meta will not accept an upload and insists on a URL. So
# "rendered" has to mean something a runner can check, and that is this
# manifest: committed, so the cloud reads it from the checkout, and written
# here, where the file and the QC tooling actually exist.

RELEASE = C.ASSETS / "release.json"


def stage(only=None, requeue=False):
    """Pre-upload banked reels to the release and record them. -> the manifest.

    Only CLEAN reels are staged — anything why_park() flags is skipped even
    when it has been approved. Two reasons, and the second is the real one:
    the cloud may not post them anyway (Gap 2), and staging would put the MP4
    at a public URL before a human had cleared it. 29-virya is approved and
    still not staged, by design; it posts from this Mac.

    QC runs here and the verdict is recorded, because the runner cannot run it
    — ffprobe needs the file. A reel that fails QC is never staged, so the
    cloud cannot reach one.
    """
    from pipeline.qc import qc
    q = sync()
    man = _load(RELEASE, {})
    have = host.release_assets()
    ids = [only] if only else bank(q)
    for sid in ids:
        spec_path = SCRIPTS / f"{sid}.json"
        if not spec_path.exists():
            print(f"  {sid}: no script")
            continue
        spec = json.loads(spec_path.read_text())
        reason = why_park(spec)
        if reason:
            print(f"  {sid}: not staged — {reason}")
            continue
        if sid in man and not requeue and f"{sid}.mp4" in have:
            continue
        mp4 = video_path(sid)
        if not mp4:
            print(f"  {sid}: no local mp4 to stage")
            continue
        dur, mb, fails = qc(mp4)
        if fails:
            print(f"  {sid}: FAILS QC, not staged — {'; '.join(fails)}")
            man.pop(sid, None)
            continue
        url = host.github_release(mp4)
        man[sid] = {"url": url, "asset": mp4.name, "mb": round(mb, 1),
                    "seconds": round(dur, 1), "qc": "pass",
                    "staged_at": dt.datetime.now(dt.timezone.utc).isoformat()}
        print(f"  {sid}: staged  {dur:.1f}s  {mb:.1f}MB")
    _save(RELEASE, man)
    return man


def _remote_ledger():
    """-> published.json as it stands on origin/main, or {}.

    The cloud commits its posts to the ledger on main; this Mac's copy does not
    learn about them until someone pulls. Gaurav checks the board every day and
    pins by hand, so a board blind to cloud posts would miss exactly the reels
    Phase 2 exists to publish.

    Read-only and out-of-tree: `git show` against a ref touches no file and no
    index, so this cannot merge, stash or clobber anything in progress. The
    fetch that keeps the ref current happens in the watchdog loop.
    """
    try:
        r = subprocess.run(["git", "show", "origin/main:assets/published.json"],
                           cwd=str(C.ROOT), capture_output=True, text=True, timeout=20)
        return json.loads(r.stdout) if r.returncode == 0 else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def all_published():
    """Local ledger plus whatever origin/main knows. Local wins on conflict:
    a pin recorded here is newer than a cloud row that never saw it."""
    pub = dict(_remote_ledger())
    pub.update(_load(PUBLISHED, {}))
    return pub


def unpinned_ids():
    """-> [sid] posted but with no pin recorded, oldest first.

    Only posts we can actually link to. The six pre-API ones have no permalink
    and no media id, so listing them forever helps nobody. Counts cloud posts
    too, via origin/main — see _remote_ledger.
    """
    rows = [(v.get("at", ""), s) for s, v in all_published().items()
            if v.get("permalink") and not v.get("pinned")]
    return [s for _, s in sorted(rows)]


def staged(sid=None):
    """-> the manifest, or one row. The cloud's only view of 'rendered'."""
    man = _load(RELEASE, {})
    return man.get(sid) if sid else man


# ---------------------------------------------------------------- the board

def _perf():
    if not SERIES.exists():
        return {}
    latest = {}
    for line in SERIES.read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            latest[r["id"]] = r
    return latest


def board_html():
    q = sync()
    perf = _perf()
    runs = list(reversed(_runs()))[:14]
    pub = _load(PUBLISHED, {})
    ready, parked = bank(q), [s for s, r in q.items() if r.get("state") == "parked"]
    posted = [s for s, r in q.items() if r.get("state") == "posted"]
    # Only posts we can actually link to. The six pre-API ones have no
    # permalink and no media id, so listing them forever helps nobody.
    # NOT filtered to queue members. The queue holds reels from the scripts
    # folder; a published CARD is not in it, so billi-record — posted 17 Nov,
    # never pinned — was being hidden by the very list meant to surface it.
    # Pinning is a hard QC requirement and this list is now the only channel
    # that reports it, so it shows everything with a permalink and no pin.
    unpinned = unpinned_ids()
    gap = _hours_since_last_post()
    due = max(0, MIN_HOURS_BETWEEN - gap)
    busy_id = _INFLIGHT["id"]
    slots = next_slots(q)
    nx_when = _when(slots[0][1]).replace(" IST", "") if slots else "—"
    nx_what = slots[0][0] if slots else "bank is empty"

    def rows_parked():
        if not parked:
            return "<p class=muted>Nothing waiting. The queue posts itself.</p>"
        out = []
        for s in sorted(parked):
            r = q[s]
            # preload=none so ten parked reels do not all start downloading
            # the moment the board opens
            player = (f"<video class=vid controls preload=none "
                      f"src='/video?id={s}'></video>") if video_path(s) else (
                      "<div class='vid muted' style='display:grid;place-items:center'>"
                      "not rendered yet</div>")
            out.append(f"""<div class=card>
              {player}
              <div class=grow><b>{s}</b> <span class=muted>{r.get('theme','')}</span>
                <div>{r.get('title','')}</div>
                <div class=why>parked — {r.get('reason','needs a look')}</div></div>
              <div class=btns>
                <button class=ok onclick="act('{s}','approved')">Approve</button>
                <button class=no onclick="act('{s}','denied')">Deny</button>
              </div></div>""")
        return "\n".join(out)

    def rows_next():
        if not ready:
            return ("<p class=muted>Bank is empty — nothing is scheduled. "
                    "Approve something from the parking lot, or write more.</p>")
        when = dict(next_slots(q, n=len(ready)))
        out = []
        for i, s in enumerate(ready, 1):
            # A reel with no projected slot is one the 16-day projection did
            # not reach. Saying "after the ones above" beats inventing a date.
            slot = _when(when[s]) if s in when else "after the ones above"
            watch = (f"<a href='/video?id={s}' target=_blank>watch</a>"
                     if video_path(s) else "<span class=muted>no file</span>")
            stop = " disabled" if busy_id else ""
            out.append(f"""<div class=card>
              <div class=grow><b>#{i}&nbsp;&nbsp;{s}</b>
                <span class=muted>{q[s].get('theme','')}</span>
                <div>{q[s].get('title','')}</div>
                <div class=slot>{slot}</div></div>
              <div class=btns>{watch}
                <button class=now{stop} onclick="postnow('{s}')">Post now</button>
              </div></div>""")
        return "\n".join(out)

    def rows_pin():
        # Built here rather than inline: an f-string expression cannot contain
        # a backslash on this Python, and the button needs escaped quotes.
        if not unpinned:
            return "<p class=muted>All pinned.</p>"
        out = []
        merged = all_published()
        for s in sorted(unpinned):
            link = merged[s]["permalink"]
            out.append(
                "<div class=card><div><b>" + s + "</b> "
                "<a href='" + link + "' target=_blank>open on Instagram</a></div>"
                "<div class=btns><button class=ok onclick=\"pin('" + s + "')\">"
                "Pinned it</button></div></div>")
        return "\n".join(out)

    def rows_perf():
        if not perf:
            return "<tr><td colspan=6 class=muted>No readings yet — run stats.py</td></tr>"
        rs = sorted([r for r in perf.values() if not r.get("error")],
                    key=lambda r: -(r.get("views") or 0))
        out = []
        for r in rs:
            v = r.get("views") or 0
            sh, sv = r.get("shares") or 0, r.get("saved") or 0
            per = f"{(sh+sv)/v*1000:.1f}" if v else "—"
            out.append(f"<tr><td>{r['id']}</td><td class=n>{v}</td>"
                       f"<td class=n>{r.get('reach') or 0}</td><td class=n>{r.get('likes') or 0}</td>"
                       f"<td class=n>{sh}</td><td class=n>{per}</td></tr>")
        return "\n".join(out)

    def rows_runs():
        if not runs:
            return "<p class=muted>No runs yet.</p>"
        out = []
        for r in runs:
            when = r["at"][:16].replace("T", " ")
            res = r.get("result") or r.get("action")
            cls = {"posted": "ok", "missed": "warn", "empty": "warn",
                   "failed": "bad", "denied": "bad"}.get(res, "")
            out.append(f"<div class=run><span class='tag {cls}'>{res}</span>"
                       f"<span class=muted>{when}</span> {r.get('id','')} "
                       f"<span class=muted>{r.get('reason') or ''}</span>"
                       f"{' <span class=muted>· by hand</span>' if r.get('by_hand') else ''}"
                       f"</div>")
        return "\n".join(out)

    live = ""
    if busy_id:
        live = (f"<div class='alert live'>Posting <b>{busy_id}</b> to Instagram "
                f"now — uploading and polling, usually under a minute. "
                f"This page refreshes itself.</div>")

    warn = ""
    runway = runway_days(q)
    if len(ready) < BANK_FLOOR or runway < RUNWAY_WARN_DAYS:
        empty = (dt.datetime.now(IST)
                 + dt.timedelta(days=runway)).strftime("%a %-d %b")
        warn = (f"<div class=alert>Bank is <b>{len(ready)}</b> reels — "
                f"<b>{runway:.0f} days</b>, dry by {empty}. "
                f"Refilling needs new scripts, which needs this Mac and a "
                f"session: the cloud can post but cannot write.</div>")

    # The sign that says do not shut the lid. Believed only while its process
    # is alive — see wip().
    w = wip()
    wipbox = ""
    if w:
        started = dt.datetime.fromisoformat(w["started"])
        mins = (dt.datetime.now(dt.timezone.utc) - started).total_seconds() / 60
        until = ""
        if w.get("until"):
            until = (" · gives up by "
                     + dt.datetime.fromisoformat(w["until"])
                       .astimezone(IST).strftime("%-I:%M%p").lower())
        wipbox = (f"<div class='alert live'>WORK IN PROGRESS — leave this Mac on."
                  f"<br><b>{w['what']}</b> · running {mins:.0f} min{until}</div>")

    # Read-only: the watchdog thread does the acting. A page load must never
    # trigger a token refresh.
    tok = T.status()
    tok_badge = "--" if not tok["ok"] else f"{tok['days']:.0f}d"
    tokbox = ""
    if not tok["ok"]:
        tokbox = f"<div class='alert bad'>Instagram token: {tok['note']}</div>"
    elif tok["days"] <= C.IG_AUTO_AT:
        # The invariant worth knowing: a successful auto-refresh puts 60 days
        # back on the clock. So seeing the token at or under IG_AUTO_AT here
        # means the refresh already ran and FAILED — this is not "nearly due",
        # it is broken, and it needs hands.
        tokbox = (f"<div class='alert bad'>Instagram token has "
                  f"<b>{tok['days']:.1f} days</b> left and auto-refresh has "
                  f"already failed — a successful one would have reset it to 60. "
                  f"Run <code>python factory.py token --refresh</code> and read "
                  f"the error; if Meta refuses, re-run "
                  f"<code>publish.py --login</code> with a fresh token from the "
                  f"dashboard.</div>")
    elif tok["days"] <= C.IG_WARN_AT:
        tokbox = (f"<div class='alert'>Instagram token expires in "
                  f"<b>{tok['days']:.0f} days</b>. It refreshes itself at "
                  f"{C.IG_AUTO_AT} days with this Mac on — or run "
                  f"<code>python factory.py token --refresh</code>.</div>")

    return f"""<!DOCTYPE html>
<html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Reel Factory</title>
<style>
 :root {{ color-scheme: dark; --bg:#0e1116; --card:#171c23; --line:#242c36;
          --ink:#e6edf3; --muted:#8b949e; --ok:#2ea043; --bad:#c93c37; --warn:#b08800; }}
 *{{box-sizing:border-box}}
 body{{margin:0;background:var(--bg);color:var(--ink);
   font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;padding:28px}}
 h1{{font-size:20px;margin:0 0 4px}} h2{{font-size:14px;text-transform:uppercase;
   letter-spacing:.08em;color:var(--muted);margin:32px 0 12px;font-weight:600}}
 .strip{{display:flex;gap:10px;flex-wrap:wrap;margin:18px 0}}
 .stat{{background:var(--card);border:1px solid var(--line);border-radius:10px;
   padding:12px 16px;min-width:116px}}
 .stat b{{display:block;font-size:24px;line-height:1.2}}
 .stat span{{color:var(--muted);font-size:12px}}
 .card{{background:var(--card);border:1px solid var(--line);border-radius:10px;
   padding:14px 16px;margin-bottom:10px;display:flex;justify-content:space-between;
   gap:16px;align-items:center;flex-wrap:wrap}}
 .why{{color:var(--warn);font-size:13px;margin-top:4px}}
 .vid{{width:124px;height:220px;border-radius:8px;background:#000;flex:none;
   object-fit:cover;font-size:12px;text-align:center}}
 .grow{{flex:1;min-width:180px}}
 a{{color:#58a6ff}}
 .btns{{display:flex;gap:8px}}
 button{{border:0;border-radius:8px;padding:9px 18px;font-size:14px;cursor:pointer;
   font-weight:600;color:#fff}}
 .ok{{background:var(--ok)}} .no{{background:var(--bad)}} .now{{background:#1f6feb}}
 button[disabled]{{opacity:.35;cursor:not-allowed}}
 .slot{{color:#58a6ff;font-size:13px;margin-top:4px}}
 .stat.t b{{font-size:15px;padding-top:5px}}
 .alert.live{{background:#0d2847;border-color:#1f6feb}}
 table{{width:100%;border-collapse:collapse;font-size:14px}}
 th{{text-align:left;color:var(--muted);font-weight:600;font-size:12px;
   text-transform:uppercase;letter-spacing:.05em;padding:6px 8px}}
 td{{padding:7px 8px;border-top:1px solid var(--line)}} td.n{{text-align:right}}
 .muted{{color:var(--muted)}}
 .run{{padding:7px 0;border-top:1px solid var(--line);font-size:14px}}
 .tag{{display:inline-block;min-width:62px;font-size:11px;font-weight:700;
   text-transform:uppercase;letter-spacing:.05em;margin-right:10px;color:var(--muted)}}
 .tag.ok{{color:var(--ok)}} .tag.bad{{color:var(--bad)}} .tag.warn{{color:var(--warn)}}
 .alert{{background:#3a2a00;border:1px solid var(--warn);border-radius:10px;
   padding:12px 16px;margin:14px 0}}
 .alert.bad{{background:#3d1d1b;border-color:var(--bad)}}
 code{{background:#0b0e13;border:1px solid var(--line);border-radius:5px;
   padding:1px 6px;font-size:13px}}
 ul{{margin:0;padding-left:20px}} li{{margin:3px 0}}
 @media (max-width:560px){{ body{{padding:16px}} }}
</style></head><body>
<h1>Reel Factory</h1>
<div class=muted>{dt.datetime.now(IST):%a %d %b, %H:%M} IST · posts every other day at 9pm IST</div>
{wipbox}{live}{warn}{tokbox}
<div class=strip>
  <div class=stat><b>{len(ready)}</b><span>ready to post</span></div>
  <div class=stat><b>{runway:.0f}d</b><span>runway</span></div>
  <div class=stat><b>{len(parked)}</b><span>awaiting you</span></div>
  <div class=stat><b>{len(posted)}</b><span>posted</span></div>
  <div class="stat t"><b>{nx_when}</b><span>next post · {nx_what}</span></div>
  <div class=stat><b>{len(unpinned)}</b><span>need pinning</span></div>
  <div class=stat><b>{tok_badge}</b><span>token</span></div>
</div>

<h2>Parking lot — needs your call</h2>
{rows_parked()}

<h2>Next in queue</h2>
{rows_next()}
<p class=muted>Dates come from replaying the scheduler, not from a calendar:
one chance a night inside {WINDOW[0][0]}:00&ndash;{WINDOW[1][0]}:30 IST, and
only if {MIN_HOURS_BETWEEN}h have passed since the last post
(last was {gap:.0f}h ago). <b>Post now</b> ignores both and publishes at once.</p>

<h2>Needs pinning by hand</h2>
{rows_pin()}

<h2>Last runs</h2>
{rows_runs()}

<h2>Performance</h2>
<table><tr><th>post</th><th class=n>views</th><th class=n>reach</th>
<th class=n>likes</th><th class=n>shares</th><th class=n>per 1k</th></tr>
{rows_perf()}</table>
<p class=muted>per 1k = (shares + saves) per 1,000 views. Under ~40 posts,
treat any pattern as a hunch rather than a finding.</p>

<script>
// Served only to a request that already proved the cookie, so this is not a
// disclosure — it is the page handing its own fetches the header a
// cross-site request is unable to forge.
const TOKEN = "{board_token()}";
async function act(id, decision) {{
  await fetch('/decide?id=' + encodeURIComponent(id) + '&d=' + decision, {{method:'POST', headers:{{'X-Board-Token':TOKEN}}}});
  location.reload();
}}
async function pin(id) {{
  await fetch('/pinned?id=' + encodeURIComponent(id), {{method:'POST', headers:{{'X-Board-Token':TOKEN}}}});
  location.reload();
}}
async function postnow(id) {{
  // Publishing is not reversible from here, and the button sits one row above
  // three others. One confirm is cheap insurance against a mis-click.
  if (!confirm('Post ' + id + ' to Instagram right now?\\n\\n'
             + 'This publishes immediately and skips the schedule.')) return;
  const r = await fetch('/postnow?id=' + encodeURIComponent(id), {{method:'POST', headers:{{'X-Board-Token':TOKEN}}}});
  if (!r.ok) alert('Not posted: ' + await r.text());
  location.reload();
}}
{"if (1) setTimeout(() => location.reload(), 4000);" if busy_id else ""}
</script>
</body></html>"""


def serve():
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import urlparse, parse_qs

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send_file(self, path):
            """Byte-range support is not optional: Safari will not play a video
            from a server that answers a Range request with the whole file."""
            size = path.stat().st_size
            rng = self.headers.get("Range", "")
            start, length, code = 0, size, 200
            if rng.startswith("bytes="):
                a, _, b = rng[6:].partition("-")
                start = int(a) if a else 0
                end = min(int(b), size - 1) if b else size - 1
                length, code = end - start + 1, 206
            self.send_response(code)
            if code == 206:
                self.send_header("Content-Range",
                                 f"bytes {start}-{start + length - 1}/{size}")
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.end_headers()
            try:
                with path.open("rb") as f:
                    f.seek(start)
                    left = length
                    while left > 0:
                        chunk = f.read(min(1 << 16, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass          # the browser seeked or closed the tab; normal

        def _deny(self, code, msg):
            body = msg.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _cookie_ok(self):
            """Is a valid board cookie present? compare_digest, not ==."""
            import http.cookies, secrets as _s
            raw = self.headers.get("Cookie", "")
            try:
                jar = http.cookies.SimpleCookie(raw)
            except http.cookies.CookieError:
                return False
            got = jar["bt"].value if "bt" in jar else ""
            return bool(got) and _s.compare_digest(got, board_token())

        def log_message(self, fmt, *args):
            # The default handler logs the full request line, and the sign-in
            # URL carries the token in the query string. Logging it would
            # write the secret into post.log, which is not gitignored by name.
            path = self.path.split("?")[0]
            print(f"  {self.command} {path} -> {args[1] if len(args) > 1 else ''}")

        def do_GET(self):
            from urllib.parse import urlparse, parse_qs
            import secrets as _s
            u = urlparse(self.path)

            # ?k=<token> once per device: sets the cookie, then redirects to a
            # clean URL so the secret does not sit in history or get shared in
            # a screenshot of the address bar.
            k = parse_qs(u.query).get("k", [""])[0]
            if k and _s.compare_digest(k, board_token()):
                self.send_response(303)
                self.send_header("Location", u.path or "/")
                self.send_header("Set-Cookie",
                                 f"bt={board_token()}; Path=/; HttpOnly; "
                                 f"SameSite=Strict; Max-Age=31536000")
                self.end_headers()
                return
            if not self._cookie_ok():
                return self._deny(401, "This board needs its key. Open it once as "
                                       "http://host:8787/?k=<token> — the token is "
                                       "printed when the board starts, and is in "
                                       "assets/board_token on the Mac.\n")

            if u.path == "/video":
                sid = parse_qs(u.query).get("id", [""])[0]
                path = video_path(sid) if sid else None
                if not path:
                    self.send_response(404); self.end_headers(); return
                return self._send_file(path)
            body = board_html().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            import secrets as _s
            # Two gates. The cookie proves who, the header proves the request
            # was made BY the board's own page: a cross-site <form> cannot set
            # a custom header, and a cross-site fetch that tries one triggers
            # a CORS preflight this server does not answer. Before this, any
            # page he happened to visit could POST /postnow and publish a reel
            # — a simple form POST needs no preflight, so the browser blocks
            # only the response, never the action.
            if not self._cookie_ok():
                return self._deny(401, "no board key\n")
            hdr = self.headers.get("X-Board-Token", "")
            if not (hdr and _s.compare_digest(hdr, board_token())):
                return self._deny(403, "missing or bad X-Board-Token\n")
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            sid = qs.get("id", [""])[0]
            code, body = 204, b""
            if u.path == "/decide":
                d = qs.get("d", [""])[0]
                if d in ("approved", "denied") and sid:
                    set_state(sid, d)
            elif u.path == "/pinned" and sid:
                mark_pinned(sid)
            elif u.path == "/postnow" and sid:
                ok, note = post_now(sid)
                code, body = (202 if ok else 409), note.encode()
            self.send_response(code)
            if body:
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

    # localhost only: the board shows unpublished work and performance data,
    # and binding it to the network would put that on the Wi-Fi.
    def watch_loop():
        """Check the token now, then every WATCH_EVERY. Never dies: a watchdog
        that can be killed by one bad reply is worse than none, because the
        board keeps looking healthy."""
        while True:
            try:
                token_watch()
            except Exception as e:
                print(f"  token watch error: {type(e).__name__}: {e}")
            try:
                # Fetch only. Never pull: this runs unattended beside a working
                # tree Gaurav may be mid-edit in, and a merge there is the kind
                # of help nobody asked for. It just keeps origin/main current
                # so the pin list can see cloud posts.
                subprocess.run(["git", "fetch", "--quiet", "origin", "main"],
                               cwd=str(C.ROOT), capture_output=True, timeout=120)
            except (OSError, subprocess.SubprocessError) as e:
                print(f"  git fetch failed: {e}")
            time.sleep(WATCH_EVERY)

    threading.Thread(target=watch_loop, daemon=True).start()

    srv = HTTPServer(("127.0.0.1", BOARD_PORT), H)
    board_token()          # create it now, not on the first request, so that
                           # `board --key` and the file both exist from boot
    print(f"  board on http://localhost:{BOARD_PORT}  (ctrl-c to stop)")
    # NOT unconditionally: under launchd this stdout is output/board.log, and
    # the sign-in URL carries the token. Printing it there put the secret in a
    # logfile — which is exactly what the log_message override above exists to
    # prevent, undone two lines later.
    if sys.stdout.isatty():
        print(f"  sign in once per device: "
              f"http://localhost:{BOARD_PORT}/?k={board_token()}")
    else:
        print("  sign-in URL: run `python factory.py board --key`")
    srv.serve_forever()


# ------------------------------------------------------------- scheduling

AGENTS = {
    # This Mac runs on US Eastern, so 9pm IST is 10:30 local in winter and
    # 11:30 in summer. Rather than track US daylight saving, fire at BOTH and
    # let post() decide: it only acts inside the IST window, and the 40-hour
    # floor stops the second firing double-posting. Same guard makes a late
    # wake harmless — launchd runs the missed job, post() sees it is 2am IST
    # and logs a miss instead of posting into the night.
    "post": {"args": ["factory.py", "post"],
             "cal": [{"Hour": 10, "Minute": 30}, {"Hour": 11, "Minute": 30}]},
    "stats": {"args": ["stats.py"], "interval": 21600},   # 4 readings a day
    "board": {"args": ["factory.py", "board"], "keepalive": True},
}
LABEL = "tv.younowknow.factory"
# launchd's default PATH has no Homebrew, which is where gh lives. Belt and
# braces with host.gh_bin(): fixing only one of the two leaves the next
# Homebrew dependency to fail the same way, at 9pm, unattended.
AGENT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def _plist(name, spec):
    py = str(Path(sys.executable))
    # -u: without it a long-running agent's prints sit in a block buffer and
    # output/board.log stays empty for hours — exactly when you need it.
    args = "".join(f"\n    <string>{a}</string>"
                   for a in [py, "-u"] + [str(C.ROOT / spec["args"][0])] + spec["args"][1:])
    extra = ""
    if "cal" in spec:
        items = "".join(
            "\n    <dict>" + "".join(f"<key>{k}</key><integer>{v}</integer>"
                                     for k, v in c.items()) + "</dict>"
            for c in spec["cal"])
        extra = f"  <key>StartCalendarInterval</key>\n  <array>{items}\n  </array>\n"
    if "interval" in spec:
        extra = f"  <key>StartInterval</key><integer>{spec['interval']}</integer>\n"
    if spec.get("keepalive"):
        extra += "  <key>KeepAlive</key><true/>\n  <key>RunAtLoad</key><true/>\n"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
 "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{LABEL}.{name}</string>
  <key>ProgramArguments</key>
  <array>{args}
  </array>
  <key>WorkingDirectory</key><string>{C.ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>{AGENT_PATH}</string></dict>
{extra}  <key>StandardOutPath</key><string>{C.ROOT}/output/{name}.log</string>
  <key>StandardErrorPath</key><string>{C.ROOT}/output/{name}.log</string>
</dict></plist>
"""


def install(remove=False):
    d = Path.home() / "Library" / "LaunchAgents"
    d.mkdir(parents=True, exist_ok=True)
    for name, spec in AGENTS.items():
        f = d / f"{LABEL}.{name}.plist"
        subprocess.run(["launchctl", "unload", str(f)], capture_output=True)
        if remove:
            f.unlink(missing_ok=True)
            print(f"  removed {f.name}")
            continue
        f.write_text(_plist(name, spec))
        r = subprocess.run(["launchctl", "load", str(f)], capture_output=True, text=True)
        print(f"  {'loaded ' if r.returncode == 0 else 'FAILED '}{f.name} {r.stderr.strip()}")
    if not remove:
        print(f"\n  board: http://localhost:{BOARD_PORT}")
        print("  logs:  output/post.log, output/stats.log, output/board.log")
        print("  undo:  python factory.py uninstall")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    bd = sub.add_parser("board")
    bd.add_argument("--key", action="store_true",
                    help="print the sign-in URL and exit, serving nothing")
    p = sub.add_parser("post"); p.add_argument("--force", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--id", help="post this one now, ignoring window and floor")
    p.add_argument("--cloud", action="store_true",
                   help="the GitHub Actions path: clean staged reels only, no "
                        "output/, floor checked against the account")
    sub.add_parser("queue")
    fl = sub.add_parser("fill")
    fl.add_argument("--dry-run", action="store_true",
                    help="list what would be rendered, render nothing")
    sg = sub.add_parser("stage")
    sg.add_argument("--id", help="stage just this one")
    sg.add_argument("--requeue", action="store_true",
                    help="re-upload and re-QC even what is already staged")
    tk = sub.add_parser("token")
    tk.add_argument("--refresh", action="store_true",
                    help="refresh now, whatever the expiry says")
    pn = sub.add_parser("pinned"); pn.add_argument("id")
    sub.add_parser("install")
    sub.add_parser("uninstall")
    for name in ("park", "approve", "deny"):
        s = sub.add_parser(name); s.add_argument("id")
        if name == "park":
            s.add_argument("--reason", default="needs a look")
    a = ap.parse_args()

    if a.cmd == "board":
        if a.key:
            print(f"  http://localhost:{BOARD_PORT}/?k={board_token()}")
            print("  from another device, swap localhost for the Mac's "
                  "tailnet name (same path, same key)")
            sys.exit(0)
        serve()
    elif a.cmd == "install":
        install()
    elif a.cmd == "uninstall":
        install(remove=True)
    elif a.cmd == "post":
        result = post(force=a.force, dry=a.dry_run, only=a.id, cloud=a.cloud)
        # A failed publish must not look like a quiet evening. Actions reads
        # the exit code and nothing else.
        if result in ("failed", "blocked"):
            sys.exit(1)
    elif a.cmd == "fill":
        fill(dry=a.dry_run)
    elif a.cmd == "stage":
        man = stage(only=a.id, requeue=a.requeue)
        print(f"  {len(man)} reel(s) staged for the cloud")
    elif a.cmd == "token":
        st = token_watch(force=a.refresh)
        print(f"  {'%.1f days left' % st['days'] if st['ok'] else st['note']}")
    elif a.cmd == "queue":
        for sid, r in sorted(sync().items()):
            flag = f"  <- {r['reason']}" if r.get("reason") and r["state"] == "parked" else ""
            print(f"  {r['state']:<9} {sid:<18} {r.get('theme',''):<22}{flag}")
    elif a.cmd == "pinned":
        mark_pinned(a.id)
        print(f"  {a.id} marked pinned; {len(unpinned_ids())} still unpinned")
    elif a.cmd == "park":
        set_state(a.id, "parked", a.reason)
    elif a.cmd == "approve":
        set_state(a.id, "approved")
    elif a.cmd == "deny":
        set_state(a.id, "denied")
