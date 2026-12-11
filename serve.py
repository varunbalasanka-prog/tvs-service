"""Production entry point: Waitress WSGI server + daily database backup/cleanup.

    python serve.py            (listens on 127.0.0.1:$PORT, default 8000)

Environment variables (all optional):
    PORT                     port to listen on (default 8000)
    HOST                     bind address (default 127.0.0.1 - put a tunnel / reverse proxy in front)
    SECRET_KEY               session signing key (default: sql_data/.secret_key, auto-created)
    TVS_DB_PATH              SQLite database path (default: sql_data/tvs_followup.db)
    TRUST_PROXY=1            trust X-Forwarded-* from one proxy/tunnel (set when behind Cloudflare/nginx)
    SESSION_COOKIE_SECURE=1  send session cookie over HTTPS only (set when served over https)
    THREADS                  worker threads (default 8)
"""
import os
import threading
import time

from waitress import serve

from app import app


def _daily_maintenance():
    from db import init_db, run_storage_cleanup

    while True:
        try:
            init_db()
            run_storage_cleanup()
        except Exception as exc:  # keep the thread alive
            print(f"[TVS] maintenance error: {exc}")
        time.sleep(6 * 60 * 60)


if __name__ == "__main__":
    threading.Thread(target=_daily_maintenance, name="tvs-maintenance", daemon=True).start()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    print(f"[TVS] Serving on http://{host}:{port}")
    serve(app, host=host, port=port, threads=int(os.environ.get("THREADS", "8")),
          max_request_body_size=app.config["MAX_CONTENT_LENGTH"], ident="TVS")
