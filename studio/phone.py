"""Approving clips from your phone, in Telegram.

With "Approve clips on my phone" on, a clip that would be posted automatically is sent to the owner's Telegram chat
first, as a video with three buttons: Post, Change title, Skip. Post queues it (at the account's usual pace);
Change title asks for the new title as a reply, re-makes the clip with it (the heading on the video follows) and then
queues it; Skip leaves it unposted. Only taps and replies from the owner's own chat are acted on.

The bot is the one already set up for alerts (Settings, Posting & alerts). HookReel reads its messages with Telegram's
long polling, so nothing has to reach the server from outside."""
import json
import threading
import time
from pathlib import Path

import httpx

from . import accounts, auth, creators, ctx, jobs

_asked: dict = {}         # (user, message id of a "send the new title" prompt) -> (job id, clip id)
_running: dict = {}       # bot token -> thread, one reader per bot


def ready() -> bool:
    s = accounts.settings()
    return bool(s["approve_on_phone"] and s["telegram_token"] and s["telegram_chat"])


def _api(token, method, **kw):
    r = httpx.post(f"https://api.telegram.org/bot{token}/{method}", timeout=kw.pop("timeout", 30), **kw)
    data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {str(data.get('description') or r.status_code)[:150]}")
    return data.get("result")


def _buttons(jid, cid):
    return json.dumps({"inline_keyboard": [[{"text": "✅ Post", "callback_data": f"p|{jid}|{cid}"},
                                             {"text": "✏️ Change title", "callback_data": f"t|{jid}|{cid}"},
                                             {"text": "❌ Skip", "callback_data": f"s|{jid}|{cid}"}]]})


def ask(job, clip, creator) -> bool:
    """Send a clip for approval. True if it went; the caller posts it the usual way if not."""
    s = accounts.settings()
    try:
        path = Path(job["dir"]) / "clips" / clip["file"]
        cap = (f"🎬 {creator.get('name') or job.get('uploader') or ''} · score {clip.get('score', 0)}\n\n"
               f"{clip.get('title') or clip.get('hook') or 'Clip'}\n\nPost it to {len(creator.get('accounts') or [])} account(s)?")[:1000]
        with path.open("rb") as f:
            if path.stat().st_size < 48_000_000:
                _api(s["telegram_token"], "sendVideo", data={"chat_id": s["telegram_chat"], "caption": cap,
                     "reply_markup": _buttons(job["id"], clip["id"]), "supports_streaming": "true"},
                     files={"video": (path.name, f, "video/mp4")}, timeout=180)
            else:
                _api(s["telegram_token"], "sendMessage", data={"chat_id": s["telegram_chat"], "text": cap,
                     "reply_markup": _buttons(job["id"], clip["id"])})
        clip["approval"] = "asked"
        jobs.save(job)
        creators.log(job["creator"], f"Sent to your phone for approval: {clip.get('title') or clip.get('hook')}")
        return True
    except Exception as e:  # noqa: BLE001
        creators.log(job["creator"], f"Couldn't send the clip to your phone ({str(e)[:120]}), so it was queued as usual")
        return False


def ask_submit(p, campaign, text) -> bool:
    """A campaign post is up: its link and the deadline, with Submitted / Missed buttons. Works whenever a Telegram
    bot is set, even with clip approval off. False if there's no bot (the caller sends an ordinary alert)."""
    s = accounts.settings()
    if not (s["telegram_token"] and s["telegram_chat"]):
        return False
    rows = [[{"text": "✅ Submitted", "callback_data": f"sub|{p['id']}|"}, {"text": "⏭ Missed it", "callback_data": f"mis|{p['id']}|"}]]
    if campaign.get("link"):
        rows.insert(0, [{"text": "Open the campaign", "url": campaign["link"]}])
    _api(s["telegram_token"], "sendMessage", data={"chat_id": s["telegram_chat"], "text": "⏱ " + text,
                                                   "disable_web_page_preview": "true",
                                                   "reply_markup": json.dumps({"inline_keyboard": rows})})
    return True


def _clip(jid, cid):
    job = jobs.get(jid)
    clip = next((c for c in (job or {}).get("clips", []) if c["id"] == cid), None)
    return job, clip


