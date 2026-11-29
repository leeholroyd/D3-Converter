"""Detect the real language of audio and subtitle tracks."""
from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path
from functools import lru_cache

from .probe import MediaInfo, Stream

log = logging.getLogger(__name__)

ENGLISH, NOT_ENGLISH, UNKNOWN = "english", "not_english", "unknown"
# Average below the threshold, but at least one sample sounded English. Never grounds for deleting.
MAYBE = "maybe_english"
ENGLISH_TAGS = {"eng", "en"}


@lru_cache(maxsize=1)
def _whisper(model: str):
    from faster_whisper import WhisperModel
    return WhisperModel(model, device="cpu", compute_type="int8")


def _clip(path: str, audio_pos: int, start: float, seconds: int):
    """Decode a mono 16 kHz float32 clip with ffmpeg.

    We hand Whisper a numpy array rather than a file so faster-whisper never
    calls PyAV, whose API changes between releases.
    """
    import numpy as np
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{start:.1f}", "-i", path,
         "-map", f"0:a:{audio_pos}", "-t", str(seconds), "-ac", "1", "-ar", "16000",
         "-f", "s16le", "-"],
        check=True, capture_output=True,
    ).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def detect_audio(info: MediaInfo, model: str, threshold: float, seconds: int, points: list[float],
                 on_track=None, on_result=None) -> dict[int, str]:
    """Return {stream_index: ENGLISH|NOT_ENGLISH|UNKNOWN} for each audio stream.

    `on_result(stream_index, verdict, heard)` is called as each track is done; `heard` is the
    language Whisper thought most likely (ISO 639-1 code, e.g. "es"), or "" if it heard no speech."""
    whisper = _whisper(model)
    results: dict[int, str] = {}
    streams = info.of("audio")
    for pos, stream in enumerate(streams):
        if on_track:
            on_track(pos, len(streams))
        probs: list[float] = []
        heard: dict[str, float] = {}
        for p in points:
            audio = _clip(info.path, pos, info.duration * p, seconds)
            if audio.size < 16000 * 3:
                continue
            # Language detection runs inside transcribe(); the segments generator is lazy and
            # left unread so no actual transcription happens.
            _segments, meta = whisper.transcribe(audio, vad_filter=True, without_timestamps=True)
            if meta.duration_after_vad and meta.duration_after_vad > 3:
                all_probs = dict(meta.all_language_probs or [])
                probs.append(all_probs.get("en", 0.0))
                if meta.language:
                    heard[meta.language] = heard.get(meta.language, 0.0) + (meta.language_probability or 0.0)
        if not probs:
            results[stream.index] = UNKNOWN
        else:
            avg = sum(probs) / len(probs)
            if avg >= threshold:
                results[stream.index] = ENGLISH
            elif max(probs) >= threshold:
                results[stream.index] = MAYBE
            else:
                results[stream.index] = NOT_ENGLISH
        top = max(heard, key=heard.get) if heard else ""
        log.info("audio stream %s tagged=%s -> %s (%s, heard %s)", stream.index, stream.language,
                 results[stream.index], [round(x, 2) for x in probs], top or "nothing")
        if on_result:
            on_result(stream.index, results[stream.index], top)
    return results


@lru_cache(maxsize=1)
def _lingua():
    # Low accuracy mode loads only the trigram models, a fraction of the ~1 GB that preloading every
    # language takes. It is still reliable on the thousands of characters we feed it.
    from lingua import LanguageDetectorBuilder
    return LanguageDetectorBuilder.from_all_languages().with_low_accuracy_mode().build()


def _sub_texts(path: str, streams: list[Stream], minutes: int = 30) -> dict[int, str]:
    """Extract the first `minutes` of every text subtitle track in ONE ffmpeg pass.

    Subtitles are interleaved through the whole file, so extracting each track
    separately re-reads the entire file per track (minutes each on a big remux).
    """
    if not streams:
        return {}
    with tempfile.TemporaryDirectory() as tmp:
        cmd = ["ffmpeg", "-v", "error", "-y", "-t", str(minutes * 60), "-i", path]
        outs = {}
        for s in streams:
            dest = Path(tmp) / f"{s.index}.srt"
            cmd += ["-map", f"0:{s.index}", "-c:s", "srt", str(dest)]
            outs[s.index] = dest
        subprocess.run(cmd, check=True, capture_output=True)
        texts = {}
        for idx, dest in outs.items():
            raw = dest.read_text(errors="replace") if dest.exists() else ""
            lines = [l for l in raw.splitlines() if l and not l[0].isdigit()]
            texts[idx] = " ".join(lines)[:20000]
        return texts


def _by_tag(s: Stream, keep_untagged: bool = False) -> str:
    if s.language in ENGLISH_TAGS or (keep_untagged and s.language == "und"):
        return ENGLISH
    return UNKNOWN


def detect_subtitles(info: MediaInfo, keep_untagged_image_subs: bool = False,
                     heard: dict[int, str] | None = None) -> dict[int, str]:
    """Return {stream_index: ENGLISH|NOT_ENGLISH|UNKNOWN} for each subtitle stream.

    If `heard` is given, it is filled with {stream_index: detected language name} for text tracks
    that had enough text to read (e.g. "Spanish")."""
    from lingua import Language
    subs = info.of("subtitle")
    texts = _sub_texts(info.path, [s for s in subs if s.is_text_sub])
    results: dict[int, str] = {}
    for s in subs:
        if not s.is_text_sub:
            # Image subs (PGS/VobSub): trust the tag for now. OCR is a later milestone.
            results[s.index] = _by_tag(s, keep_untagged_image_subs)
        else:
            text = texts.get(s.index, "")
            if len(text) < 200:
                # Too little text to judge, typically forced subs that only cover foreign-language
                # scenes. Fall back to the tag rather than dropping them.
                results[s.index] = _by_tag(s)
            else:
                lang = _lingua().detect_language_of(text)
                results[s.index] = ENGLISH if lang == Language.ENGLISH else NOT_ENGLISH
                if heard is not None and lang is not None:
                    heard[s.index] = lang.name.title()
        log.info("subtitle stream %s (%s) tagged=%s -> %s", s.index, s.codec, s.language, results[s.index])
    return results
