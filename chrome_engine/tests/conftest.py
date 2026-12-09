import os
import threading
from pathlib import Path

import pytest


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "browser: launches the real fingerprint-chromium build (skipped when not installed)",
    )


@pytest.fixture(scope="session")
def chrome_exe() -> Path:
    """The installed browser, or skip. FOXPROFILE_CHROME_EXECUTABLE overrides it."""
    override = os.getenv("FOXPROFILE_CHROME_EXECUTABLE")
    if override:
        return Path(override)
    from chrome_engine.fetch import installed_executable

    exe = installed_executable()
    if exe is None:
        pytest.skip("fingerprint-chromium not installed (python -m chrome_engine fetch)")
    return exe


@pytest.fixture
def origin_url():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = f"<html><title>page {self.path}</title><body>ok</body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
