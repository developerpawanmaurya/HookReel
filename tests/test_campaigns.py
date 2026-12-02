"""Paid campaigns: setting one up wires its creator, captions carry the required text, a posted clip starts the
30-minute submission clock and reaches the phone, missed deadlines are marked, and payouts follow the campaign's
minimum, cap and fee."""
import os, sys, tempfile, time
os.environ["HOOKREEL_DATA"] = tempfile.mkdtemp(prefix="hr-camp-"); os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")
from pathlib import Path
from unittest.mock import patch
from studio import accounts, auth, campaigns, creators, ctx, db, jobs, phone, posting
db.init()
fails = []
def check(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"   got {x!r}")); ok or fails.append(n)

u, _ = auth._create("c@example.com", "C", password_hash="x")
with ctx.as_user(u.id):
    accounts._put({"id": "ig_1", "platform": "instagram", "name": "@me", "added": time.time(), "token": "t"})
    accounts._put({"id": "yt_1", "platform": "youtube", "name": "Chan", "added": time.time(), "refresh_token": "r"})
    accounts.save_settings({"min_gap_min": 0, "telegram_token": "1:a", "telegram_chat": "7"})
    with patch.object(jobs, "create") as made, \
         patch("studio.live.check_now"):
        c = campaigns.save({"name": "Kai clipping", "creator_name": "Kai Cenat", "link": "https://contentrewards.com/c/kai",
                            "rate_per_1k": 1.5, "min_payout": 2, "max_payout": 50, "fee_pct": 10, "platforms": ["instagram"],
                            "accounts": ["ig_1", "yt_1"], "required_text": "#ad @kaicenat", "min_len": 20, "max_len": 45,
                            "sources": "https://www.twitch.tv/kaicenat\nhttps://www.youtube.com/watch?v=abc123DEF45"})
    cr = creators.get(c["creator_id"])
    check("the campaign makes a creator that records the channel", cr and cr["auto_watch"] and cr["channel"] == "https://www.twitch.tv/kaicenat", cr)
    check("...posts only to accounts on the campaign's platforms", cr["accounts"] == ["ig_1"] and cr["autopost"], cr["accounts"])
    check("...and clips to the campaign's lengths", (cr["min_len"], cr["max_len"]) == (20, 45))
    check("the permitted video link is clipped once", made.call_count == 1 and made.call_args[0][0]["url"].endswith("abc123DEF45"))
    try:
        campaigns.save({"name": "x", "sources": "not a link"}); check("a bad source is refused", False)
    except ValueError:
        check("a bad source is refused", True)

    j = jobs.create({"type": "url", "url": "https://twitch.tv/x", "name": "s"}, {}, enqueue=False, creator=cr["id"])
    (Path(j["dir"]) / "clips").mkdir(parents=True, exist_ok=True); (Path(j["dir"]) / "clips" / "c.mp4").write_bytes(b"x")
    j["clips"].append({"id": "clip01", "status": "done", "file": "c.mp4", "title": "T", "description": "D", "hashtags": ["gta"], "score": 90})
    j["status"] = "done"; jobs.save(j)
    p = posting.enqueue(j, j["clips"][0], cr["accounts"], now=True)[0]
    check("the post belongs to the campaign", p["campaign"] == c["id"])
    with patch.object(accounts, "instagram_upload", return_value=("M1", "https://instagram.com/reel/M1")) as up, \
         patch.object(phone, "_api", return_value={"message_id": 1}) as tg:
        p["status"] = "posting"; posting._post(p)
    check("the caption carries the campaign's required text", "#ad @kaicenat" in up.call_args[0][2], up.call_args)
    check("posting starts the 30-minute clock", p["submit"] == "due" and 29 * 60 < p["submit_by"] - time.time() <= 30 * 60)
    check("the phone gets the post link with Submitted / Missed", tg.called and "instagram.com/reel/M1" in tg.call_args[1]["data"]["text"]
          and "sub|" in tg.call_args[1]["data"]["reply_markup"])
    check("it is listed to submit", [x["id"] for x in campaigns.to_submit()] == [p["id"]])
    with patch.object(phone, "_api", return_value={}):
        phone._handle(u.id, "1:a", "7", {"callback_query": {"id": "q", "data": f"sub|{p['id']}|", "message": {"chat": {"id": 7}, "message_id": 2}}})
    check("tapping Submitted marks it", p["submit"] == "submitted")

    q = posting.enqueue(j, j["clips"][0], cr["accounts"], again=True)[0]
    q.update(status="posted", posted_at=time.time() - 3600, submit="due", submit_by=time.time() - 1800)
    campaigns.watch_deadlines()
    check("a post past its window is marked missed", q["submit"] == "missed")

    cc = campaigns.get(c["id"])
    check("no pay below the minimum", campaigns.payout(cc, 1000, "approved") == 0)          # $1.50 < $2 minimum
    check("rate less the fee above it", campaigns.payout(cc, 10000, "approved") == 13.5)   # $15 - 10%
    check("the cap holds", campaigns.payout(cc, 10_000_000, "approved") == 45.0)           # $50 cap - 10%
    check("rejected and missed earn nothing", campaigns.payout(cc, 10000, "rejected") == 0 and campaigns.payout(cc, 10000, "missed") == 0)
    p["views"] = 10000
    f = campaigns.funnel(cc)
    check("the funnel counts each step", (f["posted"], f["submitted"], f["missed"], f["earned_est"]) == (2, 1, 1, 13.5), f)

    with patch("studio.live.check_now"):
        campaigns.save({"status": "paused"}, c["id"])
    check("pausing the campaign stops its creator", not creators.get(cr["id"])["auto_watch"] and not creators.get(cr["id"])["autopost"])
    check("a creator outside campaigns has no required text", campaigns.caption_extra("someone-else") == "")

