from pathlib import Path
from types import SimpleNamespace
import subprocess
import traceback

import pytest

from marketa_sync.media.language import (
    LanguageDetectionError,
    WhisperLanguageDetector,
)


def test_remote_sample_has_bounded_ffmpeg_timeout(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["timeout"] = kwargs["timeout"]
        Path(command[-1]).write_bytes(b"wav")
        return SimpleNamespace(returncode=0)

    class FakeModel:
        def transcribe(self, _path, **_kwargs):
            return [], SimpleNamespace(language="cs", language_probability=0.9)

    monkeypatch.delenv("WHISPER_FFMPEG_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr("subprocess.run", fake_run)
    detector = WhisperLanguageDetector(seconds=75)
    detector._model = FakeModel()

    assert detector.detect("https://stream.example/video") == ("cs", 0.9)
    assert seen["timeout"] == 120
    command = seen["command"]
    assert command[command.index("-rw_timeout") + 1] == "120000000"
    assert "-nostdin" in command


def test_stuck_whisper_worker_is_killed_after_timeout(tmp_path) -> None:
    class FakeConnection:
        closed = False

        def send(self, _sample):
            return None

        def poll(self, _timeout):
            return False

        def close(self):
            self.closed = True

    class FakeProcess:
        killed = False
        joined = False

        def is_alive(self):
            return True

        def kill(self):
            self.killed = True

        def join(self, timeout):
            assert timeout == 5
            self.joined = True

    connection = FakeConnection()
    process = FakeProcess()
    detector = WhisperLanguageDetector(inference_timeout_seconds=1)
    detector._worker_connection = connection
    detector._worker_process = process
    sample = tmp_path / "sample.wav"
    sample.write_bytes(b"wav")

    with pytest.raises(LanguageDetectionError, match="inference timed out"):
        detector._transcribe(sample)

    assert connection.closed
    assert process.killed
    assert process.joined


def test_ffmpeg_timeout_is_recoverable_and_does_not_expose_session(monkeypatch):
    sample_paths = []

    def timeout(command, **kwargs):
        sample_paths.append(Path(command[-1]))
        sample_paths[-1].write_bytes(b"partial")
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr("subprocess.run", timeout)
    monkeypatch.delenv("WHISPER_FFMPEG_TIMEOUT_SECONDS", raising=False)
    detector = WhisperLanguageDetector(seconds=75)
    media_url = "https://source.example/video?session=private-token"
    with pytest.raises(LanguageDetectionError, match="timed out after 120 seconds") as caught:
        detector.detect(media_url)

    diagnostic = "".join(traceback.format_exception(caught.value))
    assert "private-token" not in diagnostic
    assert "source.example" not in diagnostic
    assert not sample_paths[0].parent.exists()


@pytest.mark.parametrize(
    ("timeouts", "spoken_offsets", "expected_offsets"),
    [
        ({2500}, {5000, 7500, 1000}, [2500, 5000, 7500, 1000]),
        ({7500}, {2500, 5000, 1000}, [2500, 5000, 7500, 1000]),
        ({2500, 1000}, {5000, 7500}, [2500, 5000, 7500, 1000]),
        ({2500}, {5000}, [2500, 5000, 7500, 1000, 4000, 6000, 9000]),
    ],
)
def test_audio_consensus_can_replace_one_timed_out_seek(
        monkeypatch, timeouts, spoken_offsets, expected_offsets):
    seen = []

    def run(command, **kwargs):
        offset = int(command[command.index("-ss") + 1])
        seen.append(offset)
        if offset in timeouts:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        Path(command[-1]).write_text(str(offset))
        return SimpleNamespace(returncode=0)

    def transcribe(sample):
        if int(sample.read_text()) not in spoken_offsets:
            from marketa_sync.media.language import NoSpeechInSample
            raise NoSpeechInSample("No speech in the audio sample")
        return "fr", 0.92

    monkeypatch.setattr("subprocess.run", run)
    detector = WhisperLanguageDetector()
    monkeypatch.setattr(detector, "_transcribe", transcribe)
    if len(spoken_offsets) == 3:
        assert detector.detect_consensus("https://source.example/video", 10000,
                                         preferred_language="fr") == ("fr", 0.92)
    else:
        with pytest.raises(LanguageDetectionError, match="audio sampling timed out"):
            detector.detect_consensus("https://source.example/video", 10000,
                                      preferred_language="fr")
    assert seen == expected_offsets


SILENT_GUESS = ("en", 0.33390650153160095)


def consensus_detector(results):
    """A detector whose samples at given offsets return fixed results."""
    detector = WhisperLanguageDetector()
    seen = []

    def detect_at(_url, offset):
        seen.append(offset)
        result = results.get(offset, "speechless")
        if result == "speechless":
            from marketa_sync.media.language import NoSpeechInSample
            raise NoSpeechInSample("No speech in the audio sample")
        return result

    detector._detect_at = detect_at
    return detector, seen


def test_sample_without_speech_is_replaced_instead_of_diluting_a_rejection():
    # Michael Jackson's This Is It in the Czech-dub lane: an English file whose
    # first sample is music. The speechless guess used to pull the average
    # below the threshold, so the film was "uncertain" on every retry.
    detector, seen = consensus_detector({2500: ("en", 0.75), 5000: ("en", 0.75),
                                         4000: ("en", 0.88)})
    language, probability = detector.detect_consensus("u", 10000, preferred_language="cs")
    assert language == "en" and probability >= 0.65
    assert seen == [2500, 5000, 7500, 1000, 4000, 6000, 9000][:len(seen)]
    assert 4000 in seen


def test_wanted_language_heard_once_still_wins():
    detector, _ = consensus_detector({2500: ("cs", 0.93), 5000: ("cs", 0.92),
                                      7500: ("en", 0.4)})
    assert detector.detect_consensus("u", 10000, preferred_language="cs") == ("cs", 0.93)


def test_weak_wanted_language_stays_uncertain():
    # Czech was heard, only weakly: neither accept nor reject, keep it uncertain.
    detector, _ = consensus_detector({2500: ("cs", 0.4), 5000: ("sk", 0.5),
                                      7500: ("sk", 0.5)})
    language, probability = detector.detect_consensus("u", 10000, preferred_language="cs")
    assert language == "sk" and probability == 0.5


def test_film_without_any_speech_is_reported_as_such():
    from marketa_sync.media.language import NoSpeechInSample
    detector, seen = consensus_detector({})
    with pytest.raises(NoSpeechInSample, match="any sampled audio"):
        detector.detect_consensus("u", 10000, preferred_language="en")
    assert len(seen) == 7


def test_voice_filter_without_speech_is_not_a_language(tmp_path):
    from marketa_sync.media.language import NoSpeechInSample

    class Model:
        def __init__(self, speech):
            self.speech = speech

        def transcribe(self, _path, **_kwargs):
            return [], SimpleNamespace(language=SILENT_GUESS[0], language_probability=SILENT_GUESS[1],
                                       duration=75.0, duration_after_vad=self.speech)

    sample = tmp_path / "sample.wav"
    sample.write_bytes(b"wav")
    detector = WhisperLanguageDetector()
    detector._model = Model(0.0)
    with pytest.raises(NoSpeechInSample):
        detector._transcribe(sample)
    detector._model = Model(42.0)
    assert detector._transcribe(sample) == SILENT_GUESS


def test_worker_reports_a_speechless_sample(tmp_path):
    from marketa_sync.media.language import NoSpeechInSample

    class Connection:
        def send(self, _sample):
            return None

        def poll(self, _timeout):
            return True

        def recv(self):
            return ("no_speech",)

    class Process:
        def is_alive(self):
            return True

    detector = WhisperLanguageDetector()
    detector._worker_connection, detector._worker_process = Connection(), Process()
    sample = tmp_path / "sample.wav"
    sample.write_bytes(b"wav")
    with pytest.raises(NoSpeechInSample):
        detector._transcribe(sample)
    assert detector._worker_process is not None  # the worker is kept for the next sample


def test_each_audio_sample_and_the_decision_are_logged(capsys):
    detector, _ = consensus_detector({2500: ("fr", 0.62), 5000: ("en", 0.41),
                                      7500: ("fr", 0.58)})
    detector.detect_consensus("https://secret.example/video?token=abc", 10000,
                              preferred_language="en")
    out = capsys.readouterr().out
    assert "audio_sample offset=2500 language=fr probability=0.62" in out
    assert "audio_sample offset=5000 language=en probability=0.41" in out
    assert "audio_consensus preferred=en samples=3 language=fr probability=0.60" in out
    assert "secret.example" not in out and "token" not in out


def test_speechless_sample_is_logged_without_a_language(capsys):
    detector, _ = consensus_detector({2500: ("en", 0.9), 5000: ("en", 0.9),
                                      4000: ("en", 0.9)})
    detector.detect_consensus("u", 10000, preferred_language="en")
    assert "audio_sample offset=7500 result=no_speech" in capsys.readouterr().out
