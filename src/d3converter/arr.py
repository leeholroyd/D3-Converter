"""Minimal Sonarr/Radarr API client."""
from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)


class Arr:
    def __init__(self, kind: str, url: str, key: str):
        self.kind = kind  # "sonarr" | "radarr"
        self.client = httpx.Client(base_url=f"{url}/api/v3", headers={"X-Api-Key": key}, timeout=30)

    def command(self, name: str, **body) -> None:
        self.client.post("/command", json={"name": name, **body}).raise_for_status()

    def rescan(self, item_id: int) -> None:
        if self.kind == "sonarr":
            self.command("RescanSeries", seriesId=item_id)
        else:
            self.command("RescanMovie", movieId=item_id)

    def fail_and_research(self, item_id: int, file_id: int, download_id: str | None,
                          episode_ids: list[int] | None = None) -> None:
        """Blocklist the release, delete the file, search again."""
        if download_id:
            params = {"downloadId": download_id, "eventType": "grabbed"}
            hist = self.client.get("/history", params=params).json()
            for rec in hist.get("records", []):
                self.client.post(f"/history/failed/{rec['id']}").raise_for_status()
                log.info("%s: marked history %s failed", self.kind, rec["id"])
        path = "/episodefile" if self.kind == "sonarr" else "/moviefile"
        self.client.delete(f"{path}/{file_id}").raise_for_status()
        if self.kind == "sonarr":
            self.command("EpisodeSearch", episodeIds=episode_ids or [])
        else:
            self.command("MoviesSearch", movieIds=[item_id])
