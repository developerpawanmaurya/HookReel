"""Each user's connected social accounts and personal settings (alerts, posting pause).

Stored under users/<user>/accounts. People connect YouTube, Instagram and TikTok with one click: they sign in on the
platform's own page and come back. For that, whoever runs the server registers one app with each platform once
(its id and secret), in .env or in the dashboard (Settings, Connected apps, Set up). Those belong to the server,
never to users."""
import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from . import config, ctx

_lock = threading.RLock()
_states: dict = {}   # one-time values for the connect redirects: state -> (user id, when, platform)

SECRET_KEYS = ("discord_webhook", "telegram_token")
SETTING_DEFAULTS = {"discord_webhook": "", "telegram_token": "", "telegram_chat": "", "paused": False,
                    "digest_hour": 8, "last_digest": "", "tour_done": False,
                    # every account, whatever creator a clip is from: a gap between posts and a ceiling per day,
                    # so a backlog never goes out in one burst (which platforms read as spam)
                    "min_gap_min": 20, "account_daily_max": 20,
                    "timezone": "", "keep_source_days": 7,
                    # finding streams: which games, how many to record at once, how big, which languages, where to post
                    "discover_games": "", "discover_count": 2, "discover_min_viewers": 3000, "discover_lang": "",
                    "discover_accounts": "", "discover_min_score": 85,
                    # phone approval, the weekly compilation, title tests
                    "approve_on_phone": False, "weekly_video": False, "weekly_day": 6, "weekly_hour": 18,
                    "weekly_accounts": "", "weekly_count": 10, "weekly_last": "",
                    "title_test": False, "telegram_offset": 0}
SETTING_RANGES = {"digest_hour": (0, 23), "min_gap_min": (0, 720), "account_daily_max": (1, 100), "keep_source_days": (1, 365),
                  "discover_count": (0, 10), "discover_min_viewers": (0, 10_000_000), "discover_min_score": (0, 100),
                  "weekly_day": (0, 6), "weekly_hour": (0, 23), "weekly_count": (3, 30), "telegram_offset": (0, 10**15)}
BOOL_SETTINGS = ("paused", "tour_done", "approve_on_phone", "weekly_video", "title_test")

YT_SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
YT_EDIT = "https://www.googleapis.com/auth/youtube"     # only asked for when title testing is on: changing a title
IG = "https://graph.instagram.com"
IG_HOST = IG
FB_VER = "v25.0"
FB = f"https://graph.facebook.com/{FB_VER}"   # Instagram API with Unified login (newer Meta apps)
IG_UPLOAD = "https://rupload.facebook.com/ig-api-upload/v21.0"
IG_SCOPES = "instagram_business_basic,instagram_business_content_publish"
TT = "https://open.tiktokapis.com/v2"
TT_SCOPES = "user.info.basic,video.publish"
PLATFORM_NAMES = {"youtube": "YouTube", "instagram": "Instagram", "tiktok": "TikTok", "facebook": "Facebook"}


def _dir() -> Path:
    d = config.user_dir(ctx.uid()) / "accounts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read(name, default):
    f = _dir() / name
    if not f.exists():
        return default
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except ValueError:
        return default


