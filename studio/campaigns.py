"""Paid clipping campaigns: creators and brands who pay per 1,000 views for clips of them (Content Rewards on Whop,
Vyro, ClipFarm and the like). HookReel runs the whole funnel except the one step those marketplaces keep for
themselves: joining a campaign and submitting each post happen in the marketplace's own app (none has an API), and a
post has to be submitted within 30 minutes of going up.

The funnel, per campaign:
  sources  -> the creator's channels are recorded (live or new uploads) and the permitted video links are clipped
  clips    -> made to the campaign's length rules, with its required tags/disclosure added to every caption
  posted   -> to the accounts you connected to that marketplace, on the platforms the campaign accepts
  submit   -> your phone gets the post link the moment it is up, with the 30-minute deadline; you tap Submitted
  approved -> you mark what the campaign approved or rejected
  paid     -> views (read from the platforms) x the rate, with the campaign's minimum and cap, less the marketplace fee
"""
import hashlib
import json
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

import httpx

from . import accounts, config, ctx

SUBMIT_WINDOW_MIN = 30
PLATFORMS = ("youtube", "instagram", "tiktok", "facebook")
DEFAULTS = {"name": "", "link": "", "marketplace": "Content Rewards", "creator_name": "", "rate_per_1k": 1.0,
            "min_payout": 0.0, "max_payout": 0.0, "fee_pct": 10.0, "budget_left": 0.0, "platforms": ["youtube", "instagram", "tiktok"],
            "required_text": "", "sources": [], "min_len": 15, "max_len": 60, "min_score": 75, "accounts": [], "status": "active",
            "notes": "", "creator_id": "", "done_links": [], "created": 0.0, "language": "en",
            # a badge or watermark the campaign wants on screen the whole clip, and a video it wants at the end
            "overlay_url": "", "overlay_pos": "bottom", "overlay_width": 45, "outro_url": ""}
_lock = threading.RLock()


def _file():
    return config.user_dir(ctx.uid()) / "campaigns.json"


def _load() -> dict:
    try:
        return json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(data: dict):
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(f)
    ctx.bump()


def all_campaigns() -> list:
    return sorted((dict(DEFAULTS, **c) for c in _load().values()), key=lambda c: (c["status"] != "active", -c.get("created", 0)))


def get(cid):
    c = _load().get(str(cid or ""))
    return dict(DEFAULTS, **c) if c else None


def for_creator(creator_id):
    """The active campaign a creator's clips are made for, if any."""
    if not creator_id:
        return None
    return next((c for c in all_campaigns() if c["creator_id"] == creator_id and c["status"] == "active"), None)


def _num(v, lo, hi, name):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number.")
    if not lo <= x <= hi:
        raise ValueError(f"{name} must be between {lo:g} and {hi:g}.")
    return round(x, 4)


def _clean(d: dict) -> dict:
    out = {}
    for k, v in d.items():
        if k not in DEFAULTS or k in ("creator_id", "done_links", "created"):
            continue
        if k in ("name", "creator_name", "marketplace"):
            v = re.sub(r"\s+", " ", str(v)).strip()[:80]
        elif k == "link":
            v = str(v).strip()[:500]
            if v and not v.startswith("https://"):
                raise ValueError("The campaign link should start with https://")
        elif k in ("required_text", "notes"):
            v = str(v).strip()[:600]
        elif k == "rate_per_1k":
            v = _num(v, 0, 100, "Pay per 1,000 views")
        elif k in ("min_payout", "max_payout", "budget_left"):
            v = _num(v or 0, 0, 10_000_000, "That amount")
        elif k == "fee_pct":
            v = _num(v, 0, 50, "The marketplace fee")
        elif k in ("min_len", "max_len"):
            v = int(_num(v, 5, 180, "Clip length"))
        elif k == "min_score":
            v = int(_num(v, 0, 100, "The lowest score"))
        elif k == "platforms":
            v = [p for p in (v if isinstance(v, list) else str(v).split(",")) if p in PLATFORMS]
        elif k == "accounts":
            v = [str(a) for a in (v if isinstance(v, list) else str(v).split(",")) if accounts.get(str(a))]
        elif k == "sources":
            lines = v if isinstance(v, list) else str(v).splitlines()
            v = []
            for line in lines:
                line = line.strip()
                if line and not line.startswith("https://"):
                    raise ValueError(f"Each source is a link starting with https://, one per line: {line[:60]}")
                if line and line not in v:
                    v.append(line[:400])
            v = v[:50]
        elif k in ("overlay_url", "outro_url"):
            v = str(v or "").strip()[:600]
            if v and not v.startswith("https://"):
                raise ValueError("The overlay and ending video are links starting with https:// (a Google Drive file link works).")
        elif k == "overlay_pos":
            v = v if v in ("top", "middle", "bottom") else "bottom"
        elif k == "overlay_width":
            v = int(_num(v, 10, 100, "The overlay width"))
        elif k == "status":
            v = v if v in ("active", "paused", "ended") else "active"
        elif k == "language":
            v = v if v in ("en", "hinglish") else "en"
        out[k] = v
    return out


