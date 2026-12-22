"""Standalone desktop entry point (pywebview native window with browser fallback)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import socket
from socketserver import ThreadingMixIn
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    BASE_DIR = Path(sys._MEIPASS)
    SEED_DIR = None
else:
    BASE_DIR = Path(__file__).resolve().parent
    SEED_DIR = BASE_DIR.parent

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app import create_app, create_workspace
from version import get_version


class _ThreadedWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True


class _QuietWSGIHandler(WSGIRequestHandler):
    disable_nagle_algorithm = True

    def log_message(self, format: str, *args: object) -> None:
        return


def _ensure_std_streams() -> None:
    """Ensure stdout/stderr are writable in PyInstaller --windowed builds."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _find_free_port(preferred: int = 8765) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _run_self_test(port: int, out_path: str | None) -> int:
    """Verify frozen HTTP endpoints, native libraries, and clean-start state."""
    checks: dict[str, object] = {}
    ok = True
    error_msg = ""
    base_url = f"http://127.0.0.1:{port}"
    try:
        for route in ("/", "/static/app.js", "/api/clients"):
            with urllib.request.urlopen(base_url + route, timeout=10) as resp:
                body = resp.read()
                if resp.status != 200:
                    raise RuntimeError(f"GET {route} returned status {resp.status}")
                checks[f"http_{route}"] = {"status": resp.status, "bytes": len(body)}
                if route == "/api/clients":
                    payload = json.loads(body.decode("utf-8"))
                    clients = payload.get("clients")
                    if clients != []:
                        raise RuntimeError(f"Expected empty clients on clean start, got: {clients!r}")
                    checks["client_count"] = len(clients)

        import cryptography.fernet  # noqa: F401
        import openpyxl  # noqa: F401
        import pdfplumber  # noqa: F401
        import pypdf  # noqa: F401
        import pypdfium2  # noqa: F401
        import rapidfuzz  # noqa: F401
        import reportlab  # noqa: F401
        import webview  # noqa: F401
        import parsers.common  # noqa: F401
        import parsers.router  # noqa: F401
        from parsers.ocr_engine import get_ocr_engine

        engine = get_ocr_engine()
        checks["modules_loaded"] = True
        checks["ocr_engine_ready"] = engine is not None
    except Exception as exc:
        ok = False
        error_msg = f"{exc}\n{traceback.format_exc()}"

    summary = {"ok": ok, "checks": checks, "error": error_msg}
    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return 0 if ok else 1


def main() -> None:
    _ensure_std_streams()
    parser = argparse.ArgumentParser(description="Standalone LedgerLens Desktop App")
    parser.add_argument("--clean-start", action="store_true", help="Start with empty client list for CA onboarding")
    parser.add_argument("--browser", action="store_true", help="Open in default web browser instead of native window")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--self-test", action="store_true", help="Run headless verification checks and exit")
    parser.add_argument("--self-test-out", default=None, help="Optional JSON path for --self-test results")
    args = parser.parse_args()

    is_frozen = getattr(sys, "frozen", False)
    ws = create_workspace(
        data_dir=args.data_dir,
        seed_root_dir=None if (args.clean_start or is_frozen) else SEED_DIR,
        clean_start=args.clean_start or is_frozen,
        defer_load=not args.self_test,
        max_cached_clients=2,
        require_client_pick=not args.self_test,
    )
    bottle_app = create_app(ws)
    port = _find_free_port(8765)
    try:
        srv = make_server(
            "127.0.0.1",
            port,
            bottle_app,
            server_class=_ThreadedWSGIServer,
            handler_class=_QuietWSGIHandler,
        )
    except OSError:
        srv = make_server(
            "127.0.0.1",
            0,
            bottle_app,
            server_class=_ThreadedWSGIServer,
            handler_class=_QuietWSGIHandler,
        )
    port = int(srv.server_port)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    if not args.self_test and not ws._pending_client_pick:
        def _warmup_workspace() -> None:
            try:
                ws.ensure_loaded()
                with ws.lock:
                    ws.get_cleaned_transactions()
            except Exception:
                pass

        threading.Thread(target=_warmup_workspace, daemon=True).start()

    if args.self_test:
        exit_code = _run_self_test(port, args.self_test_out)
        srv.shutdown()
        srv.server_close()
        sys.exit(exit_code)

    url = f"http://127.0.0.1:{port}"
    print(f"LedgerLens running locally at {url}")

    if not args.browser:
        try:
            import webview

            webview.settings["ALLOW_DOWNLOADS"] = True
            webview.create_window(
                f"LedgerLens v{get_version()} — Bank Statement Cleaner & Reconciliation (Offline)",
                url,
                width=1360,
                height=860,
                min_size=(1024, 680),
            )
            webview.start()
            srv.shutdown()
            srv.server_close()
            return
        except Exception as exc:
            print(f"Native window unavailable ({exc}); opening browser at {url}")

    webbrowser.open(url)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.shutdown()
        srv.server_close()


if __name__ == "__main__":
    main()
