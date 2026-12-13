"""Voice detector: webrtcvad on 30 ms frames, gated by RMS, sliding-window ratio."""
import logging
from collections import deque

import numpy as np

from .config import AudioConfig

log = logging.getLogger(__name__)
RATE = 16000
FRAME_BYTES = RATE * 30 // 1000 * 2  # 30 ms of mono int16


class VoiceDetector:
    def __init__(self, cfg: AudioConfig | None = None, vad=None):
        self.cfg = cfg or AudioConfig()
        self._vad_factory = None
        if vad is None:
            import webrtcvad  # lazy: only needed when audio is used
            self._vad_factory = webrtcvad.Vad
            vad = self._vad_factory(self.cfg.aggressiveness)
        self._vad = vad
        self._buf = bytearray()
        self._win = deque(maxlen=self.cfg.window_frames)

    def reset(self):
        if self._vad_factory is not None:
            self._vad = self._vad_factory(self.cfg.aggressiveness)
        self._buf.clear()
        self._win.clear()

    def feed(self, pcm16: bytes) -> bool:
        """Feed 16 kHz mono int16 PCM of any length. True while voice is present.

        A trailing odd byte (half a sample) stays buffered until its other half arrives.
        """
        buf = self._buf
        buf += pcm16
        off = 0
        while len(buf) - off >= FRAME_BYTES:
            self._win.append(self._voiced(bytes(buf[off:off + FRAME_BYTES])))
            off += FRAME_BYTES
        del buf[:off]
        w = self._win
        return len(w) == w.maxlen and sum(w) / len(w) >= self.cfg.ratio

    def _voiced(self, frame: bytes) -> bool:
        x = np.frombuffer(frame, np.int16).astype(np.float32)
        if float(np.sqrt(np.mean(x * x))) < self.cfg.min_rms:
            return False
        return bool(self._vad.is_speech(frame, RATE))


def make_voice_detector(cfg: AudioConfig) -> VoiceDetector | None:
    """VoiceDetector with real webrtcvad, or None (logged) when it is not installed."""
    try:
        return VoiceDetector(cfg)
    except ImportError as e:
        log.warning("webrtcvad unavailable, voice detection off: %s", e)
        return None