def _write(name, data):
    with _lock:
        d = _dir()
        tmp = d / (name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        try:
            tmp.chmod(0o600)                 # these hold posting tokens: readable by the app only
        except OSError:
            pass
        tmp.replace(d / name)
        if name == "settings.json":
            _settings_mem[ctx.uid()] = {**SETTING_DEFAULTS, **data}
    ctx.bump()


# ------------------------------------------------------------------ the server's apps with each platform
# name -> (what the platform calls the id, what it calls the secret, .env names for both)
APPS = {"google": ("Client ID", "Client secret", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"),
        "instagram": ("Meta app ID", "Meta app secret", "HOOKREEL_IG_APP_ID", "HOOKREEL_IG_APP_SECRET"),
        "tiktok": ("Client key", "Client secret", "HOOKREEL_TIKTOK_CLIENT_KEY", "HOOKREEL_TIKTOK_CLIENT_SECRET"),
        "twitch": ("Client ID", "Client secret", "HOOKREEL_TWITCH_CLIENT_ID", "HOOKREEL_TWITCH_CLIENT_SECRET")}
APP_FOR = {"youtube": "google", "instagram": "instagram", "tiktok": "tiktok", "facebook": "instagram", "twitch": "twitch"}
_apps_seen = {"at": None, "data": {}}


def _apps_file() -> Path:
    return config.DATA_DIR / "apps.json"


def _apps_saved() -> dict:
    f = _apps_file()
    try:
        at = f.stat().st_mtime_ns
    except OSError:
        at = 0
    if _apps_seen["at"] != at:
        try:
            data = json.loads(f.read_text(encoding="utf-8")) if at else {}
        except (OSError, ValueError):
            data = {}
        _apps_seen.update(at=at, data=data if isinstance(data, dict) else {})
    return _apps_seen["data"]


def app_keys(name: str) -> tuple:
    """(id, secret) of the server's app with this platform: what the dashboard saved, or else .env."""
    saved = _apps_saved().get(name) or {}
    if saved.get("id") and saved.get("secret"):
        return saved["id"], saved["secret"]
    if name == "google":
        return config.google_client()
    _l1, _l2, id_env, secret_env = APPS[name]
    return (config.env(id_env) or "").strip(), (config.env(secret_env) or "").strip()


def fb_config_id() -> str:
    """The Facebook Login for Business configuration for posting Reels to Facebook Pages (Page asset, with
    pages_show_list, pages_read_engagement and pages_manage_posts). Separate from Instagram's."""
    saved = (_apps_saved().get("instagram") or {}).get("fb_config", "")
    return str(saved or config.env("HOOKREEL_FB_CONFIG_ID") or "").strip()


def ig_config_id() -> str:
    """The Facebook Login for Business configuration of the Meta app ("API setup with Unified login"). Meta apps made
    since autumn 2026 only offer that setup; older apps with "API setup with Instagram login" leave this empty."""
    saved = (_apps_saved().get("instagram") or {}).get("config", "")
    return str(saved or config.env("HOOKREEL_IG_CONFIG_ID") or "").strip()


def can_connect(platform: str) -> bool:
    if platform == "facebook" and not fb_config_id():
        return False
    return all(app_keys(APP_FOR[platform]))


def redirect_for(platform: str) -> str:
    return f"{config.PUBLIC_URL}/oauth/{platform}/callback"


def apps_public() -> dict:
    """For the setup panel: whether each app is set, never its secret."""
    out = {}
    for platform, name in APP_FOR.items():
        cid, secret = app_keys(name)
        out[platform] = {"ready": bool(cid and secret), "id_label": APPS[name][0], "secret_label": APPS[name][1],
                         "id_hint": cid[:6] + "…" if len(cid) > 10 else cid, "redirect": redirect_for(platform),
                         "https": config.PUBLIC_URL.startswith("https://"),
                         "from_dashboard": bool((_apps_saved().get(name) or {}).get("id")),
                         **({"config_hint": ig_config_id()} if platform == "instagram" else {}),
                         **({"config_hint": fb_config_id(), "ready": bool(cid and secret and fb_config_id())} if platform == "facebook" else {})}
    return out


def save_app(platform: str, cid: str, secret: str, config_id: str | None = None) -> dict:
    """Save the server's app for a platform, from the dashboard. An empty secret keeps the saved one."""
    if platform not in APP_FOR:
        raise ValueError("Unknown platform.")
    name = APP_FOR[platform]
    cid, secret = str(cid or "").strip()[:200], str(secret or "").strip()[:300]
    old = _apps_saved().get(name) or {}
    if not cid and not secret and config_id is not None and old.get("id"):
        cid = old["id"]                           # only the configuration changed (Facebook Pages next to Instagram)
    if not cid and not secret:
        raise ValueError(f"Paste the {APPS[name][0]} and {APPS[name][1]}.")
    cid = cid or old.get("id", "")                # only a new secret typed: keep the saved id
    if not re.fullmatch(r"[\w.\-]{4,200}", cid):
        raise ValueError(f"Paste the {APPS[name][0]} exactly as the platform shows it.")
    secret = secret or (old.get("secret") if old.get("id") == cid else "")
    if not secret:
        raise ValueError(f"Paste the {APPS[name][1]} too.")
    with _lock:
        data = dict(_apps_saved())
        data[name] = {"id": cid, "secret": secret}
        for k in ("config", "fb_config"):          # one Meta app serves Instagram and Facebook: keep both configurations
            if old.get(k) and old.get("id") == cid:
                data[name][k] = old[k]
        if platform in ("instagram", "facebook") and config_id is not None:
            conf = re.sub(r"\D", "", str(config_id or ""))
            key = "config" if platform == "instagram" else "fb_config"
            if conf:
                data[name][key] = conf[:40]
            else:
                data[name].pop(key, None)
        tmp = _apps_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(_apps_file())
        _apps_seen["at"] = None
    return apps_public()


def _new_state(platform: str) -> str:
    state = secrets.token_urlsafe(16)
    for k in [k for k, v in list(_states.items()) if time.time() - v[1] > 900]:
        _states.pop(k, None)
    _states[state] = (ctx.uid(), time.time(), platform)
    return state


def _take_state(state: str, platform: str):
    got = _states.pop(state or "", None)
    if not got or got[0] != ctx.uid() or got[2] != platform or time.time() - got[1] > 900:
        raise ValueError("This sign-in has expired. Press Connect again.")


def connect_url(platform: str) -> str:
    """Where the Connect button sends the browser: the platform's own sign-in page."""
    if platform not in APP_FOR:
        raise ValueError("Unknown platform.")
    if not can_connect(platform):
        raise ValueError(f"Connecting {PLATFORM_NAMES[platform]} isn't set up on this server yet.")
    cid, _ = app_keys(APP_FOR[platform])
    state, redirect = _new_state(platform), redirect_for(platform)
    if platform == "youtube":
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": cid, "redirect_uri": redirect, "response_type": "code",
            "scope": YT_SCOPES + (" " + YT_EDIT if settings().get("title_test") else ""),
            "access_type": "offline", "prompt": "consent", "state": state})
    if platform == "instagram" and ig_config_id():
        return f"https://www.facebook.com/{FB_VER}/dialog/oauth?" + urlencode({
            "client_id": cid, "config_id": ig_config_id(), "redirect_uri": redirect, "response_type": "code",
            "override_default_response_type": "true", "state": state})
    if platform == "facebook":
        return f"https://www.facebook.com/{FB_VER}/dialog/oauth?" + urlencode({
            "client_id": cid, "config_id": fb_config_id(), "redirect_uri": redirect, "response_type": "code",
            "override_default_response_type": "true", "state": state})
    if platform == "instagram":
        return "https://www.instagram.com/oauth/authorize?" + urlencode({
            "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": IG_SCOPES, "state": state})
    return "https://www.tiktok.com/v2/auth/authorize/?" + urlencode({
        "client_key": cid, "redirect_uri": redirect, "response_type": "code", "scope": TT_SCOPES, "state": state})


