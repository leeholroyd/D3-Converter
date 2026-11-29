"""Settings from config.yml plus environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


def _env_bool(name: str, default: bool) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    raw: dict = field(default_factory=dict)
    dry_run: bool = True
    data_dir: Path = Path("/data")
    sonarr_url: str = ""
    sonarr_key: str = ""
    radarr_url: str = ""
    radarr_key: str = ""
    webhook_token: str = ""

    def get(self, section: str, key: str, default=None):
        return self.raw.get(section, {}).get(key, default)

    def map_path(self, path: str) -> str:
        for m in self.raw.get("path_mappings") or []:
            if path.startswith(m["from"]):
                return m["to"] + path[len(m["from"]):]
        return path


def load() -> Settings:
    cfg_path = Path(os.environ.get("D3_CONFIG", "/config/config.yml"))
    raw = yaml.safe_load(cfg_path.read_text()) if cfg_path.exists() else {}
    return Settings(
        raw=raw or {},
        dry_run=_env_bool("DRY_RUN", True),
        data_dir=Path(os.environ.get("D3_DATA", "/data")),
        sonarr_url=os.environ.get("SONARR_URL", "").rstrip("/"),
        sonarr_key=os.environ.get("SONARR_API_KEY", ""),
        radarr_url=os.environ.get("RADARR_URL", "").rstrip("/"),
        radarr_key=os.environ.get("RADARR_API_KEY", ""),
        webhook_token=os.environ.get("WEBHOOK_TOKEN", ""),
    )
