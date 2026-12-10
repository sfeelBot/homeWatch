import logging

from homewatch import notify
from homewatch.notify import Notifier


def test_failure_does_not_raise_or_leak_topic(monkeypatch, caplog):
    def boom(*a, **k):
        raise OSError("cannot reach https://ntfy.sh/SECRETTOPIC")
    monkeypatch.setattr(notify.urllib.request, "urlopen", boom)
    with caplog.at_level(logging.WARNING):
        assert Notifier("https://ntfy.sh", "SECRETTOPIC")._post("t", "m") is False
    assert "SECRETTOPIC" not in caplog.text and caplog.text


def test_posts_to_topic(monkeypatch):
    seen = {}

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake(req, timeout):
        seen.update(url=req.full_url, data=req.data, title=req.get_header("Title"), t=timeout)
        return R()
    monkeypatch.setattr(notify.urllib.request, "urlopen", fake)
    assert Notifier("http://h/", "tp", timeout=3)._post("T", "msg") is True
    assert seen == {"url": "http://h/tp", "data": b"msg", "title": "T", "t": 3}


def test_empty_topic_is_off(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not post")
    monkeypatch.setattr(notify.urllib.request, "urlopen", boom)
    Notifier("http://h", "").notify("t", "m")


def test_invalid_request_is_handled_without_exposing_topic(monkeypatch, caplog):
    topic = "fixture-topic-invalid"

    def reject(url, **kwargs):
        raise ValueError(url)

    monkeypatch.setattr("urllib.request.Request", reject)
    assert Notifier("https://example.invalid", topic)._post("fixture", "fixture") is False
    assert "ValueError" in caplog.text and topic not in caplog.text
