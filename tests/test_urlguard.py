"""SSRF guard for URLs we fetch ourselves.

yt-dlp's extractor allowlist does not cover image downloads: those URLs come from
a platform's JSON, or from the fxtwitter mirror, and we request them directly.
"""

import http.server
import threading

import pytest

from src.core.errors import ClipRejected
from src.core.urlguard import UnsafeUrl, ensure_safe
from src.media import fetch, linking


@pytest.fixture
def resolves_to(monkeypatch):
    def apply(addresses):
        monkeypatch.setattr("src.core.urlguard.resolved_addresses",
                            lambda host: addresses)
    return apply


class TestBlocked:
    @pytest.mark.parametrize("address", [
        "192.168.1.1",     # the home router
        "10.0.0.5",
        "172.16.0.1",
        "127.0.0.1",        # the bot's own health endpoint, and the PWA
        "169.254.169.254",  # cloud metadata, if this ever moves to a VPS
        "0.0.0.0",
        "::1",
        "fd00::1",
    ])
    def test_private_and_internal_addresses(self, resolves_to, address):
        resolves_to([address])
        with pytest.raises(UnsafeUrl):
            ensure_safe("https://evil.example/image.jpg")

    def test_a_host_that_resolves_to_both_is_still_refused(self, resolves_to):
        """A DNS-rebinding style answer must not pass on the public entry."""
        resolves_to(["93.184.216.34", "127.0.0.1"])
        with pytest.raises(UnsafeUrl):
            ensure_safe("https://mixed.example/image.jpg")

    def test_a_host_that_does_not_resolve(self, resolves_to):
        resolves_to([])
        with pytest.raises(UnsafeUrl):
            ensure_safe("https://nowhere.example/image.jpg")

    @pytest.mark.parametrize("url", [
        "http://pbs.twimg.com/media/a.jpg",   # plaintext
        "file:///etc/passwd",
        "ftp://example.com/a.jpg",
        "https:///no-host.jpg",
    ])
    def test_schemes_and_shapes(self, url, resolves_to):
        resolves_to(["93.184.216.34"])
        with pytest.raises(UnsafeUrl):
            ensure_safe(url)


class TestAllowed:
    @pytest.mark.parametrize("url", [
        "https://pbs.twimg.com/media/HRB5d4dakAAvr5G.jpg?name=orig",
        "https://scontent.cdninstagram.com/v/t51/photo.jpg",
    ])
    def test_real_cdn_urls_pass(self, url, resolves_to):
        resolves_to(["93.184.216.34"])
        ensure_safe(url)

    def test_public_ipv6_passes(self, resolves_to):
        resolves_to(["2606:2800:220:1:248:1893:25c8:1946"])
        ensure_safe("https://example.com/a.jpg")


class TestRedirects:
    """A public address may answer with a redirect to a private one. Checking
    only the first URL let the second through."""

    @pytest.fixture
    def server(self, monkeypatch):
        """`localhost` stands in for a public host, `127.0.0.1` for a private one."""
        requested = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requested.append(self.path)
                target = {"/to-private": f"http://127.0.0.1:{port}/internal",
                          "/to-public": f"http://localhost:{port}/file"}.get(self.path)
                self.send_response(302 if target else 200)
                if target:
                    self.send_header("Location", target)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", "0" if target else "4")
                self.end_headers()
                if not target and self.command == "GET":
                    self.wfile.write(b"data")

            do_HEAD = do_GET

            def log_message(self, *args):
                pass

        instance = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = instance.server_port
        threading.Thread(target=instance.serve_forever, args=(0.01,), daemon=True).start()
        monkeypatch.setattr("src.core.urlguard.ALLOWED_SCHEMES", {"http"})
        monkeypatch.setattr(
            "src.core.urlguard.resolved_addresses",
            lambda host: ["93.184.216.34"] if host == "localhost" else [host])
        yield f"http://localhost:{port}", requested
        instance.shutdown()
        instance.server_close()

    def test_a_redirect_to_a_private_address_is_not_followed(self, server, tmp_path):
        base, requested = server
        with pytest.raises(ClipRejected) as caught:
            fetch._fetch_direct(f"{base}/to-private", tmp_path / "x", 100, "image")
        assert caught.value.reason == "unsafe_url"
        assert requested == ["/to-private"]

    def test_a_redirect_to_a_public_address_is_followed(self, server, tmp_path):
        base, _ = server
        path = fetch._fetch_direct(f"{base}/to-public", tmp_path / "x", 100, "image")
        assert path.read_bytes() == b"data"

    def test_a_linked_file_is_checked_the_same_way(self, server):
        base, requested = server
        assert linking._head(f"{base}/to-private") is None
        assert requested == ["/to-private"]
        assert linking._head(f"{base}/to-public") == ("video/mp4", 4)
