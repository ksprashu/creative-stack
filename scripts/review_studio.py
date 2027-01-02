#!/usr/bin/env python3
# Copyright 2026 Creative Stack Contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Local Interactive Editorial Review Studio for video, audio, artwork, and scripts.

Serves a zero-dependency web review panel bound strictly to `--project`:
  - Video player with frame-accurate stepping (`<-` / `->`) and spatial canvas
    annotations (boxes, arrows, pins in normalized 0-1000 coordinates)
  - Audio waveform canvas with drag-to-select `[start_s, end_s]` time ranges
  - Artwork & keyframe image viewer with spatial markup
  - Inline script / `.srt` caption editor
  - Saves `review_feedback.json` straight into `--project` for `/produce`

    python3 scripts/review_studio.py --project out/my-reel --port 8765
    python3 scripts/review_studio.py --project out/my-reel --open
"""

import argparse
import http.server
import json
import mimetypes
import os
import re
import secrets
import socket
import socketserver
import sys
import urllib.parse
import webbrowser
from pathlib import Path

REPO_ROOT = Path(os.environ.get("CREATIVE_STACK_ROOT",
                                Path(__file__).resolve().parent.parent))
TEMPLATE = REPO_ROOT / "templates/review/index.html"

VIDEO_EXTS = {".mp4", ".mov", ".webm", ".m4v", ".mkv"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".opus"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif"}
TEXT_EXTS = {".srt", ".vtt", ".md", ".txt"}


def _probe_video_fps(path):
    """Return constant frame rate (float) via ffprobe, or None if unavailable/VFR."""
    import shutil
    import subprocess
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import hostenv  # noqa: PLC0415
    ffprobe = hostenv.ffmpeg_bin("ffprobe") or shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate,r_frame_rate",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=5, check=False,
        )
        lines = [ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()]
        if not lines:
            return None

        def _parse_rate(raw):
            if "/" in raw:
                num, den = raw.split("/", 1)
                d = float(den)
                return float(num) / d if d > 0 else None
            return float(raw)

        rates = [r for r in (_parse_rate(ln) for ln in lines) if r and 1.0 <= r <= 240.0]
        if not rates:
            return None
        # If avg_frame_rate and r_frame_rate diverge significantly, treat as VFR (None).
        if len(rates) >= 2 and abs(rates[0] - rates[1]) / max(rates[0], rates[1]) > 0.05:
            return None
        return round(rates[0], 4)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def discover_project(project_dir):
    """Scan `project_dir` and return categorized relative asset paths + metadata."""
    root = Path(project_dir).resolve()
    videos, audios, images, texts = [], [], [], []
    video_fps = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if any(part.startswith(".") for part in p.relative_to(root).parts):
            continue
        ext = p.suffix.lower()
        if ext in VIDEO_EXTS:
            videos.append(rel)
            fps = _probe_video_fps(p)
            if fps is not None:
                video_fps[rel] = fps
        elif ext in AUDIO_EXTS:
            audios.append(rel)
        elif ext in IMAGE_EXTS:
            images.append(rel)
        elif ext in TEXT_EXTS:
            texts.append(rel)

    def _read_json(name):
        # Same path jail as media reads: a symlinked metadata file must not
        # expose JSON from outside the project.
        f = safe_resolve(root, name)
        if f is not None and f.is_file():
            try:
                return json.loads(f.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                return None
        return None

    return {
        "project": root.name,
        "videos": videos,
        "video_fps": video_fps,
        "audios": audios,
        "images": images,
        "texts": texts,
        "charter": _read_json("charter.json"),
        "storyboard": _read_json("storyboard.json"),
        "feedback": _read_json("review_feedback.json") or {
            "version": 1,
            "project": root.name,
            "annotations": [],
            "script_edits": [],
        },
    }


def safe_resolve(root, rel_path):
    """Resolve `rel_path` strictly inside `root`, refusing traversal/symlinks outside."""
    root = Path(root).resolve()
    target = (root / rel_path.lstrip("/")).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


MAX_FEEDBACK_BYTES = 5 * 1024 * 1024
MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS | IMAGE_EXTS


def reviewable_media(root, rel_path):
    """The visible, in-project media files that discovery lists; else None."""
    target = safe_resolve(root, rel_path)
    if target is None or not target.is_file() or target.suffix.lower() not in MEDIA_EXTS:
        return None
    if any(part.startswith(".") for part in target.relative_to(Path(root).resolve()).parts):
        return None
    return target


def is_reviewable_text(root, rel_path):
    """True for the visible, in-project text files that discovery lists."""
    target = safe_resolve(root, rel_path)
    if target is None or not target.is_file() or target.suffix.lower() not in TEXT_EXTS:
        return None
    rel = target.relative_to(Path(root).resolve())
    if any(part.startswith(".") for part in rel.parts):
        return None
    return target


LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def is_loopback_host(host):
    """True only for local loopback addresses safe for unauthenticated review."""
    return str(host).strip().lower().strip("[]") in LOOPBACK_HOSTS


def host_header(name, port):
    """`name:port` as a browser sends it in Host (IPv6 literals bracketed)."""
    if ":" in name and not name.startswith("["):
        name = f"[{name}]"
    return f"{name}:{port}"


def browse_host(host):
    """The address to print and open."""
    return host


def allowed_host_headers(host, port, extra=()):
    names = {"localhost", "127.0.0.1", "::1"}
    if is_loopback_host(host):
        names.add(host)
    names.update(extra)
    return {host_header(n, port) for n in names}


def make_handler(project_dir, host="127.0.0.1", port=8765, token=None, extra_hosts=()):
    root = Path(project_dir).resolve()
    token = token or secrets.token_urlsafe(32)
    # Checked on every request, GET included, so a DNS-rebinding page
    # (another name that resolves to this machine) can't read the project.
    allowed_hosts = allowed_host_headers(host, port, extra_hosts)
    allowed_origins = {f"http://{h}" for h in allowed_hosts}

    class ReviewHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # keep terminal clean

        def _send_json(self, payload, status=200):
            body = json.dumps(payload, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _serve_file(self, path):
            if not path or not path.is_file():
                self.send_error(404, "File not found")
                return
            size = path.stat().st_size
            ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            sandbox = path.suffix.lower() == ".svg"
            rng = self.headers.get("Range")
            if rng:
                m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
                if m and (m.group(1) or m.group(2)):
                    if m.group(1):
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else size - 1
                    else:  # suffix range: the last N bytes
                        start = max(0, size - int(m.group(2)))
                        end = size - 1
                    end = min(end, size - 1)
                    if not start <= end < size:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if start <= end < size:
                        length = end - start + 1
                        self.send_response(206)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                        self.send_header("Content-Length", str(length))
                        if sandbox:
                            self.send_header("Content-Security-Policy", "sandbox")
                        self.end_headers()
                        with path.open("rb") as fh:
                            fh.seek(start)
                            remaining = length
                            while remaining > 0:
                                chunk = fh.read(min(65536, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                        return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(size))
            if sandbox:
                # An SVG opened directly must not run script in the Studio origin.
                self.send_header("Content-Security-Policy", "sandbox")
            self.end_headers()
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

        def _host_ok(self):
            if self.headers.get("Host") in allowed_hosts:
                return True
            self.send_error(421, "Unknown Host")
            return False

        def do_GET(self):
            if not self._host_ok():
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path in ("/", "/index.html"):
                if not TEMPLATE.is_file():
                    self.send_error(500, f"Missing review template: {TEMPLATE}")
                    return
                # The per-session token is only readable by same-origin pages,
                # so a page on another site cannot forge a feedback save.
                body = TEMPLATE.read_text(encoding="utf-8").replace(
                    "__REVIEW_TOKEN__", token).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/project":
                self._send_json(discover_project(root))
                return
            if path == "/api/text":
                qs = urllib.parse.parse_qs(parsed.query)
                rel = (qs.get("path") or [""])[0]
                target = is_reviewable_text(root, rel)
                if not target:
                    self._send_json({"error": "not found"}, status=404)
                    return
                self._send_json({"path": rel, "content": target.read_text(encoding="utf-8", errors="replace")})
                return
            if path.startswith("/media/"):
                rel = urllib.parse.unquote(path[len("/media/"):])
                try:
                    self._serve_file(reviewable_media(root, rel))
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the browser dropped a range request while scrubbing
                return
            self.send_error(404)

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != "/api/feedback":
                self.send_error(404)
                return
            # CSRF and DNS-rebinding guard: the request must come from this
            # server's own page, carry the session token, and be JSON.
            origin = self.headers.get("Origin")
            if (self.headers.get("Host") not in allowed_hosts
                    or (origin is not None and origin not in allowed_origins)
                    or not secrets.compare_digest(self.headers.get("X-Review-Token", ""), token)
                    or not (self.headers.get("Content-Type", "").split(";")[0].strip()
                            == "application/json")):
                self._send_json({"ok": False, "error": "forbidden"}, status=403)
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                length = -1
            if length < 0 or length > MAX_FEEDBACK_BYTES:
                self._send_json({"ok": False, "error": "bad Content-Length"}, status=400)
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
                return
            anns = payload.get("annotations", []) if isinstance(payload, dict) else None
            edits = payload.get("script_edits", []) if isinstance(payload, dict) else None
            if (not isinstance(payload, dict)
                    or not isinstance(anns, list)
                    or not isinstance(edits, list)
                    or any(not isinstance(a, dict) for a in anns)
                    or any(not isinstance(e, dict)
                           or not isinstance(e.get("path"), str)
                           or not isinstance(e.get("updated_content"), str)
                           for e in edits)):
                self._send_json({"ok": False, "error": "feedback must contain object annotations and "
                                 "script_edits with string 'path' and 'updated_content'"}, status=400)
                return
            payload.setdefault("version", 1)
            payload["project"] = root.name
            out = root / "review_feedback.json"
            if out.is_symlink():
                self._send_json({"ok": False, "error": "review_feedback.json is a symlink"}, status=409)
                return
            # Write beside it and swap in, so a save never follows a link out
            # of the project or leaves a half-written file.
            tmp = root / f".review_feedback.{secrets.token_hex(4)}.tmp"
            tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, out)
            self._send_json({"ok": True, "path": str(out),
                             "count": len(payload.get("annotations") or [])})

    return ReviewHandler


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", "-p", required=True, help="project directory to review")
    ap.add_argument("--host", default="127.0.0.1",
                    help="loopback bind address (127.0.0.1, localhost, or ::1)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="open browser automatically")
    args = ap.parse_args()

    if not is_loopback_host(args.host):
        sys.exit(
            f"❌ Review Studio is loopback-only (got --host {args.host!r}); binding to a LAN or "
            "wildcard address would expose project media and scripts without authentication. "
            "Use 127.0.0.1 or ::1 (and SSH port-forwarding such as "
            f"`ssh -L {args.port}:127.0.0.1:{args.port} <host>` for remote access)."
        )

    project_dir = Path(args.project).expanduser().resolve()
    if not project_dir.is_dir():
        sys.exit(f"❌ project directory not found: {project_dir}")

    info = discover_project(project_dir)
    handler = make_handler(project_dir, args.host, args.port)

    class Server(socketserver.ThreadingTCPServer):
        # Threaded, so a long media stream can't block saves or other requests.
        allow_reuse_address = True
        daemon_threads = True
        address_family = socket.AF_INET6 if ":" in args.host else socket.AF_INET

    with Server((args.host, args.port), handler) as httpd:
        url = f"http://{host_header(browse_host(args.host), args.port)}"
        print("=" * 64)
        print(" 🎬 CREATIVE STACK — Editorial Review Studio")
        print(f"    Project : {project_dir}")
        print(f"    Assets  : {len(info['videos'])} video, {len(info['audios'])} audio, "
              f"{len(info['images'])} artwork, {len(info['texts'])} text")
        print(f"    URL     : {url}")
        print("    Save writes review_feedback.json straight into the project.")
        print("    Press Ctrl-C to stop.")
        print("=" * 64, flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n✓ Review Studio stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
