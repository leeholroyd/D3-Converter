FROM python:3.12-slim-bookworm

# jellyfin-ffmpeg ships a recent ffmpeg with QSV/VAAPI and Intel drivers built in.
RUN apt-get update && apt-get install -y --no-install-recommends curl gnupg ca-certificates \
 && curl -fsSL https://repo.jellyfin.org/jellyfin_team.gpg.key | gpg --dearmor -o /usr/share/keyrings/jellyfin.gpg \
 && echo "deb [signed-by=/usr/share/keyrings/jellyfin.gpg] https://repo.jellyfin.org/debian bookworm main" > /etc/apt/sources.list.d/jellyfin.list \
 && sed -i 's/Components: main/Components: main non-free non-free-firmware/' /etc/apt/sources.list.d/debian.sources \
 && apt-get update && apt-get install -y --no-install-recommends \
      jellyfin-ffmpeg7 intel-media-va-driver-non-free vainfo \
 && rm -rf /var/lib/apt/lists/*

ENV PATH="/usr/lib/jellyfin-ffmpeg:${PATH}" \
    LIBVA_DRIVER_NAME=iHD \
    HF_HOME=/data/models \
    D3_CONFIG=/config/config.yml \
    D3_DATA=/data

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .

COPY docker/entrypoint.sh /entrypoint.sh

EXPOSE 8585
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8585/health')" || exit 1
ENTRYPOINT ["/entrypoint.sh"]
CMD ["d3converter", "serve"]
