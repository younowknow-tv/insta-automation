#!/usr/bin/env python3
"""Tests for the Phase 2 cloud publish path.

    PYTHONPATH=. .venv/bin/python test_cloud_post.py

The one that matters is cloud_bank: it is the thing standing between an
unattended runner and a reel Gaurav has not cleared. Everything is redirected
at temp files and every network call is stubbed, so this never posts, never
uploads, and never touches the live token.
"""
import datetime as dt, json, pathlib, sys, tempfile

import factory as F
from pipeline.publish import token as T, instagram as ig

OK = FAIL = 0


def check(name, got, want):
    global OK, FAIL
    if got == want:
        OK += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}\n          got  {got!r}\n          want {want!r}")


def sandbox():
    """Point every path at a fresh temp dir. Returns the dir."""
    d = pathlib.Path(tempfile.mkdtemp())
    (d / "scripts").mkdir()
    F.QUEUE = d / "queue.json"
    F.RUNS = d / "runs.jsonl"
    F.PUBLISHED = d / "published.json"
    F.RELEASE = d / "release.json"
    F.SCRIPTS = d / "scripts"
    return d


def script(d, sid, **kw):
    spec = {"id": sid, "theme": "kitchen-history", "title_hi": sid,
            "caption": "x", "pinned_comment": "src", "beats": []}
    spec.update(kw)
    (d / "scripts" / f"{sid}.json").write_text(json.dumps(spec))
    return spec


def staged(d, *ids):
    F.RELEASE.write_text(json.dumps(
        {s: {"url": f"https://example.invalid/{s}.mp4", "qc": "pass",
             "mb": 20, "seconds": 70, "staged_at": "2026-12-09T00:00:00+00:00"}
         for s in ids}))


# ---------------------------------------------------------------- cloud_bank
d = sandbox()
script(d, "a-clean")
script(d, "b-themed", theme="body-and-science")
script(d, "c-review", review="needs a look at the health claim")
script(d, "d-word", caption="यौन शिक्षा पर एक बात")
script(d, "e-unstaged")
staged(d, "a-clean", "b-themed", "c-review", "d-word")
# every one of them rendered and in the bank as far as the queue knows
F.QUEUE.write_text(json.dumps(
    {s: {"state": st} for s, st in
     [("a-clean", "ready"), ("b-themed", "approved"), ("c-review", "approved"),
      ("d-word", "ready"), ("e-unstaged", "ready")]}))

q = json.loads(F.QUEUE.read_text())
check("bank() offers all five", F.bank(q),
      ["a-clean", "b-themed", "c-review", "d-word", "e-unstaged"])
check("cloud_bank keeps only the clean, staged one", F.cloud_bank(q), ["a-clean"])
check("an APPROVED parked-theme reel is still refused",
      "b-themed" in F.cloud_bank(q), False)
check("an APPROVED review-flagged reel is still refused",
      "c-review" in F.cloud_bank(q), False)
check("a keyword hit is refused", "d-word" in F.cloud_bank(q), False)
check("clean but unstaged is refused", "e-unstaged" in F.cloud_bank(q), False)

# The implementation note in the plan, as a test: a decision file arriving in
# the cloud must not widen what the cloud will post.
F.RUNS.write_text(json.dumps({"action": "approved", "id": "b-themed",
                              "at": "2026-12-09T00:00:00+00:00"}) + "\n")
check("replaying an approval does not widen the cloud bank",
      F.cloud_bank(F.sync()), ["a-clean"])


# ------------------------------------------------------------------ the floor
# The window is stubbed open for this section. These tests are about the floor,
# and leaving the real check in made them pass only between 21:00 and 23:30 IST
# — a suite that goes green or red depending on the hour teaches you to ignore
# it. The window gets its own test below instead.
REAL_IN_WINDOW = F._in_window
F._in_window = lambda now: True

d = sandbox()
script(d, "a-clean")
staged(d, "a-clean")
F.QUEUE.write_text(json.dumps({"a-clean": {"state": "ready"}}))
now = dt.datetime.now(dt.timezone.utc)

# ledger says it is time; the ACCOUNT says we posted an hour ago. The cloud and
# the Mac cannot see each other's ledger, so this is the only guard against two
# reels in one night.
F.PUBLISHED.write_text(json.dumps(
    {"old": {"at": (now - dt.timedelta(hours=99)).isoformat(), "permalink": "p"}}))
