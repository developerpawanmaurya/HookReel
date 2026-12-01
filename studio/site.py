"""Settings for the whole site, set by its owner in the app (not per user): the contact email on the legal pages."""
import json
import re
import threading

from . import config

_lock = threading.Lock()
_FILE = config.DATA_DIR / "site.json"


def get() -> dict:
    try:
        d = json.loads(_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return {"contact_email": d.get("contact_email") or config.CONTACT_EMAIL or ""}


def save(patch: dict) -> dict:
    email = str(patch.get("contact_email", "")).strip()[:200]
    if email and not re.fullmatch(r"[^@\s<>\"']+@[^@\s<>\"']+\.[a-zA-Z]{2,}", email):
        raise ValueError("That doesn't look like an email address.")
    with _lock:
        tmp = _FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"contact_email": email}), encoding="utf-8")
        tmp.replace(_FILE)
    return get()
