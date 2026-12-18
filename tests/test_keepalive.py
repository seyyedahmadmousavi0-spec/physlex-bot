import urllib.request

from physvocab import keepalive


def test_keepalive_serves_health_and_head_and_404(monkeypatch):
    monkeypatch.delenv("KEEPALIVE_URL", raising=False)
    monkeypatch.setenv("KEEPALIVE_ENABLED", "1")
    started = keepalive.start(port=0)
    assert started is not None
    server, stop_event = started
    port = server.server_address[1]
    try:
        for path in ("/", "/health", "/healthz", "/ping"):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
                assert resp.status == 200
                assert b'"ok"' in resp.read()
        req = urllib.request.Request(f"http://127.0.0.1:{port}/health", method="HEAD")
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/unknown", timeout=5)
            assert False, "expected 404"
        except urllib.error.HTTPError as e:
            assert e.code == 404
    finally:
        stop_event.set()
        server.shutdown()
        server.server_close()


def test_keepalive_can_be_disabled(monkeypatch):
    monkeypatch.setenv("KEEPALIVE_ENABLED", "0")
    assert keepalive.start(port=0) is None
