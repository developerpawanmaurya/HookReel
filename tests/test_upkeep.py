"""Posting pace, posting hours, pausing an account the platform blocked, duplicate moments from two streams,
what-works insights, the AI finding a new model by itself, and freeing old recordings."""
import os, sys, tempfile, time
os.environ["HOOKREEL_DATA"] = tempfile.mkdtemp(prefix="hr-upk-"); os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")
from pathlib import Path
from unittest.mock import patch
from studio import accounts, ai, auth, creators, ctx, db, jobs, posting, upkeep
db.init()
fails = []
def check(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"   got {x!r}")); ok or fails.append(n)

u, _ = auth._create("p@example.com", "P", password_hash="x")
with ctx.as_user(u.id):
    accounts._put({"id": "ig_1", "platform": "instagram", "name": "@me", "added": time.time(), "token": "t"})
    accounts.save_settings({"timezone": "Asia/Kolkata", "min_gap_min": 20, "account_daily_max": 5})
    c = creators.create({"name": "Kai", "accounts": ["ig_1"], "post_gap_min": 30, "daily_cap": 10})

    def live_job(title, created, creator=c["id"], clips=(("clip01", 100, "Kai and Speed Crash the Car in GTA 6"),)):
        j = jobs.create({"type": "live", "url": "https://twitch.tv/x", "name": title}, {}, enqueue=False, creator=creator)
        j.update(kind="live", created=created, title=title, uploader=title.split()[0], status="done")
        (Path(j["dir"]) / "clips").mkdir(parents=True, exist_ok=True)
        for cid, start, t in clips:
            f = Path(j["dir"]) / "clips" / f"{cid}.mp4"; f.write_bytes(b"x")
            piece = Path(j["dir"]) / "clips" / f"{cid}.src.ts"; piece.write_bytes(b"x" * 5000)
            j["clips"].append({"id": cid, "status": "done", "file": f.name, "title": t, "description": "", "score": 80,
                               "start": start, "end": start + 30, "category": "funny", "src": str(piece)})
        jobs.save(j); return j

    # ---- pace
    t0 = time.time()
    j = live_job("Kai vs Speed GTA 6", t0 - 3600, clips=[(f"clip{i:02d}", i * 100, f"Moment {i}") for i in range(1, 8)])
    made = [posting.enqueue(j, cl, ["ig_1"])[0] for cl in j["clips"]]
    dues = sorted(p["due_at"] for p in made)
    gaps = [b - a for a, b in zip(dues, dues[1:])]
    check("queued clips are spaced by the larger of the creator's and the account's gap", all(g >= 30 * 60 - 1 for g in gaps), gaps[:3])
    days = {}
    for d in dues:
        days[posting._day(d)] = days.get(posting._day(d), 0) + 1
    check("no day gets more than the account's daily ceiling", max(days.values()) <= 5, days)

    # ---- the floor holds for "Post now" too
    for p in made:
        p["status"] = "cancelled"
    made[0].update(status="posted", posted_at=time.time() - 60)
    now_post = posting.enqueue(j, j["clips"][1], ["ig_1"], now=True)[0]
    check("a post-now right after another post waits for the account's gap", 18 * 60 < posting._floor_wait(now_post) <= 20 * 60, posting._floor_wait(now_post))
    made[0]["posted_at"] = time.time() - 3600
    check("...and goes at once when the account has been quiet", posting._floor_wait(now_post) == 0, posting._floor_wait(now_post))

    # ---- posting hours
    w = posting._window("18-23")
    t = posting._next_window_start(time.time(), w)
    check("posting hours: the next slot is inside them", posting._in_window(t, w) and 18 <= posting._local(t).hour < 23, posting._local(t))
    check("posting hours past midnight", posting._in_window(posting._local(time.time()).replace(hour=1).timestamp(), posting._window("22-2")))
    check("bad posting hours are refused", posting._window("25-3") is None and posting._window("") is None)

    # ---- blocked account
    check("Meta's 'API access blocked' is a block", accounts.block_kind('failed (400): {"error":{"message":"API access blocked.","code":200}}') == "blocked")
    check("an expired Google sign-in is a block", accounts.block_kind('failed (400): {"error": "invalid_grant"}') == "blocked")
    check("YouTube's upload quota is a limit, not a block", accounts.block_kind("failed (403): quotaExceeded") == "limit")
    check("an ordinary failure is neither", accounts.block_kind("failed (500): oops") == "")
    p = now_post
    with patch.object(accounts, "instagram_upload", side_effect=RuntimeError('Starting the Instagram post failed (400): {"error":{"message":"API access blocked.","code":200}}')), \
         patch.object(posting.alerts, "notify") as told:
        p["status"] = "posting"; posting._post(p)
        q = posting.enqueue(j, j["clips"][2], ["ig_1"], now=True)[0]; q["status"] = "posting"; posting._post(q)
    check("a blocked post goes back to waiting, not failed", p["status"] == "scheduled" and q["status"] == "scheduled", (p["status"], q["status"]))
    check("the account is paused", accounts.is_paused("ig_1"))
    check("the owner is told once, not once per clip", told.call_count == 1, told.call_count)
    check("the account list shows why", (accounts.list_accounts()[0]["paused"] or {}).get("why", "").startswith("Starting"))
    accounts.resume_account("ig_1")
    check("resume clears it", not accounts.is_paused("ig_1"))

    # ---- duplicates from two streams of one moment
    for x in posting._mine():
        x["status"] = "cancelled"
    s2 = creators.create({"name": "Speed", "accounts": ["ig_1"]})
    a = live_job("KAI VS SPEED: first to a million in GTA 6", t0 - 7200)
    b = live_job("SPEED VS KAI: first to a million in GTA 6", t0 - 7210, creator=s2["id"],
                 clips=(("clip01", 105, "Speed and Kai Crash the Car in GTA 6"),))
    posting.enqueue(a, a["clips"][0], ["ig_1"])
    check("the same moment from the other streamer is left out", posting.duplicate_of(b, b["clips"][0], ["ig_1"]) != "")
    far = live_job("Speed plays Fortnite", t0 - 90000, creator=s2["id"], clips=(("clip01", 105, "Speed wins a Fortnite match"),))
    check("a clip from another time is not a duplicate", posting.duplicate_of(far, far["clips"][0], ["ig_1"]) == "")
    other_acc = posting.duplicate_of(b, b["clips"][0], ["yt_other"])
    check("a duplicate only counts for the same account", other_acc == "", other_acc)

    # ---- insights
    for x in posting._mine():
        x.update(status="posted", posted_at=time.time() - 3 * 86400, views=1000)
    posting._mine()[0]["views"] = 50000
    for x in posting._mine()[-3:]:
        x["category"] = "fail"
    i = posting.insights()
    check("insights count only posts with views that are a day old", i["posts"] == len(posting._mine()), i["posts"])
    check("insights rank the best post first", i["top"][0]["views"] == 50000)
    check("there is a hint for the AI once there are enough posts", "funny" in posting.hint_for(c["id"]), posting.hint_for(c["id"]))

    # ---- freeing old recordings
    old = live_job("Old stream", t0 - 30 * 86400)
    piece = Path(old["clips"][0]["src"])
    for x in posting._mine():
        if x["job"] == old["id"]:
            x["status"] = "posted"
    r = upkeep.tidy()
    check("an old recording's pieces are deleted", not piece.exists() and r["jobs"] >= 1, r)
    check("...but its clip stays", (Path(old["dir"]) / "clips" / "clip01.mp4").exists())
    check("...and it is not freed twice", jobs.get(old["id"]).get("freed_at"))
    fresh = live_job("New stream", t0 - 3600)
    upkeep.tidy()
    check("a recent recording is kept", Path(fresh["clips"][0]["src"]).exists())

    # ---- creator settings
    try:
        creators.update(c["id"], {"post_window": "25-30"}); check("bad posting hours are refused in settings", False)
    except ValueError:
        check("bad posting hours are refused in settings", True)
    try:
        accounts.save_settings({"timezone": "Mars/Base"}); check("an unknown time zone is refused", False)
    except ValueError:
        check("an unknown time zone is refused", True)

# ---- the AI picks a new model by itself
ranked = ai._rank(["gemini-2.5-flash", "gemini-3.5-flash", "gemini-3.6-flash", "gemini-3.5-flash-image", "gemini-3.8-flash-tts",
                   "gemini-3-flash-preview", "gemini-3.1-pro-preview"], ["gemini-2.5-flash"])
check("a gone model is replaced by the newest of the same kind", ranked[0] == "gemini-3.6-flash", ranked)
check("image and speech models are never picked", not any("image" in m or "tts" in m for m in ranked), ranked)
sys.exit(1 if fails else 0)
