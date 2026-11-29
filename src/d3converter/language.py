"""Detect the real language of audio and subtitle tracks."""
from __future__ import annotations

import logging
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from .probe import MediaInfo, Stream

log = logging.getLogger(__name__)

ENGLISH, NOT_ENGLISH, UNKNOWN = "english", "not_english", "unknown"


@lru_cache(maxsize=1)
def _whisper(model: str):
    from faster_whisper import WhisperModel
    return WhisperModel(model, device="cpu", compute_type="int8")


def _clip(path: str, audio_pos: int, start: float, seconds: int, dest: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.1f}", "-i", path,
         "-map", f"0:a:{audio_pos}", "-t", str(seconds), "-ac", "1", "-ar", "16000", str(dest)],
        check=True,
    )


def detect_audio(info: MediaInfo, model: str, threshold: float, seconds: int, points: list[float]) -> dict[int, str]:
    """Return {stream_index: ENGLISH|NOT_ENGLISH|UNKNOWN} for each audio stream."""
    whisper = _whisper(model)
    results: dict[int, str] = {}
    with tempfile.TemporaryDirectory() as tmp:
        for pos, stream in enumerate(info.of("audio")):
            probs: list[float] = []
            for i, p in enumerate(points):
                wav = Path(tmp) / f"a{pos}_{i}.wav"
                _clip(info.path, pos, info.duration * p, seconds, wav)
                segments, meta = whisper.transcribe(str(wav), vad_filter=True, without_timestamps=True)
                next(iter(segments), None)  # force detection to run
                if meta.duration_after_vad and meta.duration_after_vad > 3:
                    all_probs = dict(meta.all_language_probs or [])
                    probs.append(all_probs.get("en", 0.0))
            if not probs:
                results[stream.index] = UNKNOWN
            else:
                avg = sum(probs) / len(probs)
                results[stream.index] = ENGLISH if avg >= threshold else NOT_ENGLISH
            log.info("audio stream %s tagged=%s -> %s (%s)", stream.index, stream.language, results[stream.index], probs)
    return results


@lru_cache(maxsize=1)
def _lingua():
    from lingua import LanguageDetectorBuilder
    return LanguageDetectorBuilder.from_all_languages().with_preloaded_language_models().build()


def _sub_text(path: str, stream: Stream) -> str:
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-map", f"0:{stream.index}", "-f", "srt", "-"],
        check=True, capture_output=True, text=True, errors="replace",
    ).stdout
    lines = [l for l in out.splitlines() if l and not l[0].isdigit()]
    return " ".join(lines)[:20000]


def detect_subtitle(info: MediaInfo, stream: Stream) -> str:
    if not stream.is_text_sub:
        # Image subs (PGS/VobSub): trust the tag for now. OCR is a later milestone.
        return ENGLISH if stream.language in {"eng", "en"} else UNKNOWN
    text = _sub_text(info.path, stream)
    if len(text) < 200:
        return UNKNOWN
    from lingua import Language
    lang = _lingua().detect_language_of(text)
    return ENGLISH if lang == Language.ENGLISH else NOT_ENGLISH
