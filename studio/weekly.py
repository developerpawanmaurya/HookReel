"""The weekly compilation: once a week, the best clips of the last seven days stitched into one landscape video
("Top 10 moments this week") with chapters and a credit for every streamer, posted to the chosen YouTube channels.

Longer videos are searched and recommended differently from Shorts, and their watch time counts towards YouTube's
monetisation. Clips are ordered as a countdown, best last. Each clip sits in the middle of the frame over a blurred,
darkened copy of itself, with its rank in the corner."""
import datetime as dt
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import accounts, alerts, auth, config, creators, ctx, jobs

W, H = 1920, 1080
_busy = threading.Lock()


def _week_key(t=None) -> str:
    d = posting_local(t or time.time())
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def posting_local(t):
    from . import posting
    return posting._local(t)


def pick(days=7, n=10) -> list:
    """The best clips posted in the last `days`, by views (then score). One entry per clip, best first."""
    from . import posting
    since = time.time() - days * 86400
    best = {}
    for p in posting._mine():
        if p["status"] != "posted" or (p.get("posted_at") or 0) < since or p.get("campaign"):
            continue
        k = (p["job"], p["clip"])
        v = p.get("views") or 0
        if k not in best or v > best[k]["views"]:
            best[k] = {"job": p["job"], "clip": p["clip"], "views": v, "score": p.get("score", 0)}
    out = []
    for b in sorted(best.values(), key=lambda b: (-b["views"], -b["score"])):
        job = jobs.get(b["job"])
        clip = next((c for c in (job or {}).get("clips", []) if c["id"] == b["clip"]), None)
        if job and clip and clip.get("status") == "done" and (Path(job["dir"]) / "clips" / clip["file"]).is_file() \
                and job.get("kind") != "compilation":
            out.append((job, clip, b["views"]))
        if len(out) >= n:
            break
    return out


def _who(job) -> str:
    c = creators.get(job.get("creator")) if job.get("creator") else None
    return (c or {}).get("name") or job.get("uploader") or "a stream"


def _plain(text) -> str:
    """Text safe to draw with ffmpeg's drawtext (no quotes, colons or backslashes)."""
    return "".join(ch for ch in str(text) if ch.isalnum() or ch in " -!?.&#")[:40].strip()


def _piece(src: Path, out: Path, rank: int, who: str, font: Path):
    label = _plain(f"#{rank}")
    name = _plain(who)
    vf = (f"[0:v]split[a][b];[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=30:3,"
          f"eq=brightness=-0.18[bg];[b]scale=-2:{H}[fg];[bg][fg]overlay=(W-w)/2:0,"
          f"drawtext=fontfile='{font}':text='{label}':x=80:y=70:fontsize=150:fontcolor=white:borderw=6:bordercolor=black,"
          f"drawtext=fontfile='{font}':text='{name}':x=86:y=240:fontsize=56:fontcolor=white:borderw=4:bordercolor=black[v]")
    p = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-filter_complex", vf, "-map", "[v]", "-map", "0:a:0",
                        "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2", str(out)],
                       capture_output=True, text=True, timeout=1800)
    if p.returncode != 0:
        raise RuntimeError(p.stderr[-400:])


def _length(path: Path) -> float:
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=60)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 0.0


