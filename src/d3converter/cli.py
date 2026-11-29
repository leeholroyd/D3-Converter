"""Entry point: `d3converter serve | process <file> | selftest`."""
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
    p = sub.add_parser("process", help="process one file now (respects DRY_RUN)")
    p.add_argument("path")
    sub.add_parser("selftest", help="check ffmpeg and the iGPU encoder")
    args = ap.parse_args()
    s = config.load()

    if args.cmd == "serve":
        import uvicorn
        from .api import create_app
        from .jobs import Queue
        from .worker import loop
        q = Queue(s.data_dir)
        threading.Thread(target=loop, args=(q, s), daemon=True).start()
        uvicorn.run(create_app(q, s), host="0.0.0.0", port=s.raw.get("listen_port", 8585))
    elif args.cmd == "process":
        from .worker import process
        print(process(args.path, s))
    elif args.cmd == "selftest":
        cmd = ["ffmpeg", "-v", "error", "-init_hw_device", "qsv=hw:/dev/dri/renderD128", "-filter_hw_device", "hw",
               "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=24:duration=5",
               "-vf", "format=p010le,hwupload=extra_hw_frames=64", "-c:v", "hevc_qsv",
               "-profile:v", "main10", "-f", "null", "-"]
        r = subprocess.run(cmd, capture_output=True, text=True)
        print("hevc_qsv 10-bit encode:", "OK" if r.returncode == 0 else "FAILED\n" + r.stderr)