T.current = lambda: ("tok", "uid")
ig.latest_post = lambda t, u: (now - dt.timedelta(hours=1), "https://x/reel/1")
posted = []
F.post = F.post  # keep the real one
import subprocess
subprocess.run = lambda *a, **k: (_ for _ in ()).throw(
    AssertionError("publish.py must NOT run when the floor blocks"))
check("account's recent post blocks a post the ledger would have allowed",
      F.post(cloud=True), "skipped")

# both agree it is time -> it proceeds as far as the publish call
ig.latest_post = lambda t, u: (now - dt.timedelta(hours=99), "https://x/reel/1")
check("both clear -> dry run picks the reel", F.post(cloud=True, dry=True), "dry")

# the account cannot be read: the cloud refuses rather than guessing
def boom(t, u):
    raise RuntimeError("Meta is down")
ig.latest_post = boom
check("unreadable account blocks the cloud", F.post(cloud=True), "blocked")

# ...but the Mac proceeds on its own ledger, with a warning
check("unreadable account does NOT block the Mac",
      F.post(cloud=False, dry=True), "dry")


# ----------------------------------------------------------- nothing to post
d = sandbox()
script(d, "b-themed", theme="body-and-science")
staged(d)
F.QUEUE.write_text(json.dumps({"b-themed": {"state": "approved"}}))
ig.latest_post = lambda t, u: (now - dt.timedelta(hours=99), "https://x/reel/1")
check("a bank of held reels reads as empty to the cloud",
      F.post(cloud=True), "empty")
rows = [json.loads(l) for l in F.RUNS.read_text().splitlines() if l.strip()]
check("and it says so in the ledger, marked cloud",
      (rows[-1]["result"], rows[-1].get("where"), "held for the Mac" in rows[-1]["reason"]),
      ("empty", "cloud", True))


# -------------------------------------------------------------- the manifest
d = sandbox()
script(d, "a-clean")
staged(d, "a-clean")
F.QUEUE.write_text(json.dumps({}))
q = F.sync()
check("a staged reel counts as rendered with no local file",
      q["a-clean"]["state"], "ready")

# ----------------------------------------------------------------- the window
F._in_window = REAL_IN_WINDOW
d = sandbox()
script(d, "a-clean")
staged(d, "a-clean")
F.QUEUE.write_text(json.dumps({"a-clean": {"state": "ready"}}))
ist = dt.datetime.now(F.IST)
inside = ist.replace(hour=22, minute=0)
outside = ist.replace(hour=4, minute=0)
check("22:00 IST is inside the window", F._in_window(inside), True)
check("04:00 IST is not", F._in_window(outside), False)
# and a run outside it stops before anything else is consulted
ig.latest_post = lambda t, u: (_ for _ in ()).throw(
    AssertionError("the window must be checked before the account"))
F._in_window = lambda now: False
check("outside the window, nothing else is even asked",
      F.post(cloud=True), "missed")
F._in_window = REAL_IN_WINDOW


# ------------------------------------------- the board sees cloud posts
# Gaurav checks the board daily and pins by hand, so this merge is the only
# thing that puts a cloud-posted reel in front of him. If it breaks, the pin
# never happens and nobody is told.
d = sandbox()
F.PUBLISHED.write_text(json.dumps({
    "local-pinned":   {"at": "2026-12-01T00:00:00+00:00", "permalink": "p1", "pinned": True},
    "local-unpinned": {"at": "2026-12-02T00:00:00+00:00", "permalink": "p2", "pinned": False},
}))
F._remote_ledger = lambda: {
    "local-pinned":   {"at": "2026-12-01T00:00:00+00:00", "permalink": "p1", "pinned": False},
    "cloud-posted":   {"at": "2026-12-03T00:00:00+00:00", "permalink": "p3", "pinned": False},
}
check("a cloud post the Mac has not pulled still shows as needing a pin",
      F.unpinned_ids(), ["local-unpinned", "cloud-posted"])
check("a pin recorded locally is not undone by a staler cloud row",
      "local-pinned" in F.unpinned_ids(), False)
check("no permalink, no entry", "no-link" in F.unpinned_ids(), False)

# ------------------------------------------------- runway, WIP, keep-awake
d = sandbox()
F.WIP = d / "wip.json"
for sid in ("r1", "r2", "r3", "r4", "r5", "r6"):
    script(d, sid)
staged(d, "r1", "r2", "r3", "r4", "r5", "r6")
F.QUEUE.write_text(json.dumps({s: {"state": "ready"} for s in
                               ("r1", "r2", "r3", "r4", "r5", "r6")}))