def connect_finish(platform: str, code: str, state: str) -> dict:
    _take_state(state, platform)
    code = (code or "").split("#")[0]           # Instagram adds "#_" to the code
    if not code:
        raise ValueError("The platform did not send a sign-in code. Try again.")
    return {"youtube": _youtube_finish, "instagram": _instagram_finish, "tiktok": _tiktok_finish,
            "facebook": _facebook_finish}[platform](code)


# ------------------------------------------------------------------ links the platforms can fetch a clip from
# Instagram takes a video by address, not as an upload. Each address works for one clip, for one hour, and is
# signed, so it cannot be guessed or changed to reach anything else.
def _link_key() -> bytes:
    f = config.DATA_DIR / "link.key"
    if not f.exists():
        with _lock:
            if not f.exists():
                f.write_bytes(secrets.token_bytes(32))
                try:
                    f.chmod(0o600)
                except OSError:
                    pass
    return f.read_bytes()


def clip_link(job_id: str, file_name: str, seconds: int = 3600) -> str:
    body = json.dumps([ctx.uid(), job_id, file_name, int(time.time() + seconds)], separators=(",", ":")).encode()
    b = base64.urlsafe_b64encode(body).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(hmac.new(_link_key(), b.encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
    return f"{config.PUBLIC_URL}/pub/{b}.{sig}.mp4"


def read_clip_link(token: str):
    """(user id, job id, file name) for a valid, unexpired link, else None."""
    try:
        b, sig = token.split(".")
        want = base64.urlsafe_b64encode(hmac.new(_link_key(), b.encode(), hashlib.sha256).digest()[:18]).decode().rstrip("=")
        if not hmac.compare_digest(sig, want):
            return None
        uid, job_id, name, until = json.loads(base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)))
        if time.time() > until or not re.fullmatch(r"[\w\-]+\.mp4", name):
            return None
        return uid, job_id, name
    except (ValueError, TypeError):
        return None


# ------------------------------------------------------------------ settings
_settings_mem: dict = {}


def settings() -> dict:
    u = ctx.uid()
    if u not in _settings_mem:
        _settings_mem[u] = {**SETTING_DEFAULTS, **_read("settings.json", {})}
    return dict(_settings_mem[u])


def save_settings(patch: dict) -> dict:
    with _lock:
        s = settings()
        for k, v in patch.items():
            if k not in SETTING_DEFAULTS:
                continue
            if k in BOOL_SETTINGS:
                v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "on", "yes")
            elif k in ("discover_accounts", "weekly_accounts"):
                v = ",".join(str(x).strip() for x in (v if isinstance(v, list) else str(v).split(",")) if str(x).strip())[:600]
            elif k in SETTING_RANGES:
                lo, hi = SETTING_RANGES[k]
                v = max(lo, min(hi, int(float(v))))
            elif k == "timezone":
                v = str(v).strip()[:60]
                if v and not valid_tz(v):
                    raise ValueError("That time zone isn't known. Use a name like Asia/Kolkata or Europe/London.")
            else:
                v = str(v).strip()[:300]
                if k == "discord_webhook" and v and not v.startswith("https://discord.com/api/webhooks/"):
                    raise ValueError("That doesn't look like a Discord webhook link.")
                if k in SECRET_KEYS and v == "":
                    continue  # blank means "keep what is saved"
            s[k] = v
        _write("settings.json", s)
        return s


def valid_tz(name: str) -> bool:
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(name)
        return True
    except Exception:  # noqa: BLE001
        return False


def tz():
    """The owner's time zone, for posting hours and "per day" limits; the server's own if none is set."""
    name = settings().get("timezone") or ""
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001
            pass
    return None


def public_settings() -> dict:
    s = settings()
    return {k: (bool(v) if k in SECRET_KEYS else v) for k, v in s.items()}


# ------------------------------------------------------------------ accounts
def _all() -> list:
    return [a for a in _read("accounts.json", []) if a.get("platform") in PLATFORM_NAMES]


def get(aid):
    return next((a for a in _all() if a["id"] == aid), None)


def list_accounts() -> list:
    return [{"id": a["id"], "platform": a["platform"], "label": PLATFORM_NAMES[a["platform"]], "name": a["name"],
             "added": a["added"], "detail": a.get("detail", ""), "paused": a.get("paused") or None,
             "can_edit": a.get("platform") == "youtube" and youtube_can_edit(a)} for a in _all()]


