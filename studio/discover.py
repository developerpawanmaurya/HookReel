"""Finding streams worth clipping, so the owner doesn't have to know who is live right now.

Every ten minutes, for the games chosen in Settings, HookReel asks Twitch (its official API, with the owner's own
free Twitch app) and YouTube (through the connected channel) for the biggest live streams, and records the top few.
Each streamer found becomes a creator marked "found for you", so their clips, logs and settings live where every
other creator's do. When a found streamer drops out of the top, auto-recording is switched off for them (a recording
in progress is left to finish). Creators the owner added by hand are never changed."""
import re
import threading
import time

import httpx

from . import accounts, auth, creators, ctx, games, live

UA = {"User-Agent": "HookReel/1.0"}
_tw_token = {"value": "", "until": 0.0, "for": ""}
_game_ids: dict = {}
_last: dict = {}          # user -> {"at": time, "found": [...], "error": "..."}


def settings_games(s=None) -> list:
    s = s or accounts.settings()
    out = []
    for g in str(s.get("discover_games") or "").split(","):
        g = g.strip()
        if g:
            out.append(games.name_of(g) or g)
    return out[:5]


# ---------------------------------------------------------------- Twitch (official Helix API, app access token)
def _twitch_token() -> str:
    cid, secret = accounts.app_keys("twitch")
    if not cid or not secret:
        return ""
    if _tw_token["value"] and _tw_token["until"] > time.time() and _tw_token["for"] == cid:
        return _tw_token["value"]
    r = httpx.post("https://id.twitch.tv/oauth2/token", data={"client_id": cid, "client_secret": secret,
                                                             "grant_type": "client_credentials"}, timeout=15)
    if r.status_code != 200:
        raise RuntimeError(f"Twitch refused the app keys ({r.status_code}). Check the Client ID and secret.")
    tok = r.json()
    _tw_token.update(value=tok["access_token"], until=time.time() + int(tok.get("expires_in", 3600)) - 300, **{"for": cid})
    return _tw_token["value"]


def _helix(path, params):
    cid, _ = accounts.app_keys("twitch")
    r = httpx.get(f"https://api.twitch.tv/helix/{path}", params=params,
                  headers={"Client-Id": cid, "Authorization": f"Bearer {_twitch_token()}"}, timeout=15)
    if r.status_code == 401:
        _tw_token["value"] = ""
    r.raise_for_status()
    return r.json().get("data", [])


def twitch_top(game: str, langs: list, n: int = 20) -> list:
    if not _twitch_token():
        return []
    gid = _game_ids.get(game.lower())
    if gid is None:
        found = _helix("games", {"name": game})
        gid = _game_ids[game.lower()] = found[0]["id"] if found else ""
    if not gid:
        return []
    params = [("game_id", gid), ("first", str(n)), ("type", "live")] + [("language", l) for l in langs[:5]]
    return [{"platform": "twitch", "url": f"https://www.twitch.tv/{s['user_login']}", "name": s["user_name"],
             "viewers": int(s.get("viewer_count") or 0), "title": s.get("title", ""), "game": game,
             "lang": s.get("language", "")} for s in _helix("streams", params)]