q = F.sync()
# six reels at a 40-hour floor is ten days, not six. Counting posts instead of
# days is how a bank that looks fine turns out to be four days deep.
check("runway counts the real cadence, not one a day", round(F.runway_days(q), 1), 10.0)

check("no wip file -> no sign", F.wip(), None)

# the case that matters: a job killed with -9 leaves its flag behind, and a
# WORK IN PROGRESS sign that outlives the work teaches him to ignore the next one
F.WIP.write_text(json.dumps({"what": "a job that died", "pid": 999999,
                             "started": "2026-12-09T00:00:00+00:00", "until": None}))
check("a dead pid's sign is not believed", F.wip(), None)

import os
F.WIP.write_text(json.dumps({"what": "rendering 12 reels", "pid": os.getpid(),
                             "started": "2026-12-09T00:00:00+00:00", "until": None}))
check("a live pid's sign is believed", (F.wip() or {}).get("what"), "rendering 12 reels")

# fill() must never reach for make_video.py --all: that globs the scripts
# folder and rebuilds everything already posted.
# A reel with no manifest row and no local mp4 is what `scripted` means.
d = sandbox()
F.WIP = d / "wip.json"
script(d, "fresh-one")
staged(d)                                  # manifest empty
F.QUEUE.write_text(json.dumps({}))
check("an unstaged, unrendered script reads as scripted",
      F.sync()["fresh-one"]["state"], "scripted")
check("fill picks it up", F.fill(dry=True), ["fresh-one"])

# The real guard: what fill actually EXECUTES. make_video.py --all globs the
# scripts folder and rebuilds all 32, the 21 posted ones included — hours of
# ffmpeg, a Sarvam bill for work already done, and finished reels overwritten.
# Checking the source text for "--all" is not the test: the docstring says it.
calls = []
class R:
    returncode = 0
subprocess.run = lambda cmd, **k: (calls.append(list(cmd)), R())[1]
F.stage = lambda *a, **k: {}
F.fill()
flags = [c for c in calls for x in c if x == "--all"]
check("fill ran make_video and pack for the one reel",
      [[pathlib.Path(c[1]).name, c[2]] for c in calls],
      [["make_video.py", "fresh-one"], ["pack.py", "fresh-one"]])
check("and passed --all to nothing", flags, [])

# ------------------------------------------------- the upload that gave up
# 23-jalebi was lost on 2026-12-12: GitHub reset the connection partway through
# a 28.6MB release upload and one attempt was all there was. These pin down
# what gets another go and what does not.
import types
from pipeline.publish import host

RESET = (1, "", 'Post "https://uploads.github.com/repos/o/r/releases/1/assets'
                '?name=23-jalebi.mp4": read tcp 10.0.0.92:50885->140.82.114.13'
                ':443: read: connection reset by peer')
AUTH = (1, "", "HTTP 401: Bad credentials")
GOOD = (0, "", "")
MP4 = pathlib.Path("/tmp/not-read-23-jalebi.mp4")


def gh_stub(*replies):
    """One canned (code, out, err) per call; the last one repeats. -> (fn, log)"""
    seen = []

    def fake(*args):
        seen.append(list(args))
        return replies[min(len(seen) - 1, len(replies) - 1)]

    return fake, seen


slept = []
host.time = types.SimpleNamespace(sleep=lambda s: slept.append(s))

check("a reset mid-transfer is worth retrying", host._transient(RESET[2]), True)
check("bad credentials are not", host._transient(AUTH[2]), False)

host._gh, seen = gh_stub(RESET, GOOD)
del slept[:]
host._upload("reels", MP4, "o/r", pause=1)
check("a reset is tried again", len(seen), 2)
check("the retry is the same idempotent command",
      (seen[0] == seen[1], "--clobber" in seen[0]), (True, True))
check("and it waits before retrying", slept, [1])

host._gh, seen = gh_stub(RESET)
del slept[:]
try:
    host._upload("reels", MP4, "o/r", pause=1)
    raised = "nothing raised"
except RuntimeError as e:
    raised = str(e).split(":")[0]
check("three resets and it gives up", len(seen), 3)
check("reporting the upload failure, not a retry message",
      raised, "gh release upload failed")
check("backing off in between, and not after the last try", slept, [1, 2])

host._gh, seen = gh_stub(AUTH)
del slept[:]
try:
    host._upload("reels", MP4, "o/r", pause=1)
    raised = "nothing raised"
except RuntimeError:
    raised = "raised"
check("a credentials failure is not retried",
      (len(seen), raised, slept), (1, "raised", []))

print(f"\n{OK} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
