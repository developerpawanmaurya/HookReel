"""Finding streams, approving from the phone, the weekly compilation, title tests and campaign earnings."""
import os, shutil, subprocess, sys, tempfile, time
os.environ["HOOKREEL_DATA"] = tempfile.mkdtemp(prefix="hr-grow-"); os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")
from pathlib import Path
from unittest.mock import patch
from studio import accounts, auth, config, creators, ctx, db, discover, jobs, phone, posting, weekly
db.init()
for f in Path("studio/fonts").glob("*.ttf"):
    shutil.copy(f, config.FONTS_DIR / f.name)
fails = []
def check(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"   got {x!r}")); ok or fails.append(n)

src = Path(tempfile.mkdtemp()) / "c.mp4"
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1080x1920:d=4:r=30", "-f", "lavfi", "-i",
                "sine=d=4", "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(src)], check=True)

u, _ = auth._create("g@example.com", "G", password_hash="x")
with ctx.as_user(u.id):
    accounts._put({"id": "yt_1", "platform": "youtube", "name": "My channel", "added": time.time(), "refresh_token": "r",
                   "access_token": "a", "expires": time.time() + 3600, "scopes": accounts.YT_SCOPES + " " + accounts.YT_EDIT})
    accounts.save_settings({"timezone": "Asia/Kolkata", "min_gap_min": 0})
    me = creators.create({"name": "Mine", "channel": "https://www.twitch.tv/mine", "accounts": ["yt_1"], "rate_per_1k": 2.5})

    # ---- finding streams
    accounts.save_settings({"discover_games": "GTA 6", "discover_count": 2, "discover_min_viewers": 1000,
                            "discover_accounts": ["yt_1"], "discover_min_score": 88})
    check("the game names are read", discover.settings_games() == ["Grand Theft Auto VI"], discover.settings_games())
    found = [{"platform": "twitch", "url": "https://www.twitch.tv/big", "name": "BigStreamer", "viewers": 90000, "title": "GTA 6", "game": "Grand Theft Auto VI", "lang": "en"},
             {"platform": "twitch", "url": "https://www.twitch.tv/mine", "name": "Mine", "viewers": 50000, "title": "GTA 6", "game": "Grand Theft Auto VI", "lang": "en"},
             {"platform": "youtube", "url": "https://www.youtube.com/channel/UC1", "name": "Third", "viewers": 20000, "title": "", "game": "Grand Theft Auto VI", "lang": ""},
             {"platform": "twitch", "url": "https://www.twitch.tv/tiny", "name": "Tiny", "viewers": 10, "title": "", "game": "Grand Theft Auto VI", "lang": ""}]
    with patch.object(discover, "twitch_top", return_value=found), patch.object(discover, "youtube_top", return_value=[]), \
         patch.object(discover.live, "check_now") as looked, patch.object(discover.live, "active_for", return_value=False):
        r = discover.run_once()
    big = next((c for c in creators.all_creators() if c["name"] == "BigStreamer"), None)
    check("the biggest stream becomes a creator that records by itself", big and big["auto_watch"] and big["discovered"], big)
    check("...posting to the chosen accounts above the chosen score", big and big["autopost"] and big["accounts"] == ["yt_1"] and big["post_min_score"] == 88)
    check("a streamer you added yourself is reused, not duplicated", sum(1 for c in creators.all_creators() if c["name"] == "Mine") == 1)
    check("only the top N are recorded", r["found"] == 2 and not any(c["name"] == "Third" for c in creators.all_creators()), r)
    check("tiny streams are left out", all(f["viewers"] >= 1000 for f in discover._last[u.id]["found"]))
    with patch.object(discover, "twitch_top", return_value=found[2:3]), patch.object(discover, "youtube_top", return_value=[]), \
         patch.object(discover.live, "check_now"), patch.object(discover.live, "active_for", return_value=False):
        discover.run_once()
    check("a found streamer who drops out stops recording", not creators.get(big["id"])["auto_watch"])
    check("...and yours is never touched", creators.get(me["id"])["auto_watch"] is False and not creators.get(me["id"]).get("discovered"))

    # ---- clips to work with
    def job_with(n, title="Kai GTA 6"):
        j = jobs.create({"type": "url", "url": "https://twitch.tv/x", "name": title}, {}, enqueue=False, creator=me["id"])
        (Path(j["dir"]) / "clips").mkdir(parents=True, exist_ok=True)
        for i in range(n):
            shutil.copy(src, Path(j["dir"]) / "clips" / f"clip{i:02d}.mp4")
            j["clips"].append({"id": f"clip{i:02d}", "status": "done", "file": f"clip{i:02d}.mp4", "title": f"Moment number {i}",
                               "title_b": f"Another angle {i}", "description": "", "score": 80 + i, "start": 0, "end": 4, "category": "funny"})
        j.update(status="done", uploader="Kai")
        jobs.save(j)
        return j
    j = job_with(4)

    # ---- phone approval
    accounts.save_settings({"approve_on_phone": True, "telegram_token": "123:abc", "telegram_chat": "42"})
    check("phone approval is on with a bot", phone.ready())
    with patch.object(phone, "_api", return_value={"message_id": 77}) as tg:
        phone.ask(j, j["clips"][0], creators.get(me["id"]))
        check("the clip is sent as a video with buttons", tg.call_args[0][1] == "sendVideo" and "Post" in tg.call_args[1]["data"]["reply_markup"])
        phone._handle(u.id, "123:abc", "42", {"callback_query": {"id": "q", "data": f"p|{j['id']}|clip00", "message": {"chat": {"id": 42}, "message_id": 5}}})
        check("Post queues it", any(p["clip"] == "clip00" for p in posting._mine()))
        phone._handle(u.id, "123:abc", "42", {"callback_query": {"id": "q", "data": f"s|{j['id']}|clip01", "message": {"chat": {"id": 42}, "message_id": 6}}})
        check("Skip leaves it unposted", jobs.get(j["id"])["clips"][1]["approval"] == "skipped" and not any(p["clip"] == "clip01" for p in posting._mine()))
        phone._handle(u.id, "123:abc", "42", {"callback_query": {"id": "q", "data": f"p|{j['id']}|clip02", "message": {"chat": {"id": 99}, "message_id": 7}}})
        check("a tap from another chat is ignored", not any(p["clip"] == "clip02" for p in posting._mine()))
        phone._handle(u.id, "123:abc", "42", {"callback_query": {"id": "q", "data": f"t|{j['id']}|clip03", "message": {"chat": {"id": 42}, "message_id": 8}}})
        with patch.object(phone.jobs, "request_render") as rr:
            phone._handle(u.id, "123:abc", "42", {"message": {"chat": {"id": 42}, "text": "A much better title", "reply_to_message": {"message_id": 77}}})
        check("a reply with a new title re-makes the clip and queues it", rr.called and rr.call_args[0][2] == {"title": "A much better title"}
              and any(p["clip"] == "clip03" for p in posting._mine()), rr.call_args)
    accounts.save_settings({"approve_on_phone": False})

    # ---- weekly compilation
    for k in (1, 2):
        posting.enqueue(j, j["clips"][k], ["yt_1"], again=True)
    for p in posting._mine():
        p.update(status="posted", posted_at=time.time() - 3600, views=100 + int(p["clip"][-1]) * 10, remote_id="v" + p["clip"])
    picks = weekly.pick(7, 10)
    check("the compilation takes posted clips, most viewed first", [c["id"] for _, c, _ in picks] == ["clip03", "clip02", "clip01", "clip00"], [c["id"] for _, c, _ in picks])
    wj = weekly.build(7, 10)
    out = Path(wj["dir"]) / "clips" / "weekly.mp4"
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0", str(out)],
                           capture_output=True, text=True).stdout.strip()
    check("it is one landscape video", out.is_file() and probe == "1920,1080", probe)
    check("its length is all the clips together", abs(wj["duration"] - 4 * len(picks)) < 1.5, wj["duration"])
    check("its description has chapters from 0:00 and credits", wj["clips"][0]["description"].count("\n0:00 #") == 1 and "Clips from:" in wj["clips"][0]["description"])
    check("the countdown ends with the best clip", wj["clips"][0]["description"].split("\n0:00 ")[1].startswith(f"#{len(picks)}"))
    with patch.object(accounts, "youtube_upload", return_value=("W1", "https://www.youtube.com/watch?v=W1", "")) as up:
        q = posting.enqueue(wj, wj["clips"][0], ["yt_1"], now=True)[0]
        q["status"] = "posting"; posting._post(q)
    check("it goes to YouTube as a regular video, not a Short", up.call_args.kwargs.get("short") is False and "#Shorts" not in up.call_args[0][3], up.call_args)

    # ---- title test
    accounts.save_settings({"title_test": True})
    for i, p in enumerate(posting._mine()):
        p.update(platform="youtube", account="yt_1", status="posted", views=1000, posted_at=time.time() - 3 * 86400)
    for k in range(5):                                    # a channel history to compare with
        h = posting.enqueue(j, j["clips"][k % 4], ["yt_1"], again=True)[0]
        h.update(status="posted", views=1000, posted_at=time.time() - 3 * 86400, title_swapped=True)
    slow = posting.enqueue(j, j["clips"][1], ["yt_1"], again=True)[0]
    slow.update(status="posted", posted_at=time.time() - 7 * 3600, views=50, remote_id="SLOW")
    with patch.object(accounts, "youtube_retitle") as rt:
        recent = [p for p in posting._mine() if p["status"] == "posted"]
        for p in recent:
            if p is not slow:
                p["title_swapped"] = True
        posting._title_tests(recent)
    check("a slow Short gets its second title", rt.called and rt.call_args[0][2] == "Another angle 1" and slow["title"] == "Another angle 1", rt.call_args)
    with patch.object(accounts, "youtube_retitle") as rt2:
        posting._title_tests(recent)
    check("...only once", not rt2.called)

    # ---- earnings
    e = posting.earnings()
    row = next(r for r in e["rows"] if r["name"] == "Mine")
    check("earnings are views times the creator's rate", abs(row["total"] - row["views"] / 1000 * 2.5) < 0.01 and e["total"] >= row["total"], row)
sys.exit(1 if fails else 0)