def save(data: dict, cid=None) -> dict:
    with _lock:
        all_ = _load()
        c = dict(DEFAULTS, **(all_.get(cid) or {})) if cid else dict(DEFAULTS, created=time.time())
        if cid and cid not in all_:
            raise KeyError(cid)
        c.update(_clean(data))
        if not c["name"]:
            raise ValueError("Give the campaign a name (what the marketplace calls it).")
        if c["min_len"] >= c["max_len"]:
            raise ValueError("The shortest clip must be shorter than the longest.")
        if c["max_payout"] and c["min_payout"] > c["max_payout"]:
            raise ValueError("The minimum payout is above the cap.")
        c["id"] = cid or uuid.uuid4().hex[:10]
        all_[c["id"]] = c
        _save(all_)
    connect(c["id"])
    return get(c["id"])


def remove(cid):
    from . import creators
    with _lock:
        all_ = _load()
        c = all_.pop(cid, None)
        _save(all_)
    if c and c.get("creator_id") and creators.get(c["creator_id"]):
        creators.update(c["creator_id"], {"auto_watch": False, "autopost": False, "campaign": ""})


def _post_accounts(c) -> list:
    return [a for a in c["accounts"] if (accounts.get(a) or {}).get("platform") in c["platforms"]]


def connect(cid):
    """Make the campaign's creator do what the campaign needs: record their channels, clip to its rules, post to its
    accounts. Video links are queued once each."""
    from . import creators, jobs, live
    c = get(cid)
    if not c:
        return
    channels = [u for u in c["sources"] if _is_channel(u)]
    videos = [u for u in c["sources"] if not _is_channel(u)]
    active = c["status"] == "active"
    settings = {"auto_watch": bool(channels) and active, "autopost": active and bool(_post_accounts(c)),
                "accounts": _post_accounts(c), "post_min_score": c["min_score"], "min_len": c["min_len"],
                "max_len": c["max_len"], "title_lang": c["language"], "campaign": cid}
    if channels:
        settings["channels"] = {creators.platform_key(u): u for u in channels}
        settings["channel"] = channels[0]
    cr = creators.get(c["creator_id"]) if c["creator_id"] else None
    if not cr:
        name = c["creator_name"] or c["name"]
        cr = next((x for x in creators.all_creators() if x["name"].lower() == name.lower()), None) \
            or creators.create({"name": name[:60]})
        _set(cid, creator_id=cr["id"])
    creators.update(cr["id"], settings)
    creators.log(cr["id"], f"Clipping for the paid campaign \"{c['name']}\" ({c['rate_per_1k']:g} per 1,000 views)")
    if not active:
        return
    for ch in channels:
        try:
            live.check_now(cr["id"])
            break
        except Exception:  # noqa: BLE001
            pass
    done = set(c["done_links"])
    for url in videos:
        if url in done:
            continue
        try:
            jobs.create({"type": "url", "url": url, "name": c["name"]},
                        {"min_len": c["min_len"], "max_len": c["max_len"]}, creator=cr["id"])
            done.add(url)
        except Exception:  # noqa: BLE001
            pass
    _set(cid, done_links=sorted(done))


