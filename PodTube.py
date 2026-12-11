import os
import re
import sys
import json
import time
import shutil
import threading
import subprocess
import urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

PORT = int(os.environ.get("PORT", 8000))
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "podtube_cache")
os.makedirs(CACHE_DIR, exist_ok=True)

jobs = {}
jobs_lock = threading.Lock()

def has_ffmpeg():
    return shutil.which("ffmpeg") is not None

def extract_video_id(text):
    if not text:
        return None
    text = text.strip()
    if re.match(r"^[a-zA-Z0-9_-]{11}$", text):
        return text
    patterns = [
        r"(?:v=|/v/|embed/|youtu\.be/|/shorts/|/watch/)([a-zA-Z0-9_-]{11})",
    ]
    for p in patterns:
        m = re.search(p, text)
        if m:
            return m.group(1)
    return None

def search_youtube(query, max_results=8):
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--remote-components", "ejs:github",
        f"ytsearch{max_results}:{query}"
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
        if res.returncode != 0 or not res.stdout.strip():
            return []
        data = json.loads(res.stdout)
        entries = data.get("entries", [])
        results = []
        for e in entries:
            vid = e.get("id")
            title = e.get("title") or "Untitled Video"
            uploader = e.get("uploader") or e.get("channel") or "YouTube"
            dur = e.get("duration")
            dur_str = ""
            if isinstance(dur, (int, float)):
                m, s = divmod(int(dur), 60)
                h, m = divmod(m, 60)
                dur_str = f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
            if vid and len(vid) == 11:
                results.append({
                    "id": vid,
                    "title": title,
                    "uploader": uploader,
                    "duration": dur_str
                })
        return results
    except Exception as ex:
        print(f"[PodTube] Search error: {ex}", flush=True)
        return []

def process_video_worker(vid):
    final_mp4 = os.path.join(CACHE_DIR, f"{vid}.mp4")
    raw_mp4 = os.path.join(CACHE_DIR, f"{vid}_raw.mp4")
    info_json = os.path.join(CACHE_DIR, f"{vid}.json")

    if os.path.exists(final_mp4) and os.path.getsize(final_mp4) > 10000:
        with jobs_lock:
            jobs[vid]["status"] = "ready"
        return

    try:
        with jobs_lock:
            jobs[vid]["status"] = "downloading"
            jobs[vid]["message"] = "Fetching video info & stream from YouTube..."

        url = f"https://www.youtube.com/watch?v={vid}"
        info_cmd = [
            sys.executable, "-m", "yt_dlp",
            "--dump-single-json",
            "--no-playlist",
            "--no-warnings",
            "--remote-components", "ejs:github",
            url
        ]
        info_res = subprocess.run(info_cmd, capture_output=True, text=True, timeout=30)
        if info_res.returncode == 0 and info_res.stdout.strip():
            try:
                meta = json.loads(info_res.stdout)
                title = meta.get("title") or vid
                uploader = meta.get("uploader") or meta.get("channel") or "YouTube"
                with open(info_json, "w", encoding="utf-8") as f:
                    json.dump({"title": title, "uploader": uploader}, f)
                with jobs_lock:
                    jobs[vid]["title"] = title
                    jobs[vid]["uploader"] = uploader
            except Exception:
                pass

        if os.path.exists(raw_mp4):
            os.remove(raw_mp4)

        dl_cmd = [
            sys.executable, "-m", "yt_dlp",
            "-f", "bestvideo[height<=480]+bestaudio/best[height<=480]/best",
            "--merge-output-format", "mp4",
            "--no-playlist",
            "--remote-components", "ejs:github",
            "-o", raw_mp4,
            url
        ]
        print(f"[PodTube] Downloading {vid}...", flush=True)
        dl_res = subprocess.run(dl_cmd, capture_output=True, text=True, timeout=180)
        if dl_res.returncode != 0 or not os.path.exists(raw_mp4):
            err_lines = [line.strip() for line in (dl_res.stderr or "").splitlines() if "ERROR:" in line]
            err_msg = err_lines[-1] if err_lines else "YouTube blocked or could not download this video."
            with jobs_lock:
                jobs[vid]["status"] = "error"
                jobs[vid]["message"] = err_msg
            print(f"[PodTube] Download failed for {vid}: {err_msg}", flush=True)
            return

        if has_ffmpeg():
            with jobs_lock:
                jobs[vid]["status"] = "converting"
                jobs[vid]["message"] = "Converting to iPod Touch H.264 Baseline MP4..."
            print(f"[PodTube] Converting {vid} with FFmpeg...", flush=True)
            ff_cmd = [
                "ffmpeg", "-y",
                "-i", raw_mp4,
                "-c:v", "libx264",
                "-profile:v", "baseline",
                "-level", "3.0",
                "-pix_fmt", "yuv420p",
                "-vf", "scale=480:-2",
                "-r", "30",
                "-b:v", "500k",
                "-c:a", "aac",
                "-ar", "44100",
                "-ac", "2",
                "-b:a", "128k",
                "-movflags", "+faststart",
                final_mp4
            ]
            ff_res = subprocess.run(ff_cmd, capture_output=True, text=True, timeout=240)
            if os.path.exists(raw_mp4):
                os.remove(raw_mp4)
            if ff_res.returncode != 0 or not os.path.exists(final_mp4):
                with jobs_lock:
                    jobs[vid]["status"] = "error"
                    jobs[vid]["message"] = "FFmpeg failed to convert video."
                return
        else:
            os.replace(raw_mp4, final_mp4)

        with jobs_lock:
            jobs[vid]["status"] = "ready"
            jobs[vid]["message"] = "Ready to play!"
        print(f"[PodTube] Ready: {vid}", flush=True)

    except Exception as ex:
        with jobs_lock:
            jobs[vid]["status"] = "error"
            jobs[vid]["message"] = str(ex)
        print(f"[PodTube] Exception for {vid}: {ex}", flush=True)