def _post(job, clip):
    from . import posting
    c = creators.get(job["creator"]) or {}
    made = posting.enqueue(job, clip, c.get("accounts") or [])
    clip["approval"] = "posted"
    jobs.save(job)
    return made


def _handle(uid, token, chat, u):
    if "callback_query" in u:
        q = u["callback_query"]
        if str((q.get("message") or {}).get("chat", {}).get("id")) != str(chat):
            return
        what, jid, cid = (q.get("data") or "||").split("|", 2)
        if what in ("sub", "mis"):
            from . import campaigns
            try:
                campaigns.mark(jid, "submitted" if what == "sub" else "missed")
                reply = "Marked submitted. Its views count from now." if what == "sub" else "Marked missed."
            except KeyError:
                reply = "That post is gone."
            _api(token, "answerCallbackQuery", data={"callback_query_id": q["id"], "text": reply})
            try:
                _api(token, "editMessageReplyMarkup", data={"chat_id": chat, "message_id": q["message"]["message_id"],
                                                            "reply_markup": json.dumps({"inline_keyboard": []})})
            except Exception:  # noqa: BLE001
                pass
            return
        job, clip = _clip(jid, cid)
        reply = "That clip is gone."
        if job and clip:
            if what == "p":
                made = _post(job, clip)
                reply = f"Queued for {len(made)} account(s)." if made else "Already posted there."
            elif what == "s":
                clip["approval"] = "skipped"
                jobs.save(job)
                reply = "Skipped."
            elif what == "t":
                m = _api(token, "sendMessage", data={"chat_id": chat, "text": f"Reply to this message with the new title for:\n{clip.get('title') or ''}",
                                                     "reply_markup": json.dumps({"force_reply": True})})
                _asked[(uid, m["message_id"])] = (jid, cid)
                reply = "Send the new title as a reply."
        _api(token, "answerCallbackQuery", data={"callback_query_id": q["id"], "text": reply[:190]})
        try:
            _api(token, "editMessageReplyMarkup", data={"chat_id": chat, "message_id": q["message"]["message_id"],
                                                        "reply_markup": json.dumps({"inline_keyboard": []})}) if what in ("p", "s") else None
        except Exception:  # noqa: BLE001
            pass
        return
    m = u.get("message") or {}
    if str(m.get("chat", {}).get("id")) != str(chat) or not m.get("reply_to_message"):
        return
    target = _asked.pop((uid, m["reply_to_message"]["message_id"]), None)
    title = (m.get("text") or "").strip()[:100]
    if not target or not title:
        return
    job, clip = _clip(*target)
    if not job or not clip:
        return
    jobs.request_render(job["id"], clip["id"], {"title": title})
    _post(job, clip)
    _api(token, "sendMessage", data={"chat_id": chat, "text": f"Re-making it as \"{title}\", then it goes out."})


def _has_campaigns() -> bool:
    from . import campaigns
    return any(c["status"] == "active" for c in campaigns.all_campaigns())


def _reader(uid, token):
    """Long-polls one bot's messages for as long as phone approval is on with it."""
    while True:
        try:
            with ctx.as_user(uid):
                s = accounts.settings()
                if s["telegram_token"] != token or not (s["approve_on_phone"] or _has_campaigns()):
                    break
                ups = _api(token, "getUpdates", data={"offset": s["telegram_offset"] + 1 if s["telegram_offset"] else 0,
                                                      "timeout": 50, "allowed_updates": json.dumps(["message", "callback_query"])},
                           timeout=70) or []
                for u in ups:
                    accounts.save_settings({"telegram_offset": u["update_id"]})
                    try:
                        _handle(uid, token, s["telegram_chat"], u)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            time.sleep(20)
    _running.pop(token, None)


def _loop():
    time.sleep(30)
    while True:
        for uid in auth.user_ids():
            try:
                with ctx.as_user(uid):
                    s = accounts.settings()
                    tok = s["telegram_token"]
                    if (s["approve_on_phone"] or _has_campaigns()) and tok and s["telegram_chat"] and tok not in _running:
                        _running[tok] = threading.Thread(target=_reader, args=(uid, tok), daemon=True, name="telegram")
                        _running[tok].start()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(60)


def start():
    threading.Thread(target=_loop, daemon=True, name="phone").start()