def pause_account(aid: str, why: str) -> bool:
    """Stop posting to one account (the platform blocked it, or its sign-in ran out). True the first time, so the
    owner is told once, not once per waiting clip."""
    with _lock:
        acc = get(aid)
        if not acc or acc.get("paused"):
            return False
        acc["paused"] = {"why": str(why)[:300], "at": time.time()}
        _put(acc)
        return True


def resume_account(aid: str):
    with _lock:
        acc = get(aid)
        if not acc:
            raise ValueError("That account is no longer connected.")
        acc.pop("paused", None)
        _put(acc)


def is_paused(aid: str) -> bool:
    acc = get(aid)
    return bool(acc and acc.get("paused"))


def revoke(acc: dict):
    """On disconnect, give the access back to the platform too, not only forget it here (YouTube's API rules ask
    for this). Best effort: the account is removed here whatever the platform says."""
    try:
        if acc.get("platform") == "youtube" and acc.get("refresh_token"):
            httpx.post("https://oauth2.googleapis.com/revoke", data={"token": acc["refresh_token"]}, timeout=15)
    except Exception:  # noqa: BLE001
        pass


def refresh_profiles(max_age_days: int = 25):
    """YouTube's rules: data read from the API is kept fresh (at most 30 days old). Re-read each channel's name and
    picture now and then; an account whose access was taken back is paused and the owner told."""
    for acc in _all():
        if acc.get("platform") != "youtube" or time.time() - acc.get("checked", acc.get("added", 0)) < max_age_days * 86400:
            continue
        try:
            ch = _check(httpx.get("https://www.googleapis.com/youtube/v3/channels", params={"part": "snippet", "mine": "true"},
                                  headers={"Authorization": f"Bearer {_yt_token(acc)}"}, timeout=30), "Reading the channel").json()
            item = (ch.get("items") or [{}])[0]
            acc.update(name=(item.get("snippet") or {}).get("title") or acc["name"], checked=time.time())
            _put(acc)
        except Exception as e:  # noqa: BLE001
            if block_kind(str(e)) == "blocked":
                if pause_account(acc["id"], str(e)):
                    from . import alerts
                    alerts.notify(f"{acc['name']} needs to be connected again: {blocked_reason(str(e))}", kind="post")


# What a platform says when it won't take posts from this account until the owner does something, as opposed to a
# one-off failure. "limit": a daily allowance ran out, so wait; "blocked": stop and tell the owner.
_BLOCKED = ("api access blocked", "error validating access token", "session has expired", "has not authorized",
            "invalid_grant", "token has been expired or revoked", "access token has expired", "oauthexception\",\"code\":190",
            "account confirmation", "checkpoint", "user is not authorized", "access_token_expired", "unauthorized",
            "the user has not granted", "permissions error", "\"code\":10,", "application does not have permission",
            "account_disabled", "accountsuspended", "youtubesignuprequired", "forbidden (403): {\"error\":{\"message\":\"(#10)")
_LIMIT = ("quotaexceeded", "uploadlimitexceeded", "ratelimitexceeded", "application request limit reached",
          "\"code\":4,", "\"code\":17,", "\"code\":32,", "\"code\":613,", "spam_risk_too_many_posts", "reached_active_user_cap")


def block_kind(error: str) -> str:
    low = str(error or "").lower().replace(" ", "")
    if any(k.replace(" ", "") in low for k in _LIMIT):
        return "limit"
    if any(k.replace(" ", "") in low for k in _BLOCKED) or " (401)" in str(error):
        return "blocked"
    return ""


def blocked_reason(error: str) -> str:
    low = str(error or "").lower()
    if "api access blocked" in low or "account confirmation" in low or "checkpoint" in low:
        return "the platform blocked API access for this account. Sign in to the platform's developer site and complete any confirmation it asks for, then press Resume."
    if "expired" in low or "invalid_grant" in low or "revoked" in low or "190" in low or "401" in low:
        return "its sign-in has run out or was taken back. Connect it again in Settings, Connected apps."
    return "the platform refused this account's posts. Check the account, then press Resume."


def _put(acc):
    with _lock:
        rest = [a for a in _all() if a["id"] != acc["id"]]
        _write("accounts.json", rest + [acc])


def remove(aid):
    with _lock:
        _write("accounts.json", [a for a in _all() if a["id"] != aid])


def _check(r, what):
    if r.status_code >= 400:
        raise RuntimeError(f"{what} failed ({r.status_code}): {r.text[:300]}")
    return r


# ------------------------------------------------------------------ YouTube
def youtube_ready() -> bool:
    return can_connect("youtube")


