"""python -m vidimus.web  ->  starts the local web UI and opens it in the browser."""
from __future__ import annotations

import argparse
import threading
import webbrowser


def main() -> None:
    ap = argparse.ArgumentParser(prog="vidimus-web", description="Vidimus local web UI (127.0.0.1 only).")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="don't open the browser")
    a = ap.parse_args()

    import uvicorn

    from .server import app

    url = f"http://127.0.0.1:{a.port}/"
    print(f"Vidimus UI: {url}  (Ctrl+C to stop)")
    if not a.no_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
