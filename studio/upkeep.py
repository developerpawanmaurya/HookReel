"""Housekeeping that runs by itself, once an hour: frees disk space taken by old recordings, warns when the disk is
nearly full, and keeps connected accounts' details fresh (YouTube's API rules ask for data no older than 30 days).

What is freed: the full video a clip was cut from, and the short piece kept for re-trimming each clip. The clips
themselves are kept. A clip from a YouTube or Twitch link can still be re-trimmed later (the piece is fetched again);
one from a finished live stream or an upload can't. Nothing is freed while a job is running or a post is waiting."""
import shutil
import threading
import time
from pathlib import Path

from . import accounts, alerts, auth, config, ctx, jobs, load

_warned = {}     # user -> when the "disk almost full" message was last sent


def _inside(path, folder) -> bool:
    try:
        return Path(path).resolve().is_relative_to(Path(folder).resolve())
    except (OSError, ValueError):
        return False


def _free_gb() -> float:
    try:
        return shutil.disk_usage(config.DATA_DIR).free / 1e9
    except OSError:
        return 999.0


def _waiting(jid) -> bool:
    from . import posting
    return any(p["job"] == jid and p["status"] in posting.OPEN for p in posting._mine())


def free_job(job) -> int:
    """Delete one finished job's source video and clip pieces. Returns the bytes freed."""
    freed = 0
    d = job["dir"]
    src = job.get("source_path")
    if src and _inside(src, d) and Path(src).is_file():
        freed += Path(src).stat().st_size
        Path(src).unlink(missing_ok=True)
    for c in job.get("clips", []):
        piece = c.get("src")
        if piece and _inside(piece, d) and Path(piece).is_file():
            freed += Path(piece).stat().st_size
            Path(piece).unlink(missing_ok=True)
        if piece:
            c.pop("src", None)
            c.pop("src_offset", None)
            c.pop("src_end", None)
    job.pop("source_path", None)
    job["freed_at"] = time.time()
    jobs.save(job)
    return freed


def _candidates(min_age_days: float) -> list:
    out = []
    for job in jobs.list_jobs():
        job = jobs.get(job["id"])
        if not job or job.get("freed_at") or job.get("status") not in ("done", "error"):
            continue
        if time.time() - job.get("created", 0) < min_age_days * 86400 or _waiting(job["id"]):
            continue
        out.append(job)
    return sorted(out, key=lambda j: j.get("created", 0))


def tidy(force=False) -> dict:
    """For the signed-in user: free recordings older than the setting, and older-than-a-day ones too while the disk
    is nearly full. Returns what was done."""
    s = accounts.settings()
    freed, n = 0, 0
    for job in _candidates(s["keep_source_days"]):
        freed += free_job(job)
        n += 1
    low = _free_gb() < load.MIN_FREE_DISK_GB * 2
    if low or force:
        for job in _candidates(1):
            if not force and _free_gb() >= load.MIN_FREE_DISK_GB * 3:
                break
            freed += free_job(job)
            n += 1
    return {"jobs": n, "freed_gb": round(freed / 1e9, 2), "free_gb": round(_free_gb(), 1)}


def _once(uid):
    with ctx.as_user(uid):
        try:
            accounts.refresh_profiles()
        except Exception:  # noqa: BLE001
            pass
        try:
            tidy()
        except Exception:  # noqa: BLE001
            pass
        if _free_gb() < load.MIN_FREE_DISK_GB * 2 and time.time() - _warned.get(uid, 0) > 12 * 3600:
            _warned[uid] = time.time()
            alerts.notify(f"the server's disk is almost full ({_free_gb():.1f} GB left). HookReel freed old recordings "
                          f"it could; delete videos you no longer need, or recording will stop.", kind="disk")


def _loop():
    time.sleep(120)
    while True:
        for uid in auth.user_ids():
            try:
                _once(uid)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(3600)


def start():
    threading.Thread(target=_loop, daemon=True, name="upkeep").start()


# ---------------------------------------------------------------- backups (made by the server's helper, see deploy/backup.sh)
def backup_status() -> dict:
    """What the server's nightly backup last said, if this server has one."""
    import json
    from . import updates
    try:
        return json.loads((updates.HOSTCTL / "backup-status").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
