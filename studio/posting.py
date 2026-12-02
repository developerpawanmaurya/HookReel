"""Post queue: decides when each finished clip goes to which account, posts it, and tracks views."""
import secrets
import threading
import time
from pathlib import Path

import json

from . import accounts, alerts, config, creators, ctx, jobs, live

_lock = threading.RLock()
_FILE = config.DATA_DIR / "posts.json"
try:
    _posts: list = json.loads(_FILE.read_text(encoding="utf-8")) if _FILE.exists() else []
except ValueError:
    _posts = []


def _mine() -> list:
    u = ctx.uid()
    return [p for p in _posts if p.get("user") == u]
OPEN = ("scheduled", "posting")


def _save():
    with _lock:
        tmp = _FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_posts, indent=1), encoding="utf-8")
        tmp.replace(_FILE)


def forget(uid: str):
    """Drop everything queued or recorded for a deleted account, so nothing is posted or retried for it any more."""
    with _lock:
        for p in _posts:
            if p.get("user") == uid:
                p["status"] = "deleted"          # the posting loop may be holding this one already: it then skips it
        _posts[:] = [p for p in _posts if p.get("user") != uid]
        _save()


def _local(t):
    """A moment as the owner's clock reads it (their time zone from Settings, else the server's)."""
    import datetime as _dt
    z = accounts.tz()
    return _dt.datetime.fromtimestamp(t, z) if z else _dt.datetime.fromtimestamp(t)


def _day(t):
    return _local(t).strftime("%Y-%m-%d")


def _window(spec):
    """"18-23" -> (18, 23); "" -> None. The end hour is not included; "22-2" runs past midnight."""
    try:
        a, b = (int(x) for x in str(spec or "").split("-"))
        return (a, b) if 0 <= a < 24 and 0 < b <= 24 and a != b else None
    except ValueError:
        return None


def _in_window(t, w):
    if not w:
        return True
    h = _local(t).hour
    return w[0] <= h < w[1] if w[0] < w[1] else (h >= w[0] or h < w[1])


def _next_window_start(t, w):
    """The next time at or after t that is inside the posting hours."""
    if not w or _in_window(t, w):
        return t
    import datetime as _dt
    d = _local(t).replace(minute=0, second=0, microsecond=0)
    for _ in range(48):
        d += _dt.timedelta(hours=1)
        if _in_window(d.timestamp(), w):
            return d.timestamp()
    return t


def _next_day_start(t, w):
    import datetime as _dt
    d = (_local(t) + _dt.timedelta(days=1)).replace(hour=(w[0] if w else 9), minute=0, second=0, microsecond=0)
    return d.timestamp()


def _mirror(p):
    """Copy the post's state onto its clip so the clip card can show it."""
    job = jobs.get(p["job"])
    clip = next((c for c in job["clips"] if c["id"] == p["clip"]), None) if job else None
    if clip is not None:
        clip.setdefault("posts", {})[p["id"]] = {k: p.get(k) for k in ("account_name", "platform", "status", "url", "due_at", "error", "note")}
        jobs.save(job)


def _next_slot(account_id, gap_min, cap, window="", skip=None):
    """Earliest time that respects, for this account: the creator's gap and daily cap, the account's own gap and
    daily ceiling (whatever creator the clips are from), and the creator's posting hours."""
    st = accounts.settings()
    gap = max(gap_min, st["min_gap_min"]) * 60
    cap = min(cap, st["account_daily_max"])
    w = _window(window)
    mine = [p for p in _mine() if p["account"] == account_id and p["status"] in OPEN + ("posted",) and p is not skip]
    times = sorted(p.get("posted_at") or p["due_at"] for p in mine)
    t = _next_window_start(time.time(), w)
    for _ in range(400):
        clash = next((x for x in times if abs(x - t) < gap), None)
        if clash is not None:
            t = _next_window_start(clash + gap, w)
            continue
        if sum(1 for x in times if _day(x) == _day(t)) >= cap:
            t = _next_day_start(t, w)
            continue
        break
    return t


