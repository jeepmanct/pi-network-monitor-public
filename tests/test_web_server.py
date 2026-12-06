"""The web UI server makes browsers check for newer files."""
import threading
import urllib.error
import urllib.request
from functools import partial

import web_server


def test_files_are_revalidated_and_unchanged_ones_not_resent(tmp_path):
    (tmp_path / "nav.js").write_text("menu")
    server = web_server.ThreadingHTTPServer(("127.0.0.1", 0), partial(web_server.Handler, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/nav.js"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            assert r.read() == b"menu" and r.headers["Cache-Control"] == "no-cache"
            changed = r.headers["Last-Modified"]
        try:
            urllib.request.urlopen(urllib.request.Request(url, headers={"If-Modified-Since": changed}), timeout=5)
            raise AssertionError("an unchanged file was sent again")
        except urllib.error.HTTPError as e:
            assert e.code == 304 and e.headers["Cache-Control"] == "no-cache"
    finally:
        server.shutdown()
        server.server_close()
