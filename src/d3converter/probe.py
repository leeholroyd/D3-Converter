"""ffprobe wrapper."""
from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field

TEXT_SUB_CODECS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}


@dataclass
class Stream:
    index: int
    kind: str  # video | audio | subtitle | attachment | data
    codec: str
    language: str
    title: str
    raw: dict = field(repr=False)

    @property
    def is_text_sub(self) -> bool:
        return self.kind == "subtitle" and self.codec in TEXT_SUB_CODECS


@dataclass
class MediaInfo:
    path: str
    duration: float
    size: int
    streams: list[Stream]
    tags: dict
    mtime: float = 0.0

    def of(self, kind: str) -> list[Stream]:
        return [s for s in self.streams if s.kind == kind]

    def stream(self, index: int) -> Stream:
        return next(s for s in self.streams if s.index == index)

    @property
    def video(self) -> Stream | None:
        vids = [s for s in self.of("video") if not s.raw.get("disposition", {}).get("attached_pic")]
        return vids[0] if vids else None

    @property
    def is_dolby_vision(self) -> bool:
        v = self.video
        return bool(v and any(sd.get("side_data_type", "").startswith("DOVI") for sd in v.raw.get("side_data_list", [])))

    @property
    def already_processed(self) -> bool:
        return any(k.upper() == "D3_PROCESSED" for k in self.tags)


def probe(path: str) -> MediaInfo:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe could not read {path}: {proc.stderr.strip() or 'unknown error'}"
                           " (is this folder mounted in docker-compose.yml?)")
    out = proc.stdout
    data = json.loads(out)
    streams = [
        Stream(
            index=s["index"],
            kind=s.get("codec_type", ""),
            codec=s.get("codec_name", ""),
            language=s.get("tags", {}).get("language", "und"),
            title=s.get("tags", {}).get("title", ""),
            raw=s,
        )
        for s in data.get("streams", [])
    ]
    fmt = data.get("format", {})
    try:
        mtime = os.stat(path).st_mtime
    except OSError:
        mtime = 0.0
    return MediaInfo(
        path=path,
        duration=float(fmt.get("duration", 0) or 0),
        size=int(fmt.get("size", 0) or 0),
        streams=streams,
        tags=fmt.get("tags", {}) or {},
        mtime=mtime,
    )