def _floor_wait(p) -> float:
    """For a post that is due now: how long until its account may post again (0 = go). This holds for "Post now"
    and retries too, so a pile of them goes out one by one, not in a burst."""
    st = accounts.settings()
    gap = st["min_gap_min"] * 60
    others = [x for x in _posts if x.get("user") == p.get("user") and x["account"] == p["account"] and x is not p]
    if any(x["status"] == "posting" for x in others):
        return 60
    last = max((x.get("posted_at") or 0 for x in others if x["status"] == "posted"), default=0)
    wait = last + gap - time.time()
    if wait > 0:
        return wait
    today = sum(1 for x in others if x["status"] == "posted" and _day(x["posted_at"]) == _day(time.time()))
    if today >= st["account_daily_max"]:
        return _next_day_start(time.time(), None) - time.time()
    return 0


def enqueue(job, clip, account_ids, now=False, again=False) -> list:
    from . import campaigns  # noqa: F401  (used below, imported late: campaigns imports this module)
    c = creators.get(job["creator"]) or creators.DEFAULTS
    made = []
    with _lock:
        for aid in account_ids:
            acc = accounts.get(aid)
            if not acc:
                continue
            if any(p["job"] == job["id"] and p["clip"] == clip["id"] and p["account"] == aid
                   and p["status"] in OPEN + (() if again else ("posted",)) for p in _mine()):
                continue  # never post the same clip to the same account twice, unless asked to post it again
            due = time.time() if now else _next_slot(aid, c["post_gap_min"], c["daily_cap"], c.get("post_window", ""))
            p = {"id": secrets.token_hex(8), "user": ctx.uid(), "job": job["id"], "clip": clip["id"], "creator": job["creator"],
                 "account": aid, "account_name": acc["name"], "platform": acc["platform"], "status": "scheduled",
                 "due_at": due, "created": time.time(), "title": clip.get("title") or clip.get("hook") or "Clip",
                 "score": clip.get("score", 0), "category": clip.get("category") or "other", "title_b": clip.get("title_b") or "",
                 "campaign": (campaigns.for_creator(job.get("creator")) or {}).get("id", ""), "tries": 0, "url": "", "remote_id": "", "error": None, "views": None}
            _posts.append(p)
            made.append(p)
        _save()
    for p in made:
        _mirror(p)
    return made


def on_clip_ready(job, clip):
    """Called once when a clip first finishes rendering."""
    c = creators.get(job["creator"])
    if clip.get("score", 0) >= 90:
        who = (c or {}).get("name") or job.get("uploader") or "a stream"
        alerts.notify(f"a {clip['score']}-score clip from {who} is ready: {clip.get('title') or clip.get('hook')}",
                      kind="clip", link=f"/app/creators/{job['creator']}" if job.get("creator") else "/app/videos")
    if not c or not c["autopost"] or not c["accounts"]:
        return
    if clip.get("score", 0) < c["post_min_score"]:
        return  # includes hand-made clips (score 0): those wait for you to press Post
    dup = duplicate_of(job, clip, c["accounts"])
    if dup:
        creators.log(c["id"], f"Not posted, already going out from {dup}: {clip.get('title') or clip.get('hook')}")
        return
    from . import phone
    if phone.ready() and phone.ask(job, clip, c):
        return                       # the owner decides on their phone
    made = enqueue(job, clip, c["accounts"])
    if made:
        creators.log(c["id"], f"Queued for {len(made)} account(s): {clip.get('title') or clip.get('hook')}")


def _words(text):
    import re as _re
    return {w for w in _re.findall(r"[a-z0-9]+", str(text or "").lower()) if len(w) > 2 and w not in _STOP}


