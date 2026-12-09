#!/usr/bin/env python3
"""Hold this Mac awake through long work, and say so on the board.

    python awake.py                            # awake until Ctrl-C
    python awake.py --hours 8 --what "renders" # ...or 8 hours, whichever ends first
    python awake.py -- python factory.py fill  # awake for exactly this job, then stop

Wraps macOS `caffeinate`, which is the supported way to do this — no synthetic
mouse jiggling, no fake keystrokes, nothing to clean up if it dies. The display
is deliberately left free to sleep (`-i -m -s`, no `-d`): the screen going dark
is what Gaurav wants when he walks away, and it is the machine staying up that
matters.

It also writes assets/wip.json, which the board reads for a banner telling him
not to shut the lid. The banner carries the PID and the board checks that it is
alive, because a process killed with -9 cannot clean up after itself, and a
WORK IN PROGRESS sign that outlives the work is worse than no sign — he would
leave the Mac on for nothing, and learn to ignore the next one.

When the wrapped command exits, caffeinate releases and the Mac sleeps on its
own schedule again. Nothing here ever changes a power setting.
"""
import argparse, datetime as dt, json, os, signal, subprocess, sys

from pipeline import config as C

WIP = C.ASSETS / "wip.json"


def _write(what, until, pid):
    WIP.write_text(json.dumps({
        "what": what,
        "started": dt.datetime.now(dt.timezone.utc).isoformat(),
        "until": until.isoformat() if until else None,
        "pid": pid,
    }, indent=1))


def _clear():
    try:
        WIP.unlink()
    except FileNotFoundError:
        pass


def main():
    ap = argparse.ArgumentParser(usage="awake.py [--hours N] [--what TEXT] [-- cmd ...]")
    ap.add_argument("--hours", type=float, help="give up after this long")
    ap.add_argument("--what", default="", help="what to show on the board")
    a, rest = ap.parse_known_args()
    cmd = rest[1:] if rest[:1] == ["--"] else rest

    what = a.what or (" ".join(cmd) if cmd else "holding the Mac awake")
    until = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=a.hours)
             if a.hours else None)

    # -i idle, -m disk, -s system. NOT -d: let the screen sleep.
    caff = ["/usr/bin/caffeinate", "-i", "-m", "-s"]
    if a.hours and not cmd:
        caff += ["-t", str(int(a.hours * 3600))]

    print(f"  awake: {what}")
    if until:
        print(f"  until {until.astimezone():%H:%M %Z} unless it finishes first")
    print("  the screen may sleep; the Mac will not. Ctrl-C to release.")

    rc = 0
    proc = None
    try:
        if cmd:
            # caffeinate holds the assertion for exactly as long as the utility
            # runs, so the lifetime is the job's and there is no PID to reap.
            proc = subprocess.Popen(caff + cmd)
            _write(what, until, proc.pid)
            rc = proc.wait()
        else:
            proc = subprocess.Popen(caff)
            _write(what, until, proc.pid)
            rc = proc.wait()
    except KeyboardInterrupt:
        print("\n  released early")
        if proc and proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        rc = 130
    finally:
        # Always, on every path. The board believes this file.
        _clear()
        print("  released — the Mac can sleep again")
    return rc


if __name__ == "__main__":
    sys.exit(main())
