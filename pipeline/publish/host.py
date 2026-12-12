"""Park the MP4 at a public HTTPS URL, because Meta will not accept an upload.

Instagram cURLs the file off a URL you hand it, so the video has to be publicly
reachable for the ~minute the fetch takes. GitHub release assets are free, need
no new account, and sit in the same place the Phase 2 cron will already be
running. Swap in R2/S3 by writing another function with this signature.
"""
import json, os, subprocess, shutil, time, requests
from .. import config as C

# launchd hands an agent PATH=/usr/bin:/bin:/usr/sbin:/sbin — no Homebrew in it.
# So `shutil.which("gh")` came back empty under the scheduler and every
# unattended post died on "gh CLI missing", while the identical command worked
# by hand in a terminal. Resolve the binary ourselves rather than inherit a
# PATH we do not control.
GH_PATHS = ("/opt/homebrew/bin/gh", "/usr/local/bin/gh", "/usr/bin/gh")


def gh_bin():
    """-> absolute path to gh, or None."""
    override = os.getenv("GH_BIN")
    if override and os.access(override, os.X_OK):
        return override
    return shutil.which("gh") or next(
        (p for p in GH_PATHS if os.access(p, os.X_OK)), None)


def _gh(*args):
    exe = gh_bin()
    if not exe:
        raise RuntimeError(
            "gh CLI not found. Looked at $GH_BIN, PATH "
            f"({os.getenv('PATH', '')}) and {', '.join(GH_PATHS)}. "
            "Install it with `brew install gh && gh auth login`, or set GH_BIN "
            "in .env to its full path.")
    r = subprocess.run([exe, *args], capture_output=True, text=True)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


# Worth another go, or not. A reset mid-transfer is the network giving out and
# a second attempt usually lands; a 401 or a full disk will fail the same way
# three times and only delay the real error. 23-jalebi was lost on 2026-12-12
# to "connection reset by peer" partway through 28.6MB, with no retry behind it.
TRANSIENT = ("connection reset", "broken pipe", "unexpected eof", "eof",
             "i/o timeout", "timeout", "timed out", "tls handshake",
             "connection refused", "no such host", "temporary failure",
             "502", "503", "504", "bad gateway", "server error")


def _transient(err):
    e = (err or "").lower()
    return any(s in e for s in TRANSIENT)


def _upload(tag, mp4, repo, tries=3, pause=20):
    """Push the asset up, retrying only what a retry can fix.

    --clobber is what makes a second attempt safe: it replaces whatever the
    broken transfer left behind rather than erroring on a name that exists or
    hanging a duplicate off the release.
    """
    for attempt in range(1, tries + 1):
        code, _, err = _gh("release", "upload", tag, str(mp4),
                           "--repo", repo, "--clobber")
        if code == 0:
            return
        if attempt == tries or not _transient(err):
            raise RuntimeError(f"gh release upload failed: {err[:300]}")
        wait = pause * attempt
        print(f"  upload attempt {attempt} failed ({' '.join(err.split())[:90]});"
              f" retrying in {wait}s")
        time.sleep(wait)


def _reachable(url):
    """Meta gets a 404 from a private repo just like anyone else. Check first."""
    try:
        r = requests.head(url, allow_redirects=True, timeout=30)
        return r.status_code == 200
    except requests.RequestException:
        return False


def github_release(mp4):
    """Upload mp4 as a release asset on PUBLISH_REPO. -> public URL."""
    if not C.PUBLISH_REPO:
        raise RuntimeError("PUBLISH_REPO not set (owner/repo) — see .env.example")
    repo, tag = C.PUBLISH_REPO, C.PUBLISH_TAG

    code, _, _ = _gh("release", "view", tag, "--repo", repo)
    if code != 0:
        print(f"  creating release '{tag}' on {repo}")
        _gh("release", "create", tag, "--repo", repo, "--title", tag,
            "--notes", "Video assets for API publishing. Not a software release.")

    print(f"  uploading {mp4.name} -> {repo} ({tag})")
    _upload(tag, mp4, repo)

    code, out, err = _gh("release", "view", tag, "--repo", repo, "--json", "assets")
    if code != 0:
        raise RuntimeError(f"gh release view failed: {err[:300]}")
    for a in json.loads(out)["assets"]:
        if a["name"] == mp4.name:
            url = a["url"]
            if not _reachable(url):
                raise RuntimeError(
                    f"{url}\n  is not publicly reachable — Instagram will fail the same way.\n"
                    f"  Is {repo} private? The release asset must be public.")
            print(f"  hosted {url}")
            return url
    raise RuntimeError(f"uploaded but no asset named {mp4.name} came back")


def public_url(mp4):
    if C.VIDEO_HOST == "github":
        return github_release(mp4)
    raise RuntimeError(f"VIDEO_HOST={C.VIDEO_HOST!r} has no uploader; pass --video-url instead")


def gh_secret_set(name, value, repo=None):
    """Write value into an Actions secret on repo. -> (ok, note).

    The value goes in on STDIN, never argv: an argument is visible in `ps` to
    every process on the machine for as long as the command runs, and this one
    is a 60-day Instagram token. `gh secret set` reads stdin when --body is
    omitted, and encrypts locally before sending.

    Nothing reads this secret yet — the Phase 2 workflow does not exist. Pushing
    it early is deliberate: by the time the workflow lands, the secret is already
    there and already being kept fresh.
    """
    repo = repo or C.PUBLISH_REPO
    if not repo:
        return False, "PUBLISH_REPO not set"
    exe = gh_bin()
    if not exe:
        return False, "gh CLI not found"
    r = subprocess.run([exe, "secret", "set", name, "--repo", repo],
                       input=value, capture_output=True, text=True)
    if r.returncode != 0:
        # Never echo r.stdout wholesale here; gh does not print the value back,
        # but a future version might and this runs unattended.
        return False, (r.stderr or "gh secret set failed").strip()[:200]
    return True, f"{name} set on {repo}"


def release_assets(repo=None, tag=None):
    """-> {asset_name: public_url} for everything hanging off the release.

    Read-only counterpart to github_release, so the staging step can tell what
    is already uploaded without re-pushing 30MB to find out.
    """
    repo = repo or C.PUBLISH_REPO
    tag = tag or C.PUBLISH_TAG
    if not repo:
        raise RuntimeError("PUBLISH_REPO not set (owner/repo) — see .env.example")
    code, out, err = _gh("release", "view", tag, "--repo", repo, "--json", "assets")
    if code != 0:
        if "release not found" in err.lower() or "not found" in err.lower():
            return {}
        raise RuntimeError(f"gh release view failed: {err[:300]}")
    return {a["name"]: a["url"] for a in json.loads(out).get("assets", [])}