_STOP = {"the", "and", "for", "with", "this", "that", "was", "his", "her", "gta", "live", "stream", "day", "you", "not", "are"}


def _similar(a, b) -> float:
    a, b = _words(a), _words(b)
    return len(a & b) / max(1, min(len(a), len(b))) if a and b else 0.0


def _wall(job, clip):
    """When a live clip happened, by the clock: recording start plus where it is in the recording."""
    return (job.get("created") or 0) + float(clip.get("start") or 0) if job.get("kind") == "live" else None


def duplicate_of(job, clip, account_ids) -> str:
    """Two streamers playing together (Kai Cenat and IShowSpeed in one lobby) are both recorded, so one moment can
    become two clips. If a clip from another stream, made at the same minute of the clock and about the same thing,
    is already going to the same account, this one is left out. Returns that other stream's name, or ""."""
    t = _wall(job, clip)
    if t is None:
        return ""
    for p in _mine():
        if p["account"] not in account_ids or p["job"] == job["id"] or p["status"] not in OPEN + ("posted",):
            continue
        other = jobs.get(p["job"])
        oc = next((c for c in (other or {}).get("clips", []) if c["id"] == p["clip"]), None)
        ot = _wall(other or {}, oc or {})
        if ot is None or abs(ot - t) > 45:
            continue
        same_stream = _similar(job.get("title"), other.get("title")) >= 0.5
        same_moment = _similar(f"{clip.get('title')} {clip.get('description')}", f"{oc.get('title')} {oc.get('description')}") >= 0.4
        if same_stream or same_moment:
            return other.get("uploader") or other.get("title") or "another stream"
    return ""


def _credit(job) -> str:
    """Who the clip is from, with a link to the original: fair to the streamer, and it keeps the post honest."""
    who = (job.get("uploader") or "").strip()
    src = (job.get("source") or {}).get("url") or ""
    if not who and not src.startswith("http"):
        return ""
    line = f"🎥 Clip from {who}'s stream" if who else "🎥 Original stream"
    return line + (f": {src}" if src.startswith("http") else "")


def _title(clip, job) -> str:
    """The clip's own title, or, for a clip picked without the AI, the streamer and the video it came from."""
    t = (clip.get("title") or "").strip()
    if t:
        return t[:100]
    who, vid = (job.get("uploader") or "").strip(), (job.get("title") or "").strip()
    t = f"{who}: {vid}" if who and vid and who.lower() not in vid.lower() else (vid or who or clip.get("hook") or "Clip")
    return t[:100]


def _caption(clip, creator, job=None):
    tags = " ".join("#" + h for h in clip.get("hashtags", []))
    from . import campaigns
    must = campaigns.caption_extra(creator.get("id"))      # a paid campaign's required tags or disclosure
    return "\n\n".join(x for x in (clip.get("description", ""), _credit(job or {}), tags, creator.get("post_footer", ""), must) if x)