def retry_blocked():
    """A campaign video that YouTube refused to hand over is tried again once YouTube lets the server back in,
    instead of staying failed. Runs every few minutes."""
    from . import jobs, media
    if media.youtube_paused():
        return
    for c in all_campaigns():
        if c["status"] != "active" or not c["creator_id"]:
            continue
        mine = [j for j in jobs.list_jobs() if j.get("creator") == c["creator_id"]]
        for url in [u for u in c["sources"] if not _is_channel(u)]:
            latest = next((j for j in mine if (j.get("source") or {}).get("url") == url), None)   # newest first
            if latest and latest.get("status") == "error" and "YouTube isn't letting" in str(latest.get("error") or ""):
                try:
                    jobs.create({"type": "url", "url": url, "name": c["name"]},
                                {"min_len": c["min_len"], "max_len": c["max_len"]}, creator=c["creator_id"])
                    jobs.delete(latest["id"])
                except Exception:  # noqa: BLE001
                    pass
                if media.youtube_paused():
                    return


def _set(cid, **kw):
    with _lock:
        all_ = _load()
        if cid in all_:
            all_[cid].update(kw)
            _save(all_)


def _is_channel(url: str) -> bool:
    """A channel (recorded when live) rather than one video to clip."""
    u = url.lower()
    if "youtube.com/watch" in u or "youtu.be/" in u or "/videos/" in u or "/clip/" in u or "drive.google" in u or "/shorts/" in u:
        return False
    return bool(re.search(r"(youtube\.com/(@|channel/|c/)|twitch\.tv/[\w]+/?$|kick\.com/[\w-]+/?$)", u))


# ---------------------------------------------------------------- captions and submissions
def caption_extra(creator_id) -> str:
    c = for_creator(creator_id)
    return c["required_text"] if c and c["required_text"] else ""


def on_posted(p):
    """A campaign post just went up: start its 30-minute submission clock and tell the owner's phone now."""
    c = get(p.get("campaign"))
    if not c:
        return
    p["submit"] = "due"
    p["submit_by"] = (p.get("posted_at") or time.time()) + SUBMIT_WINDOW_MIN * 60
    from . import alerts, phone
    text = (f"Submit now (30 min): {c['name']} on {p['account_name']}\n{p.get('url') or ''}"
            + (f"\nCampaign: {c['link']}" if c["link"] else ""))
    sent = False
    try:
        sent = phone.ask_submit(p, c, text)
    except Exception:  # noqa: BLE001
        sent = False
    if not sent:
        alerts.notify(text, kind="post", link="/app/campaigns")


def mark(post_id: str, state: str):
    """submitted, missed, approved, rejected, or back to due."""
    from . import posting
    if state not in ("submitted", "missed", "approved", "rejected", "due"):
        raise ValueError("Unknown state.")
    with posting._lock:
        p = next((x for x in posting._mine() if x["id"] == post_id and x.get("campaign")), None)
        if not p:
            raise KeyError(post_id)
        p["submit"] = state
        p[f"{state}_at"] = time.time()
        posting._save()
    ctx.bump()
    return p


def payout(c, views, state) -> float:
    """What one post earns: nothing until it has views worth the minimum, at most the cap, less the fee. Posts that
    were rejected or never submitted earn nothing."""
    if state in ("rejected", "missed", "due", None, "") or not views:
        return 0.0
    gross = views / 1000 * c["rate_per_1k"]
    if c["min_payout"] and gross < c["min_payout"]:
        return 0.0
    if c["max_payout"]:
        gross = min(gross, c["max_payout"])
    return round(gross * (1 - c["fee_pct"] / 100), 2)


