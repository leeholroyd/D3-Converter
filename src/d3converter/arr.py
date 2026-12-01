"""Minimal Sonarr/Radarr API client."""
from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)

GRABBED = 1  # history eventType "grabbed" in both Sonarr and Radarr (the API wants the number)


class CannotBlocklist(Exception):
    """No grab record to blocklist, so a re-search could fetch the same release again."""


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

    def grab_records(self, download_id: str) -> list[dict]:
        r = self.client.get("/history", params={"downloadId": download_id, "eventType": GRABBED})
        r.raise_for_status()
        return [rec for rec in r.json().get("records", [])
                if rec.get("downloadId") == download_id and rec.get("eventType") in ("grabbed", GRABBED)]

    def blocklist(self, download_id: str | None) -> int:
        """Mark the grab of this download as failed, so it is never fetched again. Returns how many
        grabs were marked. If "Redownload Failed" is on in Sonarr/Radarr, this also starts a search."""
        recs = self.grab_records(download_id) if download_id else []
        self._mark_failed(recs)
        return len(recs)

    def _mark_failed(self, recs: list[dict]) -> None:
        for rec in recs:
            self.client.post(f"/history/failed/{rec['id']}").raise_for_status()
            log.info("%s: marked history %s failed (blocklisted)", self.kind, rec["id"])

    def delete_file(self, file_id: int) -> None:
        """Delete through Sonarr/Radarr, so their recycle bin applies and they know it is gone."""
        path = "/episodefile" if self.kind == "sonarr" else "/moviefile"
        self.client.delete(f"{path}/{file_id}").raise_for_status()

    def find_item(self, path: str, map_path=lambda p: p) -> int | None:
        """The series or movie whose folder holds `path` (a path as this container sees it)."""
        r = self.client.get("/series" if self.kind == "sonarr" else "/movie")
        r.raise_for_status()
        for item in r.json():
            folder = item.get("path") or item.get("folderPath")
            if folder and path.startswith(map_path(folder).rstrip("/") + "/"):
                return item["id"]
        return None

    def fail_and_research(self, item_id: int, file_id: int, download_id: str | None,
                          episode_ids: list[int] | None = None) -> None:
        """Blocklist the release, delete the file, search again.

        Refuses (raises CannotBlocklist, leaving the file alone) unless the grab can be blocklisted
        first, otherwise the search could download the same release and loop.
        """
        recs = self.grab_records(download_id) if download_id else []
        if not recs:
            raise CannotBlocklist(f"no grab record for download {download_id!r}")
        self._mark_failed(recs)
        self.delete_file(file_id)
        if self.kind == "sonarr":
            self.command("EpisodeSearch", episodeIds=episode_ids or [])
        else:
            self.command("MoviesSearch", movieIds=[item_id])