def _post(p):
    job = jobs.get(p["job"])
    clip = next((c for c in job["clips"] if c["id"] == p["clip"]), None) if job else None
    acc = accounts.get(p["account"])
    try:
        if not clip or clip.get("status") != "done":
            raise RuntimeError("The clip no longer exists or is not finished.")
        if not acc:
            raise RuntimeError("That account was disconnected.")
        path = Path(job["dir"]) / "clips" / clip["file"]
        creator = creators.get(job["creator"]) or dict(creators.DEFAULTS, name="clips")
        title, cap = _title(clip, job), _caption(clip, creator, job)
        note = ""
        if acc["platform"] == "youtube":
            long_video = job.get("kind") == "compilation"       # a regular video, not a Short
            rid, url, note = accounts.youtube_upload(acc, path, title, cap if long_video else cap + "\n\n#Shorts",
                                                     clip.get("hashtags", []), creator["privacy"], short=not long_video)
        elif job.get("kind") == "compilation":
            raise RuntimeError("The weekly compilation is a landscape video, for YouTube only.")
        elif acc["platform"] == "instagram":
            rid, url = accounts.instagram_upload(acc, path, f"{title}\n\n{cap}", job["id"])
        elif acc["platform"] == "facebook":
            rid, url = accounts.facebook_upload(acc, path, f"{title}\n\n{cap}")
        elif acc["platform"] == "tiktok":
            rid, url = accounts.tiktok_upload(acc, path, f"{title}\n\n{cap}", creator["privacy"])
        else:
            raise RuntimeError("That kind of account is no longer supported.")
        p.update(status="posted", posted_at=time.time(), remote_id=rid, url=url, error=None, note=note)
        if p.get("campaign"):
            from . import campaigns
            campaigns.on_posted(p)       # the 30-minute submission clock starts now
        creators.log(p["creator"], f"Posted to {acc['name']}: {title}" + (" (YouTube kept it private)" if note else ""))
        if note:
            alerts.notify(f"{p['account_name']}: {note}", kind="post")
    except Exception as e:  # noqa: BLE001
        p["error"] = str(e)[-300:]
        kind = accounts.block_kind(str(e)) if acc else ""
        if kind == "blocked":
            # The platform won't take anything from this account until the owner acts: every clip waiting for it
            # would fail the same way. Stop this account, keep the clips waiting, and say so once.
            p.update(status="scheduled", due_at=time.time() + 600)
            if accounts.pause_account(acc["id"], str(e)):
                why = accounts.blocked_reason(str(e))
                creators.log(p["creator"], f"Posting to {acc['name']} paused: {why}")
                alerts.notify(f"posting to {acc['name']} is paused: {why}", kind="post")
            _save()
            _mirror(p)
            return
        if kind == "limit":
            # A daily allowance ran out (YouTube's upload quota, Instagram's posts per day): try tomorrow
            p.update(status="scheduled", due_at=_next_day_start(time.time(), None) + 900)
            _save()
            _mirror(p)
            return
        p["tries"] += 1
        if p["tries"] < 3 and clip and acc:
            p.update(status="scheduled", due_at=time.time() + 600)  # try again in 10 minutes
        else:
            p["status"] = "failed"
            creators.log(p["creator"], f"Post failed on {p['account_name']}: {p['error']}")
            alerts.notify(f"post failed on {p['account_name']} ({p['title']}): {p['error'][:200]}", kind="post")
    _save()
    _mirror(p)


_last_retry = [0.0]


def _run():
    while True:
        time.sleep(15)
        due = [p for p in list(_posts) if p["status"] == "scheduled" and p["due_at"] <= time.time() and p.get("user")]
        for p in due:
            try:
                with ctx.as_user(p["user"]):
                    if accounts.settings()["paused"]:
                        continue
                    if accounts.is_paused(p["account"]):
                        continue
                    if p.get("campaign"):
                        from . import campaigns
                        cmp = campaigns.get(p["campaign"])
                        if cmp and cmp["status"] != "active":
                            continue          # a paused or ended campaign: its clips wait
                    with _lock:
                        if p["status"] != "scheduled":
                            continue
                        wait = _floor_wait(p)
                        if wait > 0:
                            p["due_at"] = time.time() + wait
                            _save()
                            _mirror(p)
                            continue
                        p["status"] = "posting"
                    _post(p)
            except Exception:  # noqa: BLE001
                pass
        if time.time() - _last_retry[0] > 300:
            _last_retry[0] = time.time()
            from . import auth, campaigns
            for uid in auth.user_ids():
                try:
                    with ctx.as_user(uid):
                        campaigns.retry_blocked()
                except Exception:  # noqa: BLE001
                    pass
        for uid in {p.get("user") for p in list(_posts) if p.get("submit") == "due" and p.get("submit_by", 0) < time.time() - 60}:
            try:
                from . import campaigns
                with ctx.as_user(uid):
                    campaigns.watch_deadlines()
            except Exception:  # noqa: BLE001
                pass


