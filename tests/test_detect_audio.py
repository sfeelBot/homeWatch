import numpy as np

from homewatch import sources
from homewatch.config import AudioConfig
import sys

from homewatch.detect_audio import FRAME_BYTES, VoiceDetector, make_voice_detector

RATE = 16000


class FakeVad:
    def __init__(self, answers):
        self.answers = iter(answers)

    def is_speech(self, frame, rate):
        assert len(frame) == FRAME_BYTES and rate == RATE
        return next(self.answers)


def pcm(n_frames, amp):
    x = (np.sin(np.arange(n_frames * 480) * 0.3) * amp).astype(np.int16)
    return x.tobytes()


def cfg(**kw):
    return AudioConfig(window_frames=10, ratio=0.6, min_rms=300, **kw)


def test_all_voiced_loud_triggers_after_window_fills():
    d = VoiceDetector(cfg(), vad=FakeVad([True] * 100))
    out = [d.feed(pcm(1, 5000)) for _ in range(10)]
    assert out[:9] == [False] * 9 and out[9] is True


def test_quiet_frames_do_not_count_even_if_vad_says_speech():
    d = VoiceDetector(cfg(), vad=FakeVad([True] * 100))
    assert not any(d.feed(pcm(1, 50)) for _ in range(30))


def test_ratio_threshold():
    answers = [True] * 5 + [False] * 5  # 0.5 < 0.6
    d = VoiceDetector(cfg(), vad=FakeVad(answers))
    assert not d.feed(pcm(10, 5000))
    d = VoiceDetector(cfg(), vad=FakeVad([True] * 6 + [False] * 4))
    assert d.feed(pcm(10, 5000))


def test_voice_clears_after_silence():
    d = VoiceDetector(cfg(), vad=FakeVad([True] * 10 + [False] * 10))
    assert d.feed(pcm(10, 5000))
    assert not d.feed(pcm(10, 5000))


def test_partial_frames_buffered_across_calls():
    d = VoiceDetector(cfg(), vad=FakeVad([True] * 10))
    data = pcm(10, 5000)
    out = [d.feed(data[i:i + 700]) for i in range(0, len(data), 700)]
    assert out[-1] is True


def test_empty_and_odd_input():
    d = VoiceDetector(cfg(), vad=FakeVad([]))
    assert d.feed(b"") is False
    assert d.feed(b"\x01") is False  # half a sample: kept, no crash


def test_real_vad_silence_and_white_noise_not_voice():
    c = AudioConfig(window_frames=10, ratio=0.6, min_rms=300, aggressiveness=3)
    d = VoiceDetector(c)
    assert not d.feed(bytes(FRAME_BYTES * 30))  # silence
    # moderate noise above the RMS gate; very loud white noise fools webrtcvad (known)
    rng = np.random.default_rng(1)
    noise = rng.integers(-1000, 1000, 480 * 60).astype(np.int16).tobytes()
    assert not d.feed(noise)


def test_reset_clears_real_vad_speech_history():
    config = AudioConfig(window_frames=6, ratio=0.6, min_rms=200, aggressiveness=1)
    detector = VoiceDetector(config)
    assert detector.feed(pcm(1, 5000) * 50)
    detector.reset()
    constant = np.full(480 * 6, 300, np.int16).tobytes()
    assert not detector.feed(constant)


def test_no_mic_returns_none(monkeypatch):
    monkeypatch.setattr(sources, "_input_devices", lambda: [])
    assert sources.open_mic() is None


def test_no_sounddevice_returns_none(monkeypatch):
    def boom():
        raise ImportError("no sounddevice")
    monkeypatch.setattr(sources, "_input_devices", boom)
    assert sources.open_mic() is None


def test_open_camera_none_when_nothing_present(monkeypatch):
    from homewatch.config import CameraConfig
    monkeypatch.setattr(sources, "_open_realsense", lambda cfg: None)
    monkeypatch.setattr(sources, "_open_webcam", lambda cfg: None)
    assert sources.open_camera(CameraConfig()) is None
    assert sources.open_camera(CameraConfig(mode="realsense")) is None


def test_odd_sized_chunks_keep_sample_alignment():
    data = pcm(10, 5000)
    ref = VoiceDetector(cfg(), vad=FakeVad([True] * 10)).feed(data)
    d = VoiceDetector(cfg(), vad=FakeVad([True] * 10))
    out = [d.feed(data[i:i + 701]) for i in range(0, len(data), 701)]
    assert out[-1] is ref is True


def test_make_voice_detector_none_without_webrtcvad(monkeypatch):
    monkeypatch.setitem(sys.modules, "webrtcvad", None)  # import raises ImportError
    assert make_voice_detector(AudioConfig()) is None


def test_make_voice_detector_real():
    assert isinstance(make_voice_detector(AudioConfig()), VoiceDetector)


def test_no_mic_stream_closed_when_start_fails(monkeypatch):
    closed = []

    class Stream:
        def __init__(self, **kw):
            pass

        def start(self):
            raise OSError("busy")

        def close(self):
            closed.append(1)

    class Sd:
        RawInputStream = Stream

    monkeypatch.setattr(sources, "_input_devices", lambda: [1])
    monkeypatch.setitem(sys.modules, "sounddevice", Sd)
    assert sources.open_mic() is None
    assert closed == [1]