def funnel(c) -> dict:
    """Every stage of one campaign, from clips made to money."""
    from . import jobs, posting
    made = 0
    if c["creator_id"]:
        for j in jobs.list_jobs():
            if j.get("creator") == c["creator_id"] and (j.get("created") or 0) >= c["created"] - 60:
                made += sum(1 for cl in j.get("clips", []) if cl.get("status") == "done")
    ps = [p for p in posting._mine() if p.get("campaign") == c["id"]]
    posted = [p for p in ps if p["status"] == "posted"]
    submitted = [p for p in posted if p.get("submit") in ("submitted", "approved", "rejected")]
    approved = [p for p in posted if p.get("submit") == "approved"]
    views = sum(p.get("views") or 0 for p in submitted if p.get("submit") != "rejected")
    est = round(sum(payout(c, p.get("views") or 0, p.get("submit")) for p in posted), 2)
    sure = round(sum(payout(c, p.get("views") or 0, "approved") for p in approved), 2)
    return {"made": max(made, len(ps)), "queued": sum(1 for p in ps if p["status"] in posting.OPEN), "posted": len(posted),
            "submitted": len(submitted), "approved": len(approved),
            "rejected": sum(1 for p in posted if p.get("submit") == "rejected"),
            "missed": sum(1 for p in posted if p.get("submit") == "missed"), "views": views,
            "earned_est": est, "earned_approved": sure,
            "per_post": round(est / len(submitted), 2) if submitted else 0.0}


def to_submit() -> list:
    """Campaign posts waiting to be submitted, soonest deadline first (including ones just past it, for an hour)."""
    from . import posting
    names = {c["id"]: c for c in all_campaigns()}
    out = []
    for p in posting._mine():
        if p.get("campaign") in names and p.get("submit") == "due" and p.get("submit_by", 0) > time.time() - 3600:
            c = names[p["campaign"]]
            out.append({"id": p["id"], "campaign": c["name"], "campaign_link": c["link"], "account": p["account_name"],
                        "platform": p["platform"], "url": p.get("url"), "title": p["title"], "submit_by": p["submit_by"]})
    return sorted(out, key=lambda x: x["submit_by"])


def overview() -> dict:
    from . import posting
    cs = all_campaigns()
    rows = []
    for c in cs:
        f = funnel(c)
        rows.append(dict(c, funnel=f))
    total = {k: sum(r["funnel"][k] for r in rows) for k in ("made", "posted", "submitted", "approved", "views")}
    total["earned_est"] = round(sum(r["funnel"]["earned_est"] for r in rows), 2)
    total["earned_approved"] = round(sum(r["funnel"]["earned_approved"] for r in rows), 2)
    posts = {c["id"]: [] for c in cs}
    for p in posting._mine():
        if p.get("campaign") in posts and p["status"] in ("posted",) + posting.OPEN:
            posts[p["campaign"]].append({"id": p["id"], "title": p["title"], "account": p["account_name"], "platform": p["platform"],
                                         "status": p["status"], "submit": p.get("submit") or "", "url": p.get("url"),
                                         "views": p.get("views"), "posted_at": p.get("posted_at"), "due_at": p.get("due_at"),
                                         "earned": payout(next(c for c in cs if c["id"] == p["campaign"]), p.get("views") or 0, p.get("submit"))})
    for r in rows:
        r["posts"] = sorted(posts.get(r["id"], []), key=lambda x: -(x.get("posted_at") or x.get("due_at") or 0))[:60]
    return {"campaigns": rows, "total": total, "to_submit": to_submit(), "window_min": SUBMIT_WINDOW_MIN}


def watch_deadlines():
    """Posts nobody submitted in time are marked missed (so the funnel shows where clips are lost)."""
    from . import posting
    changed = False
    for p in posting._mine():
        if p.get("submit") == "due" and p.get("submit_by", 0) < time.time() - 60:
            p["submit"] = "missed"
            changed = True
    if changed:
        posting._save()
        ctx.bump()


# ---------------------------------------------------------------- the campaign's own overlay and ending video
def _direct(url: str) -> str:
    """A Google Drive file link as a direct download; other links as they are."""
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:export=download&)?id=)([\w-]{20,})", url)
    return f"https://drive.usercontent.google.com/download?id={m.group(1)}&export=download&confirm=t" if m else url