def _stats_for(recent):
    for aid in {p["account"] for p in recent if p["platform"] == "youtube"}:
        acc = accounts.get(aid)
        if acc:
            views = accounts.youtube_views(acc, [p["remote_id"] for p in recent if p["account"] == aid])
            for p in recent:
                if p["account"] == aid and p["remote_id"] in views:
                    p["views"] = views[p["remote_id"]]
    for p in recent:
        acc = accounts.get(p["account"]) if p["platform"] in ("instagram", "facebook") else None
        if acc:
            v = (accounts.instagram_views if p["platform"] == "instagram" else accounts.facebook_views)(acc, p["remote_id"])
            if v is not None:
                p["views"] = v


TEST_AFTER_H = 6          # a title gets this long before it is judged
TEST_BELOW = 0.4          # ...and is swapped if it has under this share of the account's usual views


def _title_tests(recent):
    """Title testing (YouTube): a post that is doing much worse than this account usually does, six hours in, gets
    its second title. Each post is tried once; what happens afterwards shows in the views like any other post."""
    if not accounts.settings().get("title_test"):
        return
    for aid in {p["account"] for p in recent if p["platform"] == "youtube"}:
        acc = accounts.get(aid)
        if not acc or not accounts.youtube_can_edit(acc):
            continue
        settled = sorted(p["views"] for p in _mine() if p["account"] == aid and p["status"] == "posted"
                         and p.get("views") is not None and time.time() - (p.get("posted_at") or 0) > 86400)
        if len(settled) < 5:
            continue                       # nothing to compare with yet
        usual = settled[len(settled) // 2]
        for p in recent:
            age = time.time() - (p.get("posted_at") or 0)
            if p["account"] != aid or p.get("title_swapped") or not p.get("title_b") or p["title_b"] == p["title"] \
                    or not (TEST_AFTER_H * 3600 < age < 30 * 3600) or (p.get("views") or 0) >= usual * TEST_BELOW:
                continue
            try:
                accounts.youtube_retitle(acc, p["remote_id"], p["title_b"])
                p.update(title_swapped=time.time(), title_a=p["title"], title_a_views=p.get("views") or 0, title=p["title_b"])
                creators.log(p["creator"], f"Title test on {p['account_name']}: \"{p['title_a']}\" had {p['title_a_views']} views "
                                           f"after {int(age // 3600)}h, so it is now \"{p['title']}\"")
            except Exception as e:  # noqa: BLE001
                p["title_swapped"] = -1
                creators.log(p["creator"], f"Title test couldn't change the title: {str(e)[:150]}")


def _stats():
    while True:
        for uid in {p.get("user") for p in _posts if p.get("user")}:
            try:
                with ctx.as_user(uid):
                    recent = [p for p in _mine() if p["status"] == "posted" and time.time() - p["posted_at"] < 14 * 86400]
                    _stats_for(recent)
                    _title_tests(recent)
            except Exception:  # noqa: BLE001
                pass
        _save()
        time.sleep(1800)


def cancel(pid):
    with _lock:
        p = next((p for p in _mine() if p["id"] == pid), None)
        if not p or p["status"] != "scheduled":
            raise ValueError("Only posts that are still waiting can be cancelled.")
        p["status"] = "cancelled"
        _save()
    _mirror(p)


def retry(pid):
    with _lock:
        p = next((p for p in _mine() if p["id"] == pid), None)
        if not p or p["status"] not in ("failed", "cancelled"):
            raise ValueError("Only failed or cancelled posts can be retried.")
        c = creators.get(p["creator"]) or creators.DEFAULTS
        p.update(status="scheduled", tries=0, error=None,
                 due_at=_next_slot(p["account"], c["post_gap_min"], c["daily_cap"], c.get("post_window", ""), skip=p))
        _save()
    _mirror(p)
    return p["due_at"]


def overview() -> dict:
    today = _day(time.time())
    _posts = _mine()  # everything below is about the signed-in user only
    rows = []
    all_cs, all_js = creators.all_creators(), jobs.list_jobs()
    for c in all_cs:
        js = [j for j in all_js if j["creator"] == c["id"]]
        clips = [k for j in js for k in j["clips"] if k.get("status") == "done"]
        ps = [p for p in _posts if p["creator"] == c["id"]]
        views = sum(p["views"] or 0 for p in ps)
        rows.append({
            "id": c["id"], "name": c["name"],
            "state": "recording" if live.active_for(c["id"]) else "waiting" if c["auto_watch"] and c["channel"] else "idle",
            "autopost": c["autopost"] and bool(c["accounts"]),
            "clips_today": sum(1 for k in clips if _day(k.get("made_at", 0)) == today), "clips_total": len(clips),
            "posted_today": sum(1 for p in ps if p["status"] == "posted" and _day(p["posted_at"]) == today),
            "posted_total": sum(1 for p in ps if p["status"] == "posted"),
            "queued": sum(1 for p in ps if p["status"] in OPEN), "failed": sum(1 for p in ps if p["status"] == "failed"),
            "views": views, "earnings": round(views / 1000 * c["rate_per_1k"], 2)})
    names = {c["id"]: c["name"] for c in all_cs}
    queue = sorted((p for p in _posts if p["status"] in OPEN), key=lambda p: p["due_at"])
    done = sorted((p for p in _posts if p["status"] in ("posted", "failed")), key=lambda p: -(p.get("posted_at") or p["due_at"]))[:15]
    show = [{**{k: v for k, v in p.items() if k != "user"}, "creator_name": names.get(p["creator"], "")} for p in queue + done]
    # last 14 days, oldest first, for the home graph
    days = [_day(time.time() - 86400 * i) for i in range(13, -1, -1)]
    made, posted, views = {d: 0 for d in days}, {d: 0 for d in days}, {d: 0 for d in days}
    for j in all_js:
        for k in j["clips"]:
            d = _day(k.get("made_at") or j["created"])
            if k.get("status") == "done" and d in made:
                made[d] += 1
    for p in _posts:
        if p["status"] == "posted" and _day(p["posted_at"]) in posted:
            posted[_day(p["posted_at"])] += 1
            views[_day(p["posted_at"])] += p["views"] or 0
    daily = [{"day": d, "clips": made[d], "posted": posted[d], "views": views[d]} for d in days]
    return {"paused": accounts.settings()["paused"], "creators": rows, "posts": show, "daily": daily,
            "alerts": alerts.configured(), "recording": len(live.active_mine())}


def _category(p):
    if p.get("category"):
        return p["category"]
    job = jobs.get(p["job"])
    clip = next((c for c in (job or {}).get("clips", []) if c["id"] == p["clip"]), None)
    p["category"] = (clip or {}).get("category") or "other"
    return p["category"]


def insights(creator_id=None, min_age_h=24) -> dict:
    """What has worked, from the views each post has had: by creator, by kind of moment, by hour of posting, and
    the best posts. Only posts at least a day old count, so a post from an hour ago doesn't pull an average down."""
    ps = [p for p in _mine() if p["status"] == "posted" and p.get("views") is not None
          and time.time() - (p.get("posted_at") or 0) > min_age_h * 3600
          and (creator_id is None or p["creator"] == creator_id)]
    names = {c["id"]: c["name"] for c in creators.all_creators()}

    def table(key):
        groups = {}
        for p in ps:
            groups.setdefault(key(p), []).append(p["views"])
        rows = [{"key": k, "posts": len(v), "avg_views": round(sum(v) / len(v))} for k, v in groups.items()]
        return sorted(rows, key=lambda r: -r["avg_views"])

    by_creator = [dict(r, name=names.get(r["key"]) or ("Videos added by hand" if not r["key"] else r["key"])) for r in table(lambda p: p["creator"])]
    by_kind = table(_category)
    by_hour = sorted(table(lambda p: _local(p["posted_at"]).hour), key=lambda r: r["key"])
    by_platform = table(lambda p: p["platform"])
    top = sorted(ps, key=lambda p: -p["views"])[:5]
    best_hours = [r["key"] for r in sorted((r for r in by_hour if r["posts"] >= 2), key=lambda r: -r["avg_views"])[:3]]
    return {"posts": len(ps), "by_creator": by_creator, "earnings": earnings(), "by_kind": by_kind, "by_hour": by_hour, "by_platform": by_platform,
            "best_hours": best_hours,
            "top": [{"title": p["title"], "views": p["views"], "url": p.get("url"), "platform": p["platform"],
                     "creator": names.get(p["creator"], "")} for p in top]}


def earnings() -> dict:
    """Estimated campaign pay: each creator's views (all posts, any age) times their pay per 1,000 views, all time and
    this month by the owner's clock. Only creators with a pay rate set are counted."""
    month = _local(time.time()).strftime("%Y-%m")
    rows = []
    for c in creators.all_creators():
        rate = float(c.get("rate_per_1k") or 0)
        if rate <= 0:
            continue
        ps = [p for p in _mine() if p["creator"] == c["id"] and p["status"] == "posted"]
        views = sum(p.get("views") or 0 for p in ps)
        mviews = sum(p.get("views") or 0 for p in ps if _local(p.get("posted_at") or 0).strftime("%Y-%m") == month)
        rows.append({"id": c["id"], "name": c["name"], "rate": rate, "views": views, "month_views": mviews,
                     "total": round(views / 1000 * rate, 2), "month": round(mviews / 1000 * rate, 2), "posts": len(ps)})
    rows.sort(key=lambda r: -r["total"])
    return {"rows": rows, "total": round(sum(r["total"] for r in rows), 2), "month": round(sum(r["month"] for r in rows), 2),
            "month_name": _local(time.time()).strftime("%B")}


def hint_for(creator_id) -> str:
    """A line for the AI that picks clips: the kinds of moments that have done best for this creator so far."""
    try:
        i = insights(creator_id)
    except Exception:  # noqa: BLE001
        return ""
    rows = [r for r in i["by_kind"] if r["posts"] >= 2]
    if i["posts"] < 6 or len(rows) < 2:
        return ""
    parts = "; ".join(f"{r['key']} {r['avg_views']:,} views" for r in rows[:5])
    return ("\nWhat has done best on this channel so far (average views per post, by kind of moment): " + parts +
            ". Give a little more weight to the kinds that do well, but never call a moment something it is not.\n")


def digest_text() -> str:
    o = overview()
    lines = ["HookReel daily summary"]
    for r in o["creators"]:
        lines.append(f"- {r['name']}: {r['state']}, {r['clips_today']} clips today, {r['posted_today']} posted today, "
                     f"{r['queued']} waiting, {r['failed']} failed, {r['views']} views")
    if not o["creators"]:
        lines.append("No creators set up yet.")
    if o["paused"]:
        lines.append("Posting is paused.")
    return "\n".join(lines)


def start():
    with _lock:
        for p in _posts:
            if p["status"] == "posting":  # interrupted mid-upload last time
                p.update(status="failed", error="The studio closed during this upload. Check the account, then retry.")
        _save()
    jobs.on_clip_ready.append(on_clip_ready)
    threading.Thread(target=_run, daemon=True).start()
    threading.Thread(target=_stats, daemon=True).start()
    threading.Thread(target=alerts.digest_loop, args=(digest_text,), daemon=True).start()
    threading.Thread(target=alerts.keep_awake_loop,
                     args=(lambda: bool(live.active()) or any(p["status"] in OPEN for p in _posts),), daemon=True).start()
