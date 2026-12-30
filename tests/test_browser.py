"""Real Chromium against a local site whose content only exists after JavaScript runs."""

import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import net
from app.config import get_settings
from app.sources import Target, website

PAGES = {
    "/": "<title>Acme</title><body><script>document.body.innerHTML ="
    "'<h1>Freight, handled</h1><p>We process forty thousand customs documents by hand monthly.</p>"
    '<a href="/careers">Careers</a><a href="https://jobs.lever.co/acme">Jobs</a>\'</script>',
    "/careers": "<p>Join our operations team and help us key in shipping paperwork every day.</p>",
    "/endless": "<title>Loop</title><p>Hi</p>"
    "<script>setTimeout(() => { while (true) {} }, 300)</script>",
    "/challenge": "<title>Just a moment...</title><p>Verify you are human</p>",
}


class Handler(BaseHTTPRequestHandler):
    robots = ""
    home = "/"

    def do_GET(self):
        body = (
            self.robots
            if self.path == "/robots.txt"
            else PAGES.get(self.home if self.path == "/" else self.path, "")
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def site(monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), type("H", (Handler,), {}))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(get_settings(), "allow_private_hosts", True)
    real = website._visit
    base = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(
        website, "_visit", lambda page, url: real(page, url.replace("https://acme.test", base))
    )
    get = net.get_untrusted
    monkeypatch.setattr(net, "get_untrusted", lambda u: get(u.replace("https://acme.test", base)))
    yield server.RequestHandlerClass
    server.shutdown()


@pytest.mark.browser
def test_reads_javascript_content_and_careers_page(site):
    target = Target("Acme", "acme.test")
    result = website.fetch(target)
    text = " ".join(f["text"] for f in result.facts)
    assert result.status == "ok", result.note
    assert "Freight, handled" in text and "forty thousand customs documents" in text
    assert "https://jobs.lever.co/acme" in target.links


@pytest.mark.browser
def test_bot_check_is_left_alone(site):
    site.home = "/challenge"
    assert website.fetch(Target("Acme", "acme.test")).status == "blocked"


@pytest.mark.browser
def test_robots_txt_is_respected(site):
    site.robots = "User-agent: *\nDisallow: /"
    result = website.fetch(Target("Acme", "acme.test"))
    assert result.status == "blocked" and "robots.txt" in result.note


@pytest.mark.browser
def test_page_that_never_yields_is_abandoned(site, monkeypatch):
    site.home = "/endless"
    monkeypatch.setattr(get_settings(), "browser_deadline_seconds", 12)
    started = time.monotonic()
    result = website.fetch(Target("Acme", "acme.test"))
    assert result.status == "failed" and "gave up" in result.note
    assert time.monotonic() - started < 40

    site.home = "/"  # and the next company is unaffected
    assert website.fetch(Target("Acme", "acme.test")).status == "ok"
