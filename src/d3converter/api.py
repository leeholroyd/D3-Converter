"""Webhook receiver for Sonarr and Radarr."""
from __future__ import annotations

import os

from fastapi import FastAPI, HTTPException, Request

from .config import Settings
from .jobs import Queue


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

    @app.get("/jobs")
    def jobs():
        return q.recent()

    @app.get("/health")
    def health():
        return {"ok": True, "dry_run": s.dry_run}

    return app
