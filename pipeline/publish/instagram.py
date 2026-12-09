"""Instagram Reels publishing. Container -> poll -> publish -> source comment.

Instagram Login path (Creator account, no Facebook Page, no App Review), per the
settled decision in CLAUDE.md. Meta renders the video server-side, so the
container is not publishable the instant it is created — hence the poll.
"""
import datetime as dt, time, requests
from .. import config as C


def _call(method, path, token, **params):
    r = requests.request(method, f"{C.IG_API}/{path}",
                         params={**params, "access_token": token}, timeout=90)
    if r.status_code != 200:
        raise RuntimeError(f"IG {method} {path} -> {r.status_code}: {r.text[:400]}")
    return r.json()


def quota(token, uid):
    """-> posts used in the trailing 24h. Cap is 100; we use one a day."""
    d = _call("GET", f"{uid}/content_publishing_limit", token,
              fields="config,quota_usage")
    return d["data"][0].get("quota_usage", 0)


def container(token, uid, video_url, caption):
    d = _call("POST", f"{uid}/media", token,
              media_type="REELS", video_url=video_url, caption=caption)
    print(f"  container {d['id']}")
    return d["id"]


def image_container(token, uid, image_url, caption=None, carousel_item=False):
    """A photo container. Carousel children carry no caption of their own."""
    p = {"image_url": image_url}
    if carousel_item:
        p["is_carousel_item"] = "true"
    if caption is not None:
        p["caption"] = caption
    d = _call("POST", f"{uid}/media", token, **p)
    print(f"  container {d['id']}")
    return d["id"]


def carousel_container(token, uid, children, caption):
    d = _call("POST", f"{uid}/media", token, media_type="CAROUSEL",
              children=",".join(children), caption=caption)
    print(f"  carousel container {d['id']} ({len(children)} slides)")
    return d["id"]


def wait(token, cid):
    """Block until Meta finishes transcoding. Raises on ERROR/EXPIRED."""
    waited = 0
    while waited < C.IG_POLL_MAX:
        d = _call("GET", cid, token, fields="status_code,status")
        st = d.get("status_code")
        if st == "FINISHED":
            print(f"  container ready after {waited}s")
            return
        if st in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"container {st}: {d.get('status', '')[:300]}")
        time.sleep(C.IG_POLL_EVERY)
        waited += C.IG_POLL_EVERY
    raise RuntimeError(f"container stuck at IN_PROGRESS after {C.IG_POLL_MAX}s")


def publish(token, uid, cid):
    d = _call("POST", f"{uid}/media_publish", token, creation_id=cid)
    return d["id"]


def comment(token, media_id, message):
    """Posts the source. NOTE: the API cannot pin — that stays a manual step."""
    d = _call("POST", f"{media_id}/comments", token, message=message)
    return d["id"]


def permalink(token, media_id):
    return _call("GET", media_id, token, fields="permalink").get("permalink", "")


# Metrics Meta actually serves per media type. Asking for one the type does not
# support fails the WHOLE call, so these are narrow on purpose and the caller
# degrades rather than crashes. ig_reels_avg_watch_time is NOT here: it errored
# on every reel we tried it on.
REEL_METRICS = ("views", "reach", "likes", "comments", "shares", "saved")
PHOTO_METRICS = ("views", "reach", "likes", "comments", "saved")


def media_info(token, media_id):
    """media_type, product type and the counters that live on the node itself."""
    return _call("GET", media_id, token,
                 fields="media_type,media_product_type,timestamp,permalink")


def insights(token, media_id, metrics):
    """-> {metric: value}. Raises like any other call; the caller retries with
    a shorter list, because one bad metric name fails the whole request."""
    d = _call("GET", f"{media_id}/insights", token, metric=",".join(metrics))
    out = {}
    for row in d.get("data", []):
        vals = row.get("values") or [{}]
        out[row["name"]] = vals[0].get("value")
    return out


def latest_post(token, uid):
    """-> (datetime_utc, permalink) of the account's newest post, or (None, "").

    The authoritative answer to "when did we last post", and the only one both
    posters can see. Phase 2 runs a cloud cron alongside the local launchd
    agent, and each keeps its own view of published.json — the cloud reads the
    committed copy, the Mac writes an uncommitted one. Two posters consulting
    two ledgers at the same minute both conclude the floor has passed, and the
    channel gets two reels in a night. Asking Instagram removes the guess.

    Meta returns '+0000' with no colon, which datetime.fromisoformat cannot
    parse before Python 3.11, and this runs on 3.9.
    """
    d = _call("GET", f"{uid}/media", token, fields="timestamp,permalink", limit=1)
    rows = d.get("data") or []
    if not rows:
        return None, ""
    ts = rows[0].get("timestamp")
    if not ts:
        return None, ""
    return _parse(ts), rows[0].get("permalink", "")


def _parse(ts):
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return dt.datetime.strptime(ts, fmt)
        except ValueError:
            continue
    raise RuntimeError(f"cannot parse Instagram timestamp {ts!r}")
