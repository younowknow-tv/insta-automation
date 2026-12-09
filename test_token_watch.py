"""Exercise every branch of factory.token_watch().

    PYTHONPATH=. .venv/bin/python test_token_watch.py

Touches nothing real: the token store, the run ledger and the secret push are all
stubbed, so this neither rotates the live Instagram token nor writes to GitHub.
Run it after any change to the watchdog or to the thresholds in config.
"""
import pathlib, sys, tempfile
import factory as F
from pipeline.publish import token as T, host
from pipeline import config as C

TMP = pathlib.Path(tempfile.mkdtemp(prefix="token-watch-test-"))
F.WATCH = TMP / "token_watch.json"
F.RUNS  = TMP / "runs.jsonl"

notices, pushes, refreshes = [], [], []
F._open_board = lambda: notices.append("board opened")
host.gh_secret_set = lambda name, value, repo=None: (pushes.append(name), (True, "ok"))[1]
BOTH = [C.IG_TOKEN_SECRET, C.IG_EXPIRY_SECRET]
T.token_value = lambda: "FAKE-TOKEN-NEVER-REAL"

def fake(days, ok=True, note="no token", expires="2026-12-30T00:00:00+00:00"):
    T.status = lambda: ({"ok": True, "days": days, "expires": expires} if ok
                        else {"ok": False, "days": None, "note": note})

def fake_refresh(result=True):
    def r():
        refreshes.append(1)
        return (True, 60.0, "60 days left") if result else (False, 2.0, "Meta refused")
    T.refresh_now = r

def reset():
    notices.clear(); pushes.clear(); refreshes.clear()
    if F.WATCH.exists(): F.WATCH.unlink()
    if F.RUNS.exists():  F.RUNS.unlink()

fails = []
def check(label, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {label}{'  ' + detail if detail else ''}")
    if not cond: fails.append(label)

print(f"thresholds: warn at {C.IG_WARN_AT}d, auto-refresh at {C.IG_AUTO_AT}d\n")

# 1. healthy
reset(); fake(21.8); fake_refresh()
F.token_watch()
check("21.8d: silent, no refresh", not notices and not refreshes)
check("21.8d: seeds the cloud secrets anyway", pushes == BOTH, str(pushes))

# 1b. push is on CHANGE, not on a timer
pushes.clear(); F.token_watch(); F.token_watch()
check("unchanged expiry: does not re-push", not pushes)
pushes.clear(); fake(21.8, expires="2027-02-01T00:00:00+00:00")
F.token_watch()
check("moved expiry: pushes again", pushes == BOTH)

# 2. warn band, no action
reset(); fake(6.0)
F.token_watch()
check("6d: opens the board, does NOT refresh", len(notices) == 1 and not refreshes)

# 3. warn is once a day
F.token_watch(); F.token_watch()
check("6d: nudge throttled to once a day", len(notices) == 1)

# 4. auto-refresh band. Seed first, as production always will have.
reset(); fake(2.5); fake_refresh()
F.token_watch()                      # seeds
notices.clear(); pushes.clear(); refreshes.clear()
fake(2.5)                            # still low: refresh did not help (stubbed)
F.token_watch()
check("2.5d: refreshes unprompted", len(refreshes) == 1)
check("2.5d: pushes token + expiry", pushes == BOTH, str(pushes))
check("2.5d: successful refresh does NOT nudge", not notices)

# 5. refresh that silently did nothing must NOT read as success
reset(); fake(2.0); fake_refresh(result=False)
F.token_watch()                      # seeds
notices.clear(); pushes.clear(); refreshes.clear()
F.token_watch()
check("failed refresh DOES nudge", len(notices) == 1)
check("failed refresh still pushed the secrets", pushes == BOTH)

# 6. broken/missing token store
reset(); fake(None, ok=False, note="No Instagram token yet.")
F.token_watch()
check("missing token: nudges, no crash", len(notices) == 1 and not refreshes)

# 7. force ignores the thresholds
reset(); fake(40.0); fake_refresh()
F.token_watch(force=True)
check("--refresh forces at 40d", len(refreshes) == 1)

# 8. the ledger recorded it
rows = F.RUNS.read_text().splitlines() if F.RUNS.exists() else []
check("writes a run-ledger row", len(rows) == 1 and '"token"' in rows[0])

print(f"\n{'ALL PASS' if not fails else str(len(fails)) + ' FAILED: ' + ', '.join(fails)}")
sys.exit(1 if fails else 0)