with ctx.as_user(u.id):
    # ---- a campaign video YouTube refused is tried again when YouTube lets the server back in
    with patch("studio.live.check_now"):
        c2 = campaigns.save({"name": "Videos", "creator_name": "Vid Guy", "sources": "https://www.youtube.com/watch?v=abc123DEF45"})
    with patch.object(jobs, "create", side_effect=lambda *a, **k: {"id": "new"}) as again, patch.object(jobs, "delete") as gone, \
         patch.object(jobs, "list_jobs", return_value=[{"id": "old", "creator": c2["creator_id"], "status": "error",
                                                        "error": "YouTube isn't letting HookReel download videos right now.",
                                                        "source": {"url": "https://www.youtube.com/watch?v=abc123DEF45"}}]), \
         patch("studio.media.youtube_paused", return_value=False):
        campaigns.retry_blocked()
    check("a video YouTube refused is queued again", again.called and gone.call_args[0][0] == "old")
    with patch.object(jobs, "create") as again2, patch("studio.media.youtube_paused", return_value=True):
        campaigns.retry_blocked()
    check("...but not while YouTube is still refusing", not again2.called)

# ---- the campaign's badge and ending video
import shutil, subprocess
from PIL import Image, ImageDraw
tmp = Path(tempfile.mkdtemp())
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=1080x1920:d=3:r=30", "-f", "lavfi", "-i",
                "sine=d=3", "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(tmp / "clip.mp4")], check=True)
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=1280x720:d=2:r=24", "-c:v", "libx264",
                "-preset", "ultrafast", str(tmp / "outro.mp4")], check=True)
im = Image.new("RGBA", (600, 200), (0, 0, 0, 0)); ImageDraw.Draw(im).rectangle((0, 0, 599, 199), fill=(255, 255, 255, 255)); im.save(tmp / "b.png")
camp = dict(campaigns.DEFAULTS, overlay_url="https://x/b.png", outro_url="https://x/o.mp4", overlay_pos="bottom", overlay_width=50)
with patch.object(campaigns, "for_creator", return_value=camp), \
     patch.object(campaigns, "asset", side_effect=lambda u, k: tmp / ("b.png" if k == "overlay" else "outro.mp4")):
    campaigns.finish_clip({"creator": "x"}, {}, tmp / "clip.mp4")
dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(tmp / "clip.mp4")],
                           capture_output=True, text=True).stdout)
check("the ending video is joined after the clip, even without sound", abs(dur - 5.0) < 0.3, dur)
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", "1", "-i", str(tmp / "clip.mp4"), "-frames:v", "1", str(tmp / "f.png")], check=True)
f = Image.open(tmp / "f.png").convert("RGB")
check("the badge is on the clip, low and centred", f.getpixel((540, int(1920 * 0.80))) > (200, 200, 200) and f.getpixel((540, 300)) < (40, 40, 40),
      (f.getpixel((540, int(1920 * 0.80))), f.getpixel((540, 300))))
check("a Google Drive file link becomes a direct download", "drive.usercontent.google.com/download?id=1WRa2iLdB9JofEZiK0ckR5UKaJSe1x7nn"
      in campaigns._direct("https://drive.google.com/file/d/1WRa2iLdB9JofEZiK0ckR5UKaJSe1x7nn/view?usp=sharing"))
sys.exit(1 if fails else 0)
