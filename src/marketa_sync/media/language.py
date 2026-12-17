from __future__ import annotations

import multiprocessing
import os
import subprocess
import tempfile
import threading
from collections import defaultdict
from multiprocessing.connection import Connection
from pathlib import Path

from .media_auth import input_options


class LanguageDetectionError(RuntimeError):
    pass


class NoSpeechInSample(LanguageDetectionError):
    """The voice filter kept no speech, so Whisper's language is a constant guess."""


class AudioSampleTimeout(LanguageDetectionError):
    """FFmpeg timed out reading one audio position."""


# Whisper's voice filter can drop a whole sample (music, silence, a title card).
# Language detection then runs on nothing and always answers "en" with the same
# low probability, which is no evidence about the film's audio at all.
MIN_SPEECH_SECONDS = 1.0
CONSENSUS_FRACTIONS = (0.25, 0.5, 0.75)
FALLBACK_FRACTIONS = (0.1, 0.4, 0.6, 0.9)


def _has_speech(info) -> bool:
    speech = getattr(info, "duration_after_vad", None)
    return speech is None or float(speech) >= MIN_SPEECH_SECONDS


def _whisper_worker(connection: Connection, settings: dict[str, object]) -> None:
    """Keep Whisper isolated so a stuck native inference can be terminated."""
    try:
        from faster_whisper import WhisperModel  # type: ignore

        model = WhisperModel(**settings)
        connection.send(("ready", None))
        while True:
            sample = connection.recv()
            if sample is None:
                return
            try:
                _segments, info = model.transcribe(
                    sample, beam_size=1, vad_filter=True
                )
                if not _has_speech(info):
                    connection.send(("no_speech",))
                    continue
                connection.send(
                    (
                        "result",
                        (info.language or "").lower(),
                        float(info.language_probability or 0.0),
                    )
                )
            except Exception as error:
                connection.send(("error", type(error).__name__))
    except (EOFError, BrokenPipeError):
        return
    except Exception as error:
        try:
            connection.send(("error", type(error).__name__))
        except (EOFError, BrokenPipeError):
            pass
    finally:
        connection.close()


