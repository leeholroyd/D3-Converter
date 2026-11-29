"""Decide what to keep and how to encode."""
from __future__ import annotations

from dataclasses import dataclass, field

from .language import ENGLISH, UNKNOWN
from .probe import MediaInfo


@dataclass
class Plan:
    keep_audio: list[int] = field(default_factory=list)
    keep_subs: list[int] = field(default_factory=list)
    reencode: bool = False
    no_english_audio: bool = False
    nothing_to_do: bool = False
    reason: str = ""


def make_plan(info: MediaInfo, audio_langs: dict[int, str], sub_langs: dict[int, str]) -> Plan:
    plan = Plan()
    audio = info.of("audio")
    plan.keep_audio = [s.index for s in audio if audio_langs.get(s.index) == ENGLISH]
    if not plan.keep_audio:
        # No speech heard but tagged English (e.g. music only clips): trust the tag.
        plan.keep_audio = [s.index for s in audio
                           if audio_langs.get(s.index) == UNKNOWN and s.language in {"eng", "en"}]
    if not plan.keep_audio:
        plan.no_english_audio = True
        plan.reason = "no English audio detected"
        return plan

    plan.keep_subs = [s.index for s in info.of("subtitle") if sub_langs.get(s.index) == ENGLISH]

    v = info.video
    plan.reencode = bool(v and v.codec != "hevc" and not info.is_dolby_vision)

    dropping = (len(audio) - len(plan.keep_audio)) + (len(info.of("subtitle")) - len(plan.keep_subs))
    if not plan.reencode and dropping == 0:
        plan.nothing_to_do = True
        plan.reason = "already HEVC with only English tracks"
    return plan