def html_escape(s):
    return (str(s)
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;"))

def render_page(title, body, refresh_sec=None):
    refresh_tag = f'<meta http-equiv="refresh" content="{refresh_sec}">' if refresh_sec else ""
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<title>{html_escape(title)}</title>
{refresh_tag}
<style>
body {{ font-family: Helvetica, Arial, sans-serif; background: #141414; color: #fff; margin: 0; padding: 0; }}
.header {{ background: #cc181e; padding: 12px; text-align: center; font-weight: bold; font-size: 20px; }}
.header a {{ color: #fff; text-decoration: none; }}
.container {{ padding: 12px; max-width: 480px; margin: 0 auto; }}
.card {{ background: #222; border-radius: 8px; padding: 12px; margin-bottom: 12px; border: 1px solid #333; }}
input[type="text"] {{ width: 92%; padding: 10px; font-size: 16px; border-radius: 5px; border: 1px solid #555; background: #111; color: #fff; margin-bottom: 8px; }}
.btn {{ display: inline-block; background: #cc181e; color: #fff; padding: 10px 16px; font-size: 16px; font-weight: bold; border: none; border-radius: 5px; text-decoration: none; cursor: pointer; }}
.btn-green {{ background: #28a745; display: block; text-align: center; font-size: 18px; padding: 14px; margin-top: 10px; }}
.btn-gray {{ background: #444; }}
.item {{ border-bottom: 1px solid #333; padding: 10px 0; }}
.item:last-child {{ border-bottom: none; }}
.item-title {{ font-size: 15px; font-weight: bold; color: #fff; text-decoration: none; display: block; margin-bottom: 4px; }}
.item-meta {{ font-size: 12px; color: #aaa; }}
</style>
</head>
<body>
<div class="header"><a href="/">PodTube</a></div>
<div class="container">
{body}
</div>
</body>
</html>"""

class PodTubeHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        print(f"[PodTube] {self.address_string()} - {format % args}", flush=True)

    def send_html(self, html_str, code=200):
        data = html_str.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "":
            body = """
            <div class="card">
              <div style="font-weight:bold; margin-bottom:6px;">Play by Video ID or Link</div>
              <form action="/watch" method="get">
                <input type="text" name="v" placeholder="e.g. jNQXAC9IVRw or YouTube URL">
                <input type="submit" class="btn" value="Play Video">
              </form>
            </div>
            <div class="card">
              <div style="font-weight:bold; margin-bottom:6px;">Search YouTube</div>
              <form action="/search" method="get">
                <input type="text" name="q" placeholder="Search videos...">
                <input type="submit" class="btn" value="Search">
              </form>
            </div>
            <div class="card">
              <div style="font-weight:bold; margin-bottom:6px;">Quick Test Video</div>
              <a class="item-title" href="/watch?v=jNQXAC9IVRw">Me at the zoo (jNQXAC9IVRw)</a>
              <div class="item-meta">First YouTube video (2005)</div>
            </div>
            """
            self.send_html(render_page("PodTube", body))
            return

        if path == "/search":
            q = qs.get("q", [""])[0].strip()
            if not q:
                self.send_html(render_page("PodTube Search", '<div class="card">Enter a search term.<br><br><a class="btn btn-gray" href="/">Back</a></div>'))
                return
            vid_direct = extract_video_id(q)
            if vid_direct:
                self.send_response(302)
                self.send_header("Location", f"/watch?v={vid_direct}")
                self.end_headers()
                return
            results = search_youtube(q)
            if not results:
                body = f'<div class="card">No results found for "{html_escape(q)}".<br><br><a class="btn btn-gray" href="/">Back</a></div>'
                self.send_html(render_page("Search Results", body))
                return
            items_html = ""
            for r in results:
                items_html += f"""
                <div class="item">
                  <a class="item-title" href="/watch?v={r['id']}">{html_escape(r['title'])}</a>
                  <div class="item-meta">{html_escape(r['uploader'])} {('• ' + r['duration']) if r['duration'] else ''}</div>
                </div>
                """
            body = f'<div class="card"><div style="font-weight:bold;margin-bottom:8px;">Results for "{html_escape(q)}"</div>{items_html}</div><a class="btn btn-gray" href="/">Home</a>'
            self.send_html(render_page(f"Search: {q}", body))
            return

        if path.startswith("/watch"):
            raw_v = qs.get("v", [""])[0]
            if not raw_v and len(path) > 7:
                raw_v = path.split("/watch/", 1)[-1]
            vid = extract_video_id(raw_v)
            if not vid:
                self.send_html(render_page("Invalid ID", '<div class="card">Invalid YouTube Video ID or link.<br><br><a class="btn btn-gray" href="/">Back</a></div>'))
                return

            retry = qs.get("retry", ["0"])[0] == "1"
            final_mp4 = os.path.join(CACHE_DIR, f"{vid}.mp4")
            info_json = os.path.join(CACHE_DIR, f"{vid}.json")

            if os.path.exists(final_mp4) and os.path.getsize(final_mp4) > 10000 and not retry:
                title = vid
                uploader = "YouTube"
                if os.path.exists(info_json):
                    try:
                        with open(info_json, "r", encoding="utf-8") as f:
                            meta = json.load(f)
                            title = meta.get("title", vid)
                            uploader = meta.get("uploader", "YouTube")
                    except Exception:
                        pass
                body = f"""
                <div class="card">
                  <div style="font-size:18px;font-weight:bold;margin-bottom:4px;">{html_escape(title)}</div>
                  <div class="item-meta" style="margin-bottom:10px;">{html_escape(uploader)} • ID: {vid}</div>
                  <a class="btn btn-green" href="/video/{vid}.mp4">&#9654; Play Fullscreen Video</a>
                  <div style="margin-top:12px;">
                    <video src="/video/{vid}.mp4" controls width="100%" style="background:#000;"></video>
                  </div>
                </div>
                <a class="btn btn-gray" href="/">Back to Home</a>
                """
                self.send_html(render_page(title, body))
                return

            start_worker = False
            with jobs_lock:
                job = jobs.get(vid)
                if job is None or retry:
                    jobs[vid] = {
                        "status": "downloading",
                        "message": "Starting download & conversion...",
                        "title": vid,
                        "uploader": "YouTube"
                    }
                    start_worker = True
                job = dict(jobs[vid])

            if start_worker:
                t = threading.Thread(target=process_video_worker, args=(vid,), daemon=True)
                t.start()

            if job["status"] == "error":
                body = f"""
                <div class="card">
                  <div style="font-size:17px;font-weight:bold;color:#ff6b6b;margin-bottom:8px;">Could Not Load Video</div>
                  <div style="font-size:14px;margin-bottom:12px;">{html_escape(job['message'])}</div>
                  <a class="btn" href="/watch?v={vid}&retry=1">Try Again</a>
                  <a class="btn btn-gray" href="/" style="margin-left:8px;">Home</a>
                </div>
                """
                self.send_html(render_page("Error - PodTube", body))
                return

            body = f"""
            <div class="card">
              <div style="font-size:17px;font-weight:bold;margin-bottom:6px;">Preparing Video...</div>
              <div style="font-size:14px;color:#ccc;margin-bottom:8px;">{html_escape(job['message'])}</div>
              <div class="item-meta">Video ID: {vid} • Page refreshes automatically every 3 seconds.</div>
            </div>
            <a class="btn btn-gray" href="/">Cancel</a>
            """
            self.send_html(render_page("Preparing Video...", body, refresh_sec=3))
            return

        if path.startswith("/video/") or path.startswith("/stream/"):
            name = path.split("/")[-1]
            vid = name.replace(".mp4", "")
            vid = extract_video_id(vid)
            final_mp4 = os.path.join(CACHE_DIR, f"{vid}.mp4") if vid else ""
            if not vid or not os.path.exists(final_mp4):
                self.send_html(render_page("Not Found", '<div class="card">Video file not ready yet.</div>'), code=404)
                return

            file_size = os.path.getsize(final_mp4)
            range_header = self.headers.get("Range")
            if range_header:
                m = re.match(r"bytes=(\d+)-(\d*)", range_header)
                if m:
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else file_size - 1
                    end = min(end, file_size - 1)
                    length = end - start + 1
                    self.send_response(206)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    self.send_header("Content-Length", str(length))
                    self.end_headers()
                    with open(final_mp4, "rb") as f:
                        f.seek(start)
                        remaining = length
                        while remaining > 0:
                            chunk = f.read(min(65536, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                    return

            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(file_size))
            self.end_headers()
            with open(final_mp4, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return

        self.send_html(render_page("404 Not Found", '<div class="card">Page not found.<br><br><a class="btn btn-gray" href="/">Home</a></div>'), code=404)

if __name__ == "__main__":
    print("========================================", flush=True)
    print(f"PodTube Cloud Server Running on Port {PORT}!", flush=True)
    print(f"FFmpeg Baseline Converter: {'READY' if has_ffmpeg() else 'NOT FOUND'}", flush=True)
    print("========================================", flush=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), PodTubeHandler)
    server.serve_forever()