def asset(url: str, kind: str) -> Path:
    """Fetch a campaign asset once and keep it; later clips use the kept copy."""
    folder = config.user_dir(ctx.uid()) / "campaign_assets"
    folder.mkdir(parents=True, exist_ok=True)
    ext = ".png" if kind == "overlay" else ".mp4"
    path = folder / (hashlib.sha1(url.encode()).hexdigest()[:16] + ext)
    if path.is_file() and path.stat().st_size > 0:
        return path
    with httpx.stream("GET", _direct(url), follow_redirects=True, timeout=120) as r:
        if r.status_code != 200:
            raise RuntimeError(f"couldn't download the campaign's {kind} ({r.status_code}). Check the link is shared with anyone.")
        ctype = r.headers.get("content-type", "")
        if "text/html" in ctype:
            raise RuntimeError(f"the {kind} link opens a web page, not a file. Use a direct or Google Drive file link.")
        tmp = path.with_suffix(".part")
        size = 0
        with tmp.open("wb") as f:
            for chunk in r.iter_bytes(1 << 16):
                size += len(chunk)
                if size > 300_000_000:
                    raise RuntimeError(f"the {kind} is too large.")
                f.write(chunk)
    tmp.replace(path)
    return path


def _has_audio(path: Path) -> bool:
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=60)
    return bool(p.stdout.strip())


def _length(path: Path) -> float:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=60)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 1.0


def finish_clip(job, clip, path: Path) -> bool:
    """Put the campaign's overlay on the clip and its ending video after it. True if the clip was changed."""
    c = for_creator(job.get("creator"))
    if not c or not (c["overlay_url"] or c["outro_url"]):
        return False
    W, H = 1080, 1920
    ins = ["-i", str(path)]
    graph, v, a = [], "[0:v]", "[0:a]"
    if c["overlay_url"]:
        ins += ["-loop", "1", "-i", str(asset(c["overlay_url"], "overlay"))]
        ow = int(W * c["overlay_width"] / 100) // 2 * 2
        y = {"top": "H*0.07", "middle": "(H-h)/2", "bottom": "H*0.80-h/2"}[c["overlay_pos"]]
        graph.append(f"[1:v]scale={ow}:-2,format=rgba[ov]")
        graph.append(f"{v}[ov]overlay=x=(W-w)/2:y={y}:shortest=1,setsar=1,fps=30,format=yuv420p[vm]")
        v = "[vm]"
    else:
        graph.append(f"{v}setsar=1,fps=30,format=yuv420p[vm]")
        v = "[vm]"
    graph.append(f"{a}aresample=48000,aformat=channel_layouts=stereo[am]")
    a = "[am]"
    if c["outro_url"]:
        outro = asset(c["outro_url"], "outro")
        n = len([x for x in ins if x == "-i"])
        ins += ["-i", str(outro)]
        graph.append(f"[{n}:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black,"
                     f"setsar=1,fps=30,format=yuv420p[ov2]")
        if _has_audio(outro):
            graph.append(f"[{n}:a]aresample=48000,aformat=channel_layouts=stereo[oa]")
        else:                                   # a silent ending video still needs a sound track to join on
            ins += ["-f", "lavfi", "-t", f"{_length(outro):.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
            graph.append(f"[{n + 1}:a]anull[oa]")
        graph.append(f"{v}{a}[ov2][oa]concat=n=2:v=1:a=1[vf][af]")
        v, a = "[vf]", "[af]"
    tmp = path.with_name(path.stem + ".campaign.mp4")
    cmd = ["ffmpeg", "-y", "-v", "error", *ins, "-filter_complex", ";".join(graph), "-map", v, "-map", a,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k",
           "-movflags", "+faststart", str(tmp)]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if p.returncode != 0:
        raise RuntimeError("couldn't add the campaign's overlay or ending video: " + p.stderr[-300:])
    tmp.replace(path)
    return True
