"""Entry point: `d3converter serve | queue <file>... | process <file> | selftest`."""
from __future__ import annotations

import argparse
import logging
import subprocess
import threading

from . import config


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="d3converter")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run webhook server and worker")
    qp = sub.add_parser("queue", help="add files to the queue (shows in the web UI)")
    qp.add_argument("paths", nargs="+")
    p = sub.add_parser("process", help="process one file now in this shell, not recorded in the UI (respects DRY_RUN)")
    p.add_argument("path")
    sub.add_parser("selftest", help="check ffmpeg and the iGPU encoder")
    args = ap.parse_args()
    s = config.load()

    if args.cmd == "serve":
        import uvicorn
        from .api import create_app
        from .jobs import Queue
        from .worker import loop
        q = Queue(s.data_dir, recover=True)
        threading.Thread(target=loop, args=(q, s), daemon=True).start()
        uvicorn.run(create_app(q, s), host="0.0.0.0", port=s.raw.get("listen_port", 8585))
    elif args.cmd == "queue":
        from pathlib import Path
        from .jobs import Queue
        q = Queue(s.data_dir)
        for path in args.paths:
            if not Path(path).is_file():
                print(f"not found: {path}")
                continue
            print(("queued: " if q.add(path, "manual", {}) else "already queued: ") + path)
    elif args.cmd == "process":
        from .worker import process
        print(process(args.path, s))
    elif args.cmd == "selftest":
        selftest()


def selftest() -> None:
    """Check the three iGPU paths the pipeline uses: 10-bit encode, full-GPU transcode, GPU decode."""
    import tempfile
    from .encode import DEVICE
    hw = ["-init_hw_device", f"qsv=hw:{DEVICE}", "-filter_hw_device", "hw"]
    hwdec = hw + ["-hwaccel", "qsv", "-hwaccel_device", "hw", "-hwaccel_output_format", "qsv"]
    with tempfile.TemporaryDirectory() as tmp:
        h264, hevc = f"{tmp}/t.h264.mkv", f"{tmp}/t.hevc.mkv"
        checks = [
            ("hevc_qsv 10-bit encode", ["ffmpeg", "-v", "error", "-y", *hw, "-f", "lavfi",
             "-i", "testsrc2=size=1920x1080:rate=24:duration=5", "-vf", "format=p010le,hwupload=extra_hw_frames=64",
             "-c:v", "hevc_qsv", "-profile:v", "main10", "-f", "null", "-"]),
            ("make H.264 test clip", ["ffmpeg", "-v", "error", "-y", *hw, "-f", "lavfi",
             "-i", "testsrc2=size=1920x1080:rate=24:duration=5", "-vf", "format=nv12,hwupload=extra_hw_frames=64",
             "-c:v", "h264_qsv", h264]),
            ("full-GPU H.264 -> HEVC 10-bit", ["ffmpeg", "-v", "error", "-y", *hwdec, "-c:v", "h264_qsv",
             "-i", h264, "-vf", "vpp_qsv=format=p010", "-c:v", "hevc_qsv", "-profile:v", "main10", hevc]),
            ("GPU HEVC 10-bit decode (verify)", ["ffmpeg", "-v", "error", *hwdec, "-c:v", "hevc_qsv",
             "-i", hevc, "-f", "null", "-"]),
        ]
        for name, cmd in checks:
            r = subprocess.run(cmd, capture_output=True, text=True)
            print(f"{name}:", "OK" if r.returncode == 0 else "FAILED\n" + r.stderr)