def _youtube_finish(code: str) -> dict:
    cid, secret = app_keys("google")
    tok = _check(httpx.post("https://oauth2.googleapis.com/token", data={
        "code": code, "client_id": cid, "client_secret": secret,
        "redirect_uri": redirect_for("youtube"), "grant_type": "authorization_code"}, timeout=30), "Google sign-in").json()
    if "refresh_token" not in tok:
        raise ValueError("Google did not return a long-lived sign-in. Remove HookReel's access in your Google account and connect again.")
    ch = _check(httpx.get("https://www.googleapis.com/youtube/v3/channels", params={"part": "snippet", "mine": "true"},
                          headers={"Authorization": f"Bearer {tok['access_token']}"}, timeout=30), "Reading the channel").json()
    if not ch.get("items"):
        raise ValueError("That Google account has no YouTube channel. Create one on YouTube, then connect again.")
    item = ch["items"][0]
    acc = {"id": f"yt_{item['id']}", "platform": "youtube", "name": item["snippet"]["title"], "added": time.time(),
           "refresh_token": tok["refresh_token"], "access_token": tok["access_token"], "scopes": tok.get("scope", ""),
           "expires": time.time() + tok.get("expires_in", 3600) - 60}
    _put(acc)
    return acc


def _yt_token(acc) -> str:
    if acc.get("expires", 0) > time.time():
        return acc["access_token"]
    cid, secret = app_keys("google")
    tok = _check(httpx.post("https://oauth2.googleapis.com/token", data={
        "client_id": cid, "client_secret": secret,
        "refresh_token": acc["refresh_token"], "grant_type": "refresh_token"}, timeout=30),
        "Refreshing the YouTube sign-in").json()
    acc.update(access_token=tok["access_token"], expires=time.time() + tok.get("expires_in", 3600) - 60)
    _put(acc)
    return acc["access_token"]


def youtube_upload(acc, path: Path, title: str, description: str, tags: list, privacy: str, short: bool = True):
    token = _yt_token(acc)
    meta = {"snippet": {"title": re.sub(r"[<>]", "", title)[:100] or "Clip", "description": re.sub(r"[<>]", "", description)[:4900],
                        "tags": tags[:15], "categoryId": "20"},
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}}
    size = path.stat().st_size
    start = _check(httpx.post("https://www.googleapis.com/upload/youtube/v3/videos",
                              params={"uploadType": "resumable", "part": "snippet,status"}, json=meta,
                              headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4",
                                       "X-Upload-Content-Length": str(size)}, timeout=60), "Starting the YouTube upload")
    with path.open("rb") as f:
        done = _check(httpx.put(start.headers["Location"], content=f.read(),
                                headers={"Authorization": f"Bearer {token}", "Content-Type": "video/mp4"}, timeout=900),
                      "Uploading to YouTube").json()
    got = (done.get("status") or {}).get("privacyStatus") or privacy
    note = YT_LOCKED if privacy != "private" and got == "private" else ""
    url = f"https://www.youtube.com/shorts/{done['id']}" if short else f"https://www.youtube.com/watch?v={done['id']}"
    return done["id"], url, note


def youtube_can_edit(acc) -> bool:
    return YT_EDIT in str(acc.get("scopes", "")).split()


def youtube_retitle(acc, video_id: str, title: str):
    """Change an uploaded video's title. The whole snippet is sent back as it is, so nothing else changes."""
    tok = _yt_token(acc)
    got = _check(httpx.get("https://www.googleapis.com/youtube/v3/videos", params={"part": "snippet", "id": video_id},
                           headers={"Authorization": f"Bearer {tok}"}, timeout=30), "Reading the video").json().get("items") or []
    if not got:
        raise RuntimeError("YouTube no longer has that video.")
    sn = got[0]["snippet"]
    body = {"id": video_id, "snippet": {"title": re.sub(r"[<>]", "", title)[:100], "categoryId": sn.get("categoryId", "20"),
                                        "description": sn.get("description", ""), "tags": sn.get("tags", []),
                                        "defaultLanguage": sn.get("defaultLanguage")}}
    body["snippet"] = {k: v for k, v in body["snippet"].items() if v is not None}
    _check(httpx.put("https://www.googleapis.com/youtube/v3/videos", params={"part": "snippet"}, json=body,
                     headers={"Authorization": f"Bearer {tok}"}, timeout=30), "Changing the title")


YT_LOCKED = ("YouTube locked this upload as private because the Google Cloud project hasn't passed YouTube's API audit yet. "
             "Uploads become public once the audit is approved. Until then, upload this clip by hand in YouTube Studio to post it publicly.")


def youtube_views(acc, ids: list) -> dict:
    out = {}
    for i in range(0, len(ids), 50):
        r = _check(httpx.get("https://www.googleapis.com/youtube/v3/videos",
                             params={"part": "statistics", "id": ",".join(ids[i:i + 50])},
                             headers={"Authorization": f"Bearer {_yt_token(acc)}"}, timeout=30), "Reading YouTube views").json()
        for it in r.get("items", []):
            out[it["id"]] = int(it["statistics"].get("viewCount", 0))
    return out


# ------------------------------------------------------------------ Instagram (Instagram Login, professional accounts)
def _instagram_finish(code: str) -> dict:
    if ig_config_id():
        return _instagram_unified_finish(code)
    cid, secret = app_keys("instagram")
    short = _check(httpx.post("https://api.instagram.com/oauth/access_token", data={
        "client_id": cid, "client_secret": secret, "grant_type": "authorization_code",
        "redirect_uri": redirect_for("instagram"), "code": code}, timeout=30), "Instagram sign-in").json()
    if isinstance(short.get("data"), list) and short["data"]:
        short = short["data"][0]
    if "instagram_business_content_publish" not in str(short.get("permissions", "instagram_business_content_publish")):
        raise ValueError("HookReel needs permission to publish. Connect again and leave every box ticked.")
    long = _check(httpx.get(f"{IG}/access_token", params={"grant_type": "ig_exchange_token", "client_secret": secret,
                                                         "access_token": short["access_token"]}, timeout=30),
                  "Keeping the Instagram sign-in").json()
    return _instagram_save(long["access_token"])


