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
sys.exit(1 if fails else 0)
