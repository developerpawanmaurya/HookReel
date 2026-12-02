"""YouTube cookies uploaded in Settings: only a signed-in YouTube cookies.txt is accepted, kept private, and used."""
import os, stat, sys, tempfile
os.environ["HOOKREEL_DATA"] = tempfile.mkdtemp(prefix="hr-ck-"); os.environ["DATABASE_URL"] = ""
sys.path.insert(0, ".")
from studio import media
fails = []
def check(n, ok, x=""):
    print(("PASS " if ok else "FAIL ") + n + ("" if ok else f"   got {x!r}")); ok or fails.append(n)
good = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tabc\n.youtube.com\tTRUE\t/\tTRUE\t1999999999\tPREF\tx\n"
for bad, why in (("hello", "not a cookies file"), (".google.com\tTRUE\t/\tTRUE\t1\tSID\tx", "not YouTube"),
                 (".youtube.com\tTRUE\t/\tTRUE\t1\tPREF\tx", "not signed in")):
    try:
        media.save_cookies(bad); check(f"refused: {why}", False)
    except ValueError:
        check(f"refused: {why}", True)
media._yt_refused_until = 9e12
n = media.save_cookies(good)
check("a signed-in YouTube cookies.txt is kept", n == 2 and media.cookie_file() == media.COOKIES_SAVED)
check("only HookReel can read it", stat.S_IMODE(os.stat(media.COOKIES_SAVED).st_mode) == 0o600)
check("saving it lets YouTube links through again at once", not media.youtube_paused())
check("yt-dlp gets it for YouTube links", media.youtube_opts("https://www.youtube.com/watch?v=x").get("cookiefile") == str(media.COOKIES_SAVED))
check("...and not for other sites", "cookiefile" not in media.youtube_opts("https://www.twitch.tv/x"))
media.remove_cookies()
check("it can be removed", media.cookie_file() is None)
sys.exit(1 if fails else 0)