# ---------------------------------------------------------------- YouTube (search through the connected channel)
def youtube_top(game: str, langs: list, n: int = 10) -> list:
    """search.list costs 100 of the 10,000 daily API units, so YouTube is asked at most every 30 minutes per game."""
    acc = next((a for a in accounts._all() if a.get("platform") == "youtube" and not a.get("paused")), None)
    if not acc:
        return []
    key = f"yt:{game}:{','.join(langs)}"
    cached = _yt_cache.get(key)
    if cached and time.time() - cached[0] < 1800:
        return cached[1]
    tok = accounts._yt_token(acc)
    params = {"part": "snippet", "eventType": "live", "type": "video", "q": game, "order": "viewCount", "maxResults": n,
              "videoCategoryId": "20"}
    if langs:
        params["relevanceLanguage"] = langs[0]
    r = httpx.get("https://www.googleapis.com/youtube/v3/search", params=params,
                  headers={"Authorization": f"Bearer {tok}"}, timeout=20)
    r.raise_for_status()
    items = r.json().get("items", [])
    ids = [i["id"]["videoId"] for i in items if i.get("id", {}).get("videoId")]
    viewers = {}
    if ids:
        v = httpx.get("https://www.googleapis.com/youtube/v3/videos", params={"part": "liveStreamingDetails", "id": ",".join(ids)},
                      headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        if v.status_code == 200:
            for it in v.json().get("items", []):
                viewers[it["id"]] = int((it.get("liveStreamingDetails") or {}).get("concurrentViewers") or 0)
    out = [{"platform": "youtube", "url": f"https://www.youtube.com/channel/{i['snippet']['channelId']}",
            "watch": f"https://www.youtube.com/watch?v={i['id']['videoId']}",
            "name": i["snippet"].get("channelTitle", ""), "viewers": viewers.get(i["id"]["videoId"], 0),
            "title": i["snippet"].get("title", ""), "game": game, "lang": ""} for i in items if i.get("id", {}).get("videoId")]
    _yt_cache[key] = (time.time(), out)
    return out


_yt_cache: dict = {}


# ---------------------------------------------------------------- choosing and recording
def _same_channel(a: str, b: str) -> bool:
    norm = lambda u: re.sub(r"^https?://(www\.)?", "", (u or "").lower()).rstrip("/")  # noqa: E731
    return norm(a) == norm(b)


def find() -> list:
    """The biggest live streams right now for the chosen games, biggest first, one per streamer."""
    s = accounts.settings()
    langs = [l.strip().lower() for l in str(s.get("discover_lang") or "").split(",") if l.strip()][:5]
    found, problems = [], []
    for g in settings_games(s):
        for source in (twitch_top, youtube_top):
            try:
                found += source(g, langs)
            except Exception as e:  # noqa: BLE001
                problems.append(f"{source.__name__.split('_')[0].title()}: {str(e)[:120]}")
    seen, out = set(), []
    for f in sorted(found, key=lambda f: -f["viewers"]):
        k = f["name"].lower()
        if k in seen or f["viewers"] < s["discover_min_viewers"]:
            continue
        seen.add(k)
        out.append(f)
    _last[ctx.uid()] = {"at": time.time(), "found": out[:15], "error": "; ".join(problems)}
    return out


def _creator_for(f) -> dict | None:
    """The creator for a found stream: an existing one with that channel (left as the owner set it), or a new one."""
    for c in creators.all_creators():
        if any(_same_channel(u, f["url"]) for u in (c.get("channels") or {}).values()):
            return c
    s = accounts.settings()
    acc = [a for a in str(s.get("discover_accounts") or "").split(",") if a and accounts.get(a)]
    return creators.create({"name": f["name"][:60], "channel": f["url"], "channels": {f["platform"]: f["url"]},
                            "game": f["game"], "auto_watch": True, "discovered": True,
                            "autopost": bool(acc), "accounts": acc, "post_min_score": s["discover_min_score"]})


def run_once() -> dict:
    """One round for the signed-in user: find, switch auto-recording on for the top ones, off for found streamers
    who fell out of the top."""
    s = accounts.settings()
    if not settings_games(s) or s["discover_count"] <= 0:
        return {"found": 0}
    top = find()[: s["discover_count"]]
    keep = set()
    for f in top:
        c = _creator_for(f)
        if not c:
            continue
        keep.add(c["id"])
        if f.get("watch"):
            # the exact live video: recorded straight away, without asking YouTube's channel page if they are live
            creators.update(c["id"], {"live_hint": {"url": f["watch"], "at": time.time()}})
        if c.get("discovered") and not c["auto_watch"]:
            creators.update(c["id"], {"auto_watch": True})
            creators.log(c["id"], f"In the top {s['discover_count']} {f['game']} streams ({f['viewers']:,} watching): auto-record on")
        if c.get("discovered") or c["auto_watch"]:
            live.check_now(c["id"])
    for c in creators.all_creators():
        if c.get("discovered") and c["auto_watch"] and c["id"] not in keep and not live.active_for(c["id"]):
            creators.update(c["id"], {"auto_watch": False})
            creators.log(c["id"], "No longer among the top streams: auto-record off")
    return {"found": len(top)}


def status() -> dict:
    s = accounts.settings()
    tw_id, tw_secret = accounts.app_keys("twitch")
    yt = any(a.get("platform") == "youtube" for a in accounts._all())
    last = _last.get(ctx.uid(), {})
    return {"games": settings_games(s), "twitch_ready": bool(tw_id and tw_secret), "youtube_ready": yt,
            "last_at": last.get("at"), "found": last.get("found", []), "error": last.get("error", ""),
            "recording": [c["name"] for c in creators.all_creators() if c.get("discovered") and live.active_for(c["id"])]}


def _loop():
    time.sleep(90)
    while True:
        for uid in auth.user_ids():
            try:
                with ctx.as_user(uid):
                    run_once()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(600)


def start():
    threading.Thread(target=_loop, daemon=True, name="discover").start()
