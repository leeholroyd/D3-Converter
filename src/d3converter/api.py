"""Webhook receiver for Sonarr and Radarr."""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from .config import Settings
from .jobs import Queue
from .worker import DeleteRefused, delete_by_hand


VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".wmv"}


def create_app(q: Queue, s: Settings) -> FastAPI:
    app = FastAPI(title="D3 Converter")

    def check_token(request: Request) -> None:
        if s.webhook_token and request.query_params.get("token") != s.webhook_token:
            raise HTTPException(401, "bad token")

    @app.post("/webhook/sonarr")
    async def sonarr(request: Request):
        check_token(request)
        body = await request.json()
        if body.get("eventType") != "Download":
            return {"ignored": body.get("eventType")}
        ef = body["episodeFile"]
        path = ef.get("path") or os.path.join(body["series"]["path"], ef["relativePath"])
        added = q.add(s.map_path(path), "sonarr", {
            "item_id": body["series"]["id"],
            "file_id": ef["id"],
            "episode_ids": [e["id"] for e in body.get("episodes", [])],
            "download_id": body.get("downloadId"),
        })
        return {"queued": added}

    @app.post("/webhook/radarr")
    async def radarr(request: Request):
        check_token(request)
        body = await request.json()
        if body.get("eventType") != "Download":
            return {"ignored": body.get("eventType")}
        mf = body["movieFile"]
        path = mf.get("path") or os.path.join(body["movie"]["folderPath"], mf["relativePath"])
        added = q.add(s.map_path(path), "radarr", {
            "item_id": body["movie"]["id"],
            "file_id": mf["id"],
            "download_id": body.get("downloadId"),
        })
        return {"queued": added}

    @app.get("/", response_class=HTMLResponse)
    def ui():
        return (Path(__file__).parent / "static" / "index.html").read_text()

    @app.get("/jobs")
    @app.get("/api/jobs")
    def jobs(status: str | None = None, limit: int = 200):
        return q.recent(min(limit, 1000), status)

    @app.get("/api/stats")
    def stats():
        return {**q.stats(), "dry_run": s.dry_run}

    @app.post("/api/queue")
    async def queue_file(request: Request):
        check_token(request)
        path = (await request.json()).get("path", "").strip()
        p = Path(path)
        if not p.is_absolute() or not p.is_file() or p.suffix.lower() not in VIDEO_EXTS:
            raise HTTPException(400, "not a video file this container can see")
        return {"queued": q.add(str(p), "manual", {})}

    @app.get("/api/queue")
    def queue_list():
        """Queued jobs in the order they will be processed."""
        return q.queued()

    @app.delete("/api/queue/{job_id}")
    def queue_remove(job_id: int, request: Request):
        check_token(request)
        if not q.remove(job_id):
            raise HTTPException(409, "only queued jobs can be removed (it may have just started)")
        return {"removed": job_id}

    @app.post("/api/queue/{job_id}/move")
    def queue_move(job_id: int, request: Request, to: str = "up"):
        check_token(request)
        if to not in ("up", "down", "top", "bottom"):
            raise HTTPException(400, "to must be up, down, top or bottom")
        if not q.move(job_id, to):
            raise HTTPException(409, "only queued jobs can be moved (it may have just started)")
        return {"moved": job_id, "to": to}

    @app.post("/api/jobs/{job_id}/delete")
    def delete_file(job_id: int, request: Request):
        """Delete a Rejected / Needs review file by hand, then have Sonarr/Radarr rescan."""
        check_token(request)
        try:
            return {"deleted": job_id, "detail": delete_by_hand(q, s, job_id)}
        except DeleteRefused as e:
            raise HTTPException(409, str(e))

    @app.get("/health")
    def health():
        return {"ok": True, "dry_run": s.dry_run}

    return app
