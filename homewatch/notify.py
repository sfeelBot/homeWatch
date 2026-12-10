"""ntfy push. Never raises, never logs the URL/topic (the topic is the secret)."""
import logging
import threading
import urllib.request

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, url: str, topic: str, timeout=5):
        self._url, self._topic, self._timeout = url.rstrip("/"), topic, timeout

    def notify(self, title: str, message: str) -> None:
        """Fire and forget in a thread so a slow ntfy never stalls the frame loop."""
        if self._topic:
            threading.Thread(target=self._post, args=(title, message), daemon=True).start()

    def _post(self, title, message) -> bool:
        try:
            req = urllib.request.Request(
                f"{self._url}/{self._topic}", data=message.encode(), method="POST",
                headers={"Title": title},
            )
            with urllib.request.urlopen(req, timeout=self._timeout):
                return True
        except Exception as e:  # str(e) may contain the URL
            log.warning("ntfy push failed: %s", type(e).__name__)
            return False
