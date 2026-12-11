"""Where the app may write files. Vercel's filesystem is read-only except /tmp."""
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
IS_SERVERLESS = bool(os.environ.get("VERCEL"))
WRITABLE_ROOT = os.environ.get("TVS_WRITABLE_DIR") or ("/tmp/tvs" if IS_SERVERLESS else BASE_DIR)
STATIC_DIR = os.path.join(BASE_DIR, "public", "static")


def writable_dir(*parts):
    """Return (and create) a writable directory. On Vercel this lives in /tmp and is not permanent."""
    path = os.path.join(WRITABLE_ROOT, *parts)
    os.makedirs(path, exist_ok=True)
    return path


def media_dir(sub):
    """Folder for files served under /static/<sub> (staff photos, voice notes)."""
    if IS_SERVERLESS:
        return writable_dir("media", sub)
    path = os.path.join(STATIC_DIR, sub)
    os.makedirs(path, exist_ok=True)
    return path