def _instagram_save(token: str) -> dict:
    me = _check(httpx.get(f"{IG}/me", params={"fields": "user_id,username,account_type"},
                          headers={"Authorization": f"Bearer {token}"}, timeout=30), "Reading the Instagram account").json()
    kind = str(me.get("account_type") or "")
    acc = {"id": f"ig_{me['user_id']}", "platform": "instagram", "name": "@" + me["username"], "added": time.time(),
           "user_id": str(me["user_id"]), "token": token, "token_time": time.time(),
           "detail": {"BUSINESS": "Business account", "MEDIA_CREATOR": "Creator account"}.get(kind.upper(), "")}
    _put(acc)
    return acc


def _instagram_unified_finish(code: str) -> dict:
    """Unified login: Facebook's dialog with the app's configuration. It hands back a token for the business
    portfolio's system user, with the Instagram account the person ticked."""
    cid, secret = app_keys("instagram")
    tok = _check(httpx.get(f"{FB}/oauth/access_token", params={
        "client_id": cid, "client_secret": secret, "redirect_uri": redirect_for("instagram"), "code": code},
        timeout=30), "Instagram sign-in").json()["access_token"]
    ids = []
    # The accounts granted to this token: first the ones Meta assigns, then the ids the grant itself names.
    try:
        r = httpx.get(f"{FB}/me/assigned_instagram_accounts", params={"fields": "id,username", "access_token": tok},
                      timeout=30)
        ids += [str(a["id"]) for a in (r.json().get("data") or []) if a.get("id")]
    except Exception:  # noqa: BLE001
        pass
    try:
        dbg = httpx.get(f"{FB}/debug_token", params={"input_token": tok, "access_token": f"{cid}|{secret}"},
                        timeout=30).json().get("data") or {}
        if not any(str(g.get("scope")) == "instagram_content_publish" for g in dbg.get("granular_scopes") or []):
            raise ValueError("HookReel needs permission to publish. Connect again and leave every box ticked.")
        for g in dbg.get("granular_scopes") or []:
            if str(g.get("scope")) in ("instagram_basic", "instagram_content_publish"):
                ids += [str(t) for t in g.get("target_ids") or []]
    except ValueError:
        raise
    except Exception:  # noqa: BLE001
        pass
    made = None
    for ig in dict.fromkeys(ids):
        r = httpx.get(f"{FB}/{ig}", params={"fields": "id,username", "access_token": tok}, timeout=30)
        if r.status_code != 200 or not r.json().get("username"):
            continue                       # an id this token cannot read (a Page, an ad account)
        me = r.json()
        made = {"id": f"ig_{me['id']}", "platform": "instagram", "name": "@" + me["username"], "added": time.time(),
                "user_id": str(me["id"]), "token": tok, "token_time": time.time(), "graph": FB,
                "detail": "Professional account (Unified login)"}
        _put(made)
    if not made:
        raise ValueError("No Instagram account came back. Connect again and tick your Instagram account, and make "
                         "sure it is a Creator or Business account in the same business portfolio as the Meta app.")
    return made


# ------------------------------------------------------------------ Facebook Pages (Reels), through the same Meta app
def _facebook_finish(code: str) -> dict:
    """Facebook Login for Business with the Pages configuration: every Page the person ticked becomes an account,
    with that Page's own token (Reels are posted as the Page)."""
    cid, secret = app_keys("instagram")
    tok = _check(httpx.get(f"{FB}/oauth/access_token", params={
        "client_id": cid, "client_secret": secret, "redirect_uri": redirect_for("facebook"), "code": code},
        timeout=30), "Facebook sign-in").json()["access_token"]
    pages = _check(httpx.get(f"{FB}/me/accounts", params={"fields": "id,name,access_token,tasks", "limit": 50,
                                                          "access_token": tok}, timeout=30), "Reading your Pages").json().get("data") or []
    made = None
    for pg in pages:
        if not pg.get("access_token"):
            continue
        made = {"id": f"fb_{pg['id']}", "platform": "facebook", "name": pg.get("name") or "Facebook Page", "added": time.time(),
                "page_id": str(pg["id"]), "token": pg["access_token"], "token_time": time.time(), "detail": "Facebook Page (Reels)"}
        _put(made)
    if not made:
        raise ValueError("No Facebook Page came back. Connect again and tick the Page to post to, and check the Page is "
                         "in the same business portfolio as the Meta app.")
    return made


