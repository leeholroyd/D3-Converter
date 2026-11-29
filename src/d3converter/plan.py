"""Decide what to keep and how to encode."""
from __future__ import annotations

from dataclasses import dataclass, field

from .language import ENGLISH, ENGLISH_TAGS, MAYBE, NOT_ENGLISH, UNKNOWN
from .probe import MediaInfo

# Codecs that are already at least as efficient as HEVC: strip tracks only, never re-encode.
DEFAULT_SKIP_CODECS = ("hevc", "av1")


@dataclass
class Plan:
    keep_audio: list[int] = field(default_factory=list)
    keep_subs: list[int] = field(default_factory=list)
    reencode: bool = False
    no_english_audio: bool = False   # positively heard as not English: safe to delete and re-grab
    needs_review: bool = False       # unsure: leave the file alone and flag it
    nothing_to_do: bool = False
    drops_tracks: bool = False
    reason: str = ""


def make_plan(info: MediaInfo, audio_langs: dict[int, str], sub_langs: dict[int, str],
              skip_codecs=DEFAULT_SKIP_CODECS) -> Plan:
    plan = Plan()
    audio = info.of("audio")
    plan.keep_audio = [s.index for s in audio if audio_langs.get(s.index) == ENGLISH]
    if not plan.keep_audio:
        # No speech heard but tagged English (e.g. music only clips): trust the tag.
        plan.keep_audio = [s.index for s in audio
                           if audio_langs.get(s.index) == UNKNOWN and s.language in ENGLISH_TAGS]
    if not plan.keep_audio:
        verdicts = [audio_langs.get(s.index, UNKNOWN) for s in audio]
        if verdicts and all(v == NOT_ENGLISH for v in verdicts):
            plan.no_english_audio = True
            plan.reason = "no English audio detected"
        else:
            # Deleting is irreversible, so only do it when every track was clearly heard as another
            # language. Anything borderline or silent is left for a person to look at.
            plan.needs_review = True
            what = "borderline English" if MAYBE in verdicts else "too little speech to judge"
            plan.reason = f"no track clearly English ({what}); file left untouched"
        return plan

    plan.keep_subs = [s.index for s in info.of("subtitle") if sub_langs.get(s.index) == ENGLISH]

    v = info.video
    plan.reencode = bool(v and v.codec not in skip_codecs and not info.is_dolby_vision)

    dropping = (len(audio) - len(plan.keep_audio)) + (len(info.of("subtitle")) - len(plan.keep_subs))
    plan.drops_tracks = dropping > 0
    if not plan.reencode and dropping == 0:
        plan.nothing_to_do = True
        plan.reason = f"already {v.codec.upper() if v else 'efficient'} with only English tracks"
    return plan
