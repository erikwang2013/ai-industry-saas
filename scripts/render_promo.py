#!/usr/bin/env python3
# Copyright (c) 2026 erik <erik@erik.xyz> - https://erik.xyz
# SPDX-License-Identifier: Apache-2.0
"""Deterministic HTML → MP4 renderer for the 9:16 promo (Chrome + Playwright + ffmpeg).

The HTML exposes window.__seek(t) (pure render) and window.__ready.
Usage:
  python3 scripts/render_promo.py                 # full 15s video → assets/promo/promo-9x16.mp4
  python3 scripts/render_promo.py --at 0,1.5,9.4  # keyframe PNGs → assets/promo/preview/
"""
import argparse
import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
HTML = ROOT / "assets" / "promo" / "promo-9x16.html"
DEFAULT_OUT = ROOT / "assets" / "promo" / "promo-9x16.mp4"
CHROME = "/usr/bin/google-chrome"
W, H = 1080, 1920


def open_page(pw, w=W, h=H):
    browser = pw.chromium.launch(executable_path=CHROME, args=["--no-sandbox", "--disable-gpu"])
    ctx = browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=1)
    ctx.add_init_script("window.__seekRender = true; window.__recording = true;")
    page = ctx.new_page()
    page.goto(HTML.as_uri())
    page.wait_for_function("window.__ready === true && typeof window.__seek === 'function'")
    page.evaluate("() => Promise.all([...document.images].map(i => i.decode().catch(() => {})))")
    return browser, page


def seek(page, t):
    page.evaluate("(t) => window.__seek(t)", t)
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--at", help="comma-separated timestamps for PNG previews")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--duration", type=float, default=15.0)
    ap.add_argument("--crf", type=int, default=17)
    ap.add_argument("--keep-frames", action="store_true")
    args = ap.parse_args()

    from playwright.sync_api import sync_playwright

    if args.at:
        out_dir = ROOT / "assets" / "promo" / "preview"
        out_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as pw:
            browser, page = open_page(pw)
            for raw in args.at.split(","):
                t = float(raw)
                seek(page, t)
                page.screenshot(path=str(out_dir / f"t{t:05.2f}.png"))
                print(f"  frame t={t:.2f}s")
            browser.close()
        return

    total = int(round(args.duration * args.fps))
    tmp = ROOT / "assets" / "promo" / f".frames-{__import__('os').getpid()}"
    tmp.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as pw:
            browser, page = open_page(pw)
            for f in range(total):
                seek(page, f / args.fps)
                page.screenshot(path=str(tmp / f"f{f:06d}.png"))
                if f % 90 == 0:
                    print(f"  frame {f}/{total}", flush=True)
            browser.close()
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error", "-framerate", str(args.fps),
            "-i", str(tmp / "f%06d.png"),
            "-c:v", "libx264", "-preset", "medium", "-crf", str(args.crf),
            "-pix_fmt", "yuv420p", "-r", str(args.fps), "-movflags", "+faststart",
            args.out,
        ]
        subprocess.run(cmd, check=True)
        print(f"✓ {args.out} ({pathlib.Path(args.out).stat().st_size / 1e6:.2f} MB, {total} frames)")
    finally:
        if not args.keep_frames:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