def facebook_upload(acc, path: Path, caption: str):
    """A Reel on the Page: start an upload, send the file, then publish it with the caption."""
    page, tok = acc["page_id"], acc["token"]
    start = _check(httpx.post(f"{FB}/{page}/video_reels", data={"upload_phase": "start", "access_token": tok}, timeout=30),
                   "Starting the Facebook Reel").json()
    vid = start["video_id"]
    size = path.stat().st_size
    with path.open("rb") as f:
        _check(httpx.post(start.get("upload_url") or f"https://rupload.facebook.com/video-upload/{FB_VER}/{vid}",
                          headers={"Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(size)},
                          content=f.read(), timeout=900), "Uploading the Facebook Reel")
    _check(httpx.post(f"{FB}/{page}/video_reels", data={"upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED",
                                                        "description": caption[:2200], "access_token": tok}, timeout=60),
           "Publishing the Facebook Reel")
    return vid, f"https://www.facebook.com/reel/{vid}"


def facebook_views(acc, video_id: str):
    r = httpx.get(f"{FB}/{video_id}/video_insights", params={"metric": "blue_reels_play_count", "access_token": acc["token"]},
                  timeout=30)
    if r.status_code != 200:
        return None
    data = r.json().get("data") or []
    try:
        return int(data[0]["values"][0]["value"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def instagram_add(token: str) -> dict:
    """An account added with a token pasted from the Meta app dashboard (older way; Connect is the normal one)."""
    return _instagram_save(token.strip())


def _ig_token(acc) -> str:
    if acc.get("graph"):
        return acc["token"]              # a system-user token from Unified login: it does not run out
    if time.time() - acc.get("token_time", 0) > 7 * 86400:  # tokens last 60 days; refresh weekly
        try:
            r = _check(httpx.get(f"{IG}/refresh_access_token", params={"grant_type": "ig_refresh_token"},
                                 headers={"Authorization": f"Bearer {acc['token']}"}, timeout=30), "Refreshing").json()
            acc.update(token=r["access_token"], token_time=time.time())
            _put(acc)
        except Exception:  # noqa: BLE001 - keep using the current token until it truly expires
            pass
    return acc["token"]


def instagram_upload(acc, path: Path, caption: str, job_id: str = ""):
    """A Reel. On a public site Instagram fetches the clip from a one-hour signed link; on a computer it cannot
    reach, the file is sent instead (only possible for some app types)."""
    token = _ig_token(acc)
    auth = {"Authorization": f"Bearer {token}"}
    uid = acc["user_id"]
    IG = acc.get("graph") or IG_HOST  # noqa: N806 - graph.facebook.com for Unified login accounts
    if config.PUBLIC_URL.startswith("https://") and job_id:
        box = _check(httpx.post(f"{IG}/{uid}/media", data={"media_type": "REELS", "video_url": clip_link(job_id, path.name),
                                                           "caption": caption[:2200], "share_to_feed": "true"},
                                headers=auth, timeout=60), "Starting the Instagram post").json()
    else:
        box = _check(httpx.post(f"{IG}/{uid}/media", data={"media_type": "REELS", "upload_type": "resumable",
                                                           "caption": caption[:2200], "share_to_feed": "true"},
                                headers=auth, timeout=60), "Starting the Instagram upload").json()
        with path.open("rb") as f:
            _check(httpx.post(f"{IG_UPLOAD}/{box['id']}", content=f.read(),
                              headers={"Authorization": f"OAuth {token}", "offset": "0",
                                       "file_size": str(path.stat().st_size)}, timeout=900),
                   "Uploading to Instagram (posting from a computer needs a public https address)")
    for _ in range(90):
        st = _check(httpx.get(f"{IG}/{box['id']}", params={"fields": "status_code,status"}, headers=auth, timeout=30),
                    "Checking the Instagram upload").json()
        if st.get("status_code") in ("FINISHED", "PUBLISHED"):
            break
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram rejected the video: {st.get('status', st['status_code'])}")
        time.sleep(6)
    else:
        raise RuntimeError("Instagram took too long to process the video.")
    pub = _check(httpx.post(f"{IG}/{uid}/media_publish", data={"creation_id": box["id"]}, headers=auth, timeout=60),
                 "Publishing on Instagram").json()
    link = ""
    try:
        link = httpx.get(f"{IG}/{pub['id']}", params={"fields": "permalink"}, headers=auth, timeout=30).json().get("permalink", "")
    except Exception:  # noqa: BLE001
        pass
    return pub["id"], link


def instagram_views(acc, media_id: str):
    IG = acc.get("graph") or IG_HOST  # noqa: N806
    r = httpx.get(f"{IG}/{media_id}/insights", params={"metric": "views"},
                  headers={"Authorization": f"Bearer {_ig_token(acc)}"}, timeout=30)
    if r.status_code != 200:
        return None
    data = r.json().get("data", [])
    return int(data[0]["values"][0]["value"]) if data else None


# ------------------------------------------------------------------ TikTok (Login Kit + Content Posting API)
def _tt(r, what):
    """TikTok answers with an "error" object even on success; anything but "ok" is a failure."""
    try:
        data = r.json()
    except ValueError:
        data = {}
    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    if r.status_code >= 400 or (err and err.get("code") not in (None, "ok")) or (isinstance(data.get("error"), str)):
        code = err.get("code") or data.get("error") or r.status_code
        msg = err.get("message") or data.get("error_description") or r.text[:200]
        e = RuntimeError(f"{what} failed ({code}): {msg}")
        e.code = code
        raise e
    return data


def _tt_tokens(form: dict) -> dict:
    cid, secret = app_keys("tiktok")
    return _tt(httpx.post(f"{TT}/oauth/token/", data={"client_key": cid, "client_secret": secret, **form},
                          headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30), "TikTok sign-in")


def _tiktok_finish(code: str) -> dict:
    tok = _tt_tokens({"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_for("tiktok")})
    if "video.publish" not in str(tok.get("scope", "")):
        raise ValueError("HookReel needs permission to post videos. Connect again and allow posting.")
    acc = {"id": f"tt_{tok['open_id']}", "platform": "tiktok", "name": "TikTok account", "added": time.time(),
           "open_id": tok["open_id"], "access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
           "expires": time.time() + int(tok.get("expires_in", 7200)) - 120}
    try:
        info = _tiktok_creator(acc)
        acc["name"] = "@" + info["creator_username"] if info.get("creator_username") else info.get("creator_nickname") or acc["name"]
    except Exception:  # noqa: BLE001 - the name is only for showing
        pass
    _put(acc)
    return acc


def _tt_token(acc) -> str:
    if acc.get("expires", 0) > time.time():
        return acc["access_token"]
    tok = _tt_tokens({"grant_type": "refresh_token", "refresh_token": acc["refresh_token"]})
    # every refresh hands out a new refresh token and retires the old one: keep the new one straight away
    acc.update(access_token=tok["access_token"], refresh_token=tok.get("refresh_token", acc["refresh_token"]),
               expires=time.time() + int(tok.get("expires_in", 7200)) - 120)
    _put(acc)
    return acc["access_token"]


def _tt_post(acc, path_, body, what):
    return _tt(httpx.post(f"{TT}{path_}", json=body, timeout=60,
                          headers={"Authorization": f"Bearer {_tt_token(acc)}", "Content-Type": "application/json; charset=UTF-8"}),
               what).get("data") or {}


def _tiktok_creator(acc) -> dict:
    return _tt_post(acc, "/post/publish/creator_info/query/", {}, "Reading the TikTok account")


# HookReel's visibility setting -> what TikTok calls it, best first
TT_PRIVACY = {"public": ["PUBLIC_TO_EVERYONE", "FOLLOWER_OF_CREATOR", "MUTUAL_FOLLOW_FRIENDS"],
              "unlisted": ["MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR"], "private": ["SELF_ONLY"]}


def _tt_chunks(size: int) -> tuple:
    """(chunk size, how many). Up to 64 MB goes in one piece; bigger files in 10 MB pieces, the last one taking the rest."""
    if size <= 64_000_000:
        return size, 1
    return 10_000_000, size // 10_000_000


def tiktok_upload(acc, path: Path, caption: str, privacy: str = "public"):
    info = _tiktok_creator(acc)
    options = info.get("privacy_level_options") or ["SELF_ONLY"]
    level = next((p for p in TT_PRIVACY.get(privacy, ["SELF_ONLY"]) if p in options), "SELF_ONLY" if "SELF_ONLY" in options else options[0])
    size = path.stat().st_size
    chunk, count = _tt_chunks(size)

    def init(lv):
        return _tt_post(acc, "/post/publish/video/init/", {
            "post_info": {"title": caption[:2200], "privacy_level": lv, "disable_duet": False, "disable_comment": False,
                          "disable_stitch": False, "video_cover_timestamp_ms": 1000},
            "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": count}},
            "Starting the TikTok post")
    note = ""
    try:
        box = init(level)
    except RuntimeError as e:
        # A TikTok app that has not passed TikTok's review can only post privately: post privately, and say so.
        if "unaudited" not in str(getattr(e, "code", "")) or level == "SELF_ONLY" or "SELF_ONLY" not in options:
            raise
        level, note = "SELF_ONLY", "Posted as private: this server's TikTok app hasn't passed TikTok's review yet."
        box = init(level)
    with path.open("rb") as f:
        for n in range(count):
            first = n * chunk
            last = size - 1 if n == count - 1 else first + chunk - 1
            part = f.read(last - first + 1)
            r = httpx.put(box["upload_url"], content=part, timeout=900, headers={
                "Content-Type": "video/mp4", "Content-Length": str(len(part)), "Content-Range": f"bytes {first}-{last}/{size}"})
            if r.status_code not in (200, 201, 206):
                raise RuntimeError(f"Uploading to TikTok failed ({r.status_code}): {r.text[:200]}")
    for _ in range(120):
        st = _tt_post(acc, "/post/publish/status/fetch/", {"publish_id": box["publish_id"]}, "Checking the TikTok post")
        if st.get("status") == "PUBLISH_COMPLETE":
            break
        if st.get("status") == "FAILED":
            raise RuntimeError(f"TikTok did not publish the video: {st.get('fail_reason') or 'no reason given'}")
        time.sleep(5)
    else:
        raise RuntimeError("TikTok took too long to publish the video.")
    ids = st.get("publicaly_available_post_id") or st.get("publicly_available_post_id") or []
    user = info.get("creator_username") or ""
    url = f"https://www.tiktok.com/@{user}/video/{ids[0]}" if ids and user else ""
    if note:
        acc["detail"] = "Posts are private until this server's TikTok app is reviewed"
        _put(acc)
    return str(ids[0]) if ids else box["publish_id"], url