class WhisperLanguageDetector:
    def __init__(
        self, *, seconds: int = 75, inference_timeout_seconds: int | None = None
    ):
        self.seconds = seconds
        self.inference_timeout_seconds = (
            inference_timeout_seconds
            if inference_timeout_seconds is not None
            else int(os.environ.get("WHISPER_INFERENCE_TIMEOUT_SECONDS", "180"))
        )
        if self.inference_timeout_seconds <= 0:
            raise ValueError("Whisper inference timeout must be positive")
        self._model = None
        self._worker_process = None
        self._worker_connection: Connection | None = None
        self._worker_lock = threading.RLock()

    def _load_model(self):
        if self._model is not None:
            return self._model
        try:
            from faster_whisper import WhisperModel  # type: ignore
        except ImportError as error:
            raise LanguageDetectionError("faster-whisper is not installed") from error
        self._model = WhisperModel(
            os.environ.get("WHISPER_MODEL", "small"),
            device=os.environ.get("WHISPER_DEVICE", "cpu"),
            compute_type=os.environ.get("WHISPER_COMPUTE_TYPE", "int8"),
            cpu_threads=int(os.environ.get("WHISPER_CPU_THREADS", "0")),
            num_workers=int(os.environ.get("WHISPER_NUM_WORKERS", "1")),
        )
        return self._model

    def _stop_worker(self) -> None:
        connection = self._worker_connection
        process = self._worker_process
        self._worker_connection = None
        self._worker_process = None
        if connection is not None:
            connection.close()
        if process is not None:
            if process.is_alive():
                process.kill()
            process.join(timeout=5)

    def _start_worker(self) -> None:
        context = multiprocessing.get_context("spawn")
        parent_connection, child_connection = context.Pipe()
        settings = {
            "model_size_or_path": os.environ.get("WHISPER_MODEL", "small"),
            "device": os.environ.get("WHISPER_DEVICE", "cpu"),
            "compute_type": os.environ.get("WHISPER_COMPUTE_TYPE", "int8"),
            "cpu_threads": int(os.environ.get("WHISPER_CPU_THREADS", "0")),
            "num_workers": int(os.environ.get("WHISPER_NUM_WORKERS", "1")),
        }
        process = context.Process(
            target=_whisper_worker,
            args=(child_connection, settings),
            daemon=True,
        )
        process.start()
        child_connection.close()
        self._worker_process = process
        self._worker_connection = parent_connection
        message = self._receive_worker_message("Whisper model startup")
        if message[0] != "ready":
            self._stop_worker()
            raise LanguageDetectionError(
                f"Whisper model startup failed ({message[1]})"
            )

    def _receive_worker_message(self, operation: str) -> tuple:
        assert self._worker_connection is not None
        try:
            if not self._worker_connection.poll(self.inference_timeout_seconds):
                self._stop_worker()
                raise LanguageDetectionError(f"{operation} timed out")
            message = self._worker_connection.recv()
        except (EOFError, OSError) as error:
            self._stop_worker()
            raise LanguageDetectionError(
                f"{operation} stopped unexpectedly"
            ) from error
        if not isinstance(message, tuple) or not message:
            self._stop_worker()
            raise LanguageDetectionError("Whisper worker returned invalid output")
        return message

    def _transcribe(self, sample: Path) -> tuple[str, float]:
        # Tests and callers may inject a lightweight model explicitly. Normal
        # production inference runs in a reusable child process with a hard
        # deadline because native Whisper code cannot be stopped by a thread.
        if self._model is not None:
            _segments, info = self._model.transcribe(
                str(sample), beam_size=1, vad_filter=True
            )
            if not _has_speech(info):
                raise NoSpeechInSample("No speech in the audio sample")
            return (info.language or "").lower(), float(
                info.language_probability or 0.0
            )
        with self._worker_lock:
            if self._worker_process is None or not self._worker_process.is_alive():
                self._stop_worker()
                self._start_worker()
            assert self._worker_connection is not None
            try:
                self._worker_connection.send(str(sample))
            except (BrokenPipeError, EOFError, OSError) as error:
                self._stop_worker()
                raise LanguageDetectionError(
                    "Whisper inference worker is unavailable"
                ) from error
            message = self._receive_worker_message("Whisper inference")
            if message[0] == "no_speech":
                raise NoSpeechInSample("No speech in the audio sample")
            if message[0] == "error":
                self._stop_worker()
                raise LanguageDetectionError(
                    f"Whisper inference failed ({message[1]})"
                )
            if message[0] != "result":
                self._stop_worker()
                raise LanguageDetectionError("Whisper worker returned invalid output")
            return str(message[1]), float(message[2])

    def _detect_at(self, media_url: str, offset: int) -> tuple[str, float]:
        with tempfile.TemporaryDirectory() as temporary_directory:
            sample = Path(temporary_directory) / "sample.wav"
            ffmpeg_timeout = max(
                self.seconds + 30,
                int(os.environ.get("WHISPER_FFMPEG_TIMEOUT_SECONDS", "120")),
            )
            command = [
                "ffmpeg",
                "-y",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-rw_timeout",
                str(ffmpeg_timeout * 1_000_000),
                "-ss",
                str(offset),
                "-t",
                str(self.seconds),
                *input_options(media_url),
                "-i",
                media_url,
                *(["-map", self.audio_stream] if getattr(self, "audio_stream", None) else []),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                str(sample),
            ]
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=ffmpeg_timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                # Discovery handles this as a failed candidate. Suppress the
                # original exception, whose command contains a session URL.
                raise AudioSampleTimeout(
                    f"ffmpeg audio sampling timed out after {ffmpeg_timeout} seconds"
                ) from None
            if result.returncode != 0 or not sample.exists() or sample.stat().st_size == 0:
                raise LanguageDetectionError("ffmpeg could not create an audio sample")
            language, probability = self._transcribe(sample)
            if not language:
                raise LanguageDetectionError("Whisper returned no language")
            return language, probability

    def detect(self, media_url: str) -> tuple[str, float]:
        return self._detect_at(
            media_url, int(os.environ.get("WHISPER_SAMPLE_OFFSET", "180"))
        )

    def detect_consensus(
        self,
        media_url: str,
        duration_sec: int | None,
        *,
        initial: tuple[str, float] | None = None,
        preferred_language: str | None = None,
    ) -> tuple[str, float]:
        """Resolve the audio language from dispersed movie samples.

        Samples without speech and one timed-out seek can be replaced from further offsets.
        When no audible sample is in the preferred language, the confident
        majority language rejects the file instead of a diluted average that
        would leave it "uncertain" forever.
        """
        duration = max(int(duration_sec or 0), 900)
        samples = [initial] if initial else []
        required_samples = len(CONSENSUS_FRACTIONS) + bool(initial)
        sample_timeout = None
        for fraction in (*CONSENSUS_FRACTIONS, *FALLBACK_FRACTIONS):
            if len(samples) >= required_samples:
                break
            offset = int(duration * fraction)
            try:
                samples.append(self._detect_at(media_url, offset))
                print(f"audio_sample offset={offset} language={samples[-1][0]} "
                      f"probability={float(samples[-1][1]):.2f}", flush=True)
            except NoSpeechInSample:
                print(f"audio_sample offset={offset} result=no_speech", flush=True)
                continue
            except AudioSampleTimeout as error:
                print(f"audio_sample offset={offset} result=timeout", flush=True)
                # Bound network retries and keep the usual amount of evidence.
                if sample_timeout is not None:
                    raise
                sample_timeout = error
        if sample_timeout is not None:
            if len(samples) < required_samples:
                raise sample_timeout
            print("audio_sampling_recovered reason=seek_timeout", flush=True)
        if not samples:
            raise NoSpeechInSample("No speech in any sampled audio")
        grouped: dict[str, list[float]] = defaultdict(list)
        for language, probability in samples:
            grouped[language.lower()].append(float(probability))
        preferred = (preferred_language or "").lower()
        result = self._consensus_result(grouped, preferred, len(samples))
        print(f"audio_consensus preferred={preferred or '-'} samples={len(samples)} "
              f"language={result[0]} probability={result[1]:.2f}", flush=True)
        return result

    @staticmethod
    def _consensus_result(grouped, preferred, sample_count):
        if preferred in grouped and max(grouped[preferred]) >= 0.55:
            return preferred, max(grouped[preferred])
        winner, probabilities = max(
            grouped.items(),
            key=lambda item: (len(item[1]), sum(item[1]), item[0]),
        )
        if preferred and preferred not in grouped and len(probabilities) * 2 > sample_count:
            # The wanted language was never heard: the majority language's
            # clearest sample decides, so a wrong-language file is rejected.
            return winner, max(probabilities)
        return winner, sum(probabilities) / len(probabilities)