def _stamp(sec) -> str:
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}" if sec < 3600 else f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def build(days=7, n=10) -> dict:
    """Make this week's compilation as a new video in the Videos list, and queue it to the chosen YouTube channels.
    Returns the job, or raises ValueError when there aren't enough clips."""
    if not _busy.acquire(blocking=False):
        raise ValueError("A compilation is already being made.")
    try:
        picks = pick(days, n)
        if len(picks) < 3:
            raise ValueError(f"Only {len(picks)} clip(s) were posted in the last {days} days; a compilation needs at least 3.")
        order = list(reversed(picks))                     # countdown: best last
        font = next(iter(sorted(config.FONTS_DIR.glob("Poppins-ExtraBold.ttf"))), None) or next(iter(sorted(config.FONTS_DIR.glob("*.ttf"))))
        from . import games
        game = next((g for g in (games.detect(j.get("title"), c.get("title"))[0] for j, c, _ in order) if g), "")
        week = posting_local(time.time()).strftime("%d %b %Y")
        title = (f"Top {len(order)} {games.name_of(game) + ' ' if game else ''}Moments This Week ({week})")[:100]
        job = jobs.create({"type": "compilation", "name": title}, {}, enqueue=False, kind="compilation")
        job.update(title=title, status="running", stage="Making the weekly compilation")
        jobs.save(job)
        out_dir = Path(job["dir"]) / "clips"
        out_dir.mkdir(parents=True, exist_ok=True)
        chapters, credits, parts, t = [], [], [], 0.0
        with tempfile.TemporaryDirectory(prefix="hr-week-") as tmp:
            for i, (j, c, views) in enumerate(order):
                rank = len(order) - i
                part = Path(tmp) / f"p{i:02d}.mp4"
                _piece(Path(j["dir"]) / "clips" / c["file"], part, rank, _who(j), font)
                parts.append(part)
                chapters.append(f"{_stamp(t)} #{rank} {(c.get('title') or _who(j))[:80]}")
                src = (j.get("source") or {}).get("url") or ""
                credits.append(f"#{rank} {_who(j)}" + (f": {src}" if src.startswith("http") else ""))
                t += _length(part)
            lst = Path(tmp) / "list.txt"
            lst.write_text("".join(f"file '{p}'\n" for p in parts), encoding="utf-8")
            final = out_dir / "weekly.mp4"
            p = subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy",
                                "-movflags", "+faststart", str(final)], capture_output=True, text=True, timeout=1800)
            if p.returncode != 0:
                raise RuntimeError(p.stderr[-400:])
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, t - 20):.1f}", "-i", str(final), "-frames:v", "1",
                            "-q:v", "3", str(out_dir / "weekly.jpg")], capture_output=True, timeout=120)
        desc = (f"The {len(order)} best moments from this week's streams, counted down.\n\n" + "\n".join(chapters) +
                "\n\nClips from:\n" + "\n".join(credits) + "\n\nWhich one was the best? Tell us in the comments.")
        tags = ["gaming", "gamingclips", "streamhighlights"] + (games.tags_of(game)[:3] if game else [])
        clip = {"id": "clip01", "status": "done", "file": "weekly.mp4", "cover": "weekly.jpg", "title": title, "hook": title,
                "description": desc[:4800], "hashtags": tags, "score": 100, "category": "compilation", "start": 0.0, "end": round(t, 2),
                "version": 1, "made_at": time.time(), "captions": False}
        job.update(status="done", stage="Weekly compilation ready", progress=1.0, duration=round(t, 2), clips=[clip],
                   width=W, height=H)
        jobs.save(job)
        return job
    finally:
        _busy.release()


def run_due():
    """For the signed-in user: make and queue this week's compilation if it is time and it hasn't been made."""
    s = accounts.settings()
    if not s["weekly_video"]:
        return
    now = posting_local(time.time())
    if now.weekday() != s["weekly_day"] or now.hour < s["weekly_hour"] or s["weekly_last"] == _week_key():
        return
    accounts.save_settings({"weekly_last": _week_key()})
    try:
        job = build(7, s["weekly_count"])
    except ValueError as e:
        alerts.notify(f"no weekly compilation this week: {e}", kind="clip")
        return
    except Exception as e:  # noqa: BLE001
        alerts.notify(f"the weekly compilation failed: {str(e)[:200]}", kind="clip")
        return
    targets = [a for a in str(s["weekly_accounts"] or "").split(",") if a and (accounts.get(a) or {}).get("platform") == "youtube"]
    from . import posting
    made = posting.enqueue(job, job["clips"][0], targets) if targets else []
    alerts.notify(f"this week's compilation is ready ({job['title']})" + (", queued for YouTube" if made else ", in your Videos"),
                  kind="clip", link="/app/videos")


def _loop():
    time.sleep(300)
    while True:
        for uid in auth.user_ids():
            try:
                with ctx.as_user(uid):
                    run_due()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(900)


def start():
    threading.Thread(target=_loop, daemon=True, name="weekly").start()
