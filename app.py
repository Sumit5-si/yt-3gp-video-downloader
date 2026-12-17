import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import imageio_ffmpeg
import yt_dlp

BASE_DIR = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8080"))

JOBS_LOCK = threading.Lock()
JOBS = {}


def get_cookie_file() -> str | None:
    candidates = [
        os.environ.get("YT_COOKIES_FILE", "").strip(),
        "/etc/secrets/cookies.txt",
        str(BASE_DIR / "cookies.txt"),
    ]
    for path in candidates:
        src = Path(path) if path else None
        if src and src.is_file():
            if not path.startswith("/etc/secrets/") and os.access(src, os.W_OK):
                return str(src)
            writable = Path(tempfile.gettempdir()) / "yt3gp_cookies.txt"
            with JOBS_LOCK:
                if not writable.exists() or src.stat().st_mtime > writable.stat().st_mtime:
                    shutil.copyfile(src, writable)
            return str(writable)
    return None


def build_ydl_opts(**extra) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "retries": 5,
        "fragment_retries": 5,
        "socket_timeout": 20,
        "extractor_args": {"youtube": {"player_client": ["android", "tv", "web"]}},
    }
    cookie_file = get_cookie_file()
    if cookie_file:
        opts["cookiefile"] = cookie_file
    opts.update(extra)
    return {k: v for k, v in opts.items() if v is not None}


def get_ffmpeg_exe() -> str:
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip()
    return cleaned or "video"


def ascii_filename(name: str) -> str:
    ascii_only = name.encode("ascii", "ignore").decode("ascii")
    ascii_only = re.sub(r'[\\/:*?"<>|\r\n]+', "_", ascii_only).strip()
    return ascii_only or "video"


def build_content_disposition(filename: str) -> str:
    ascii_name = ascii_filename(filename).replace('"', "")
    utf8_name = urllib.parse.quote(filename, safe="")
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}'


def format_duration(seconds) -> str:
    if not seconds:
        return "-"
    seconds = int(seconds)
    mins, secs = divmod(seconds, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


PRESETS = {
    "3gp_240": {
        "label": "3GP (240p)",
        "description": "Mobile 3GP • 240p • MPEG-4 + AAC",
        "ext": "3gp",
        "mime": "video/3gpp",
        "yt_format": "bestvideo[height<=240]+bestaudio/best[height<=240]/best",
        "scale": "320:-2",
        "v_bitrate": "220k",
        "a_bitrate": "48k",
        "fps": "24",
    },
    "3gp_144": {
        "label": "3GP (144p)",
        "description": "Ultra-light 3GP • 144p • MPEG-4 + AAC",
        "ext": "3gp",
        "mime": "video/3gpp",
        "yt_format": "bestvideo[height<=144]+bestaudio/best[height<=144]/worst",
        "vcodec": "mpeg4",
        "vf": "scale=176:-2",
        "v_bitrate": "110k",
        "acodec": "aac",
        "ar": "22050",
        "a_bitrate": "32k",
        "fps": "15",
    },
    "3gp_moto_a10v": {
        "label": "3GP (Moto A10V • H.263)",
        "description": "Feature Phone 3GP • 176×144 • H.263 + AMR-NB (Use if 144p fails)",
        "ext": "3gp",
        "mime": "video/3gpp",
        "yt_format": "bestvideo[height<=144]+bestaudio/best[height<=144]/worst",
        "vcodec": "h263",
        "vf": "scale=176:144:force_original_aspect_ratio=decrease,pad=176:144:(ow-iw)/2:(oh-ih)/2",
        "v_bitrate": "96k",
        "acodec": "libopencore_amrnb",
        "ar": "8000",
        "a_bitrate": "12.2k",
        "fps": "15",
    },
    "mp4_360": {
        "label": "MP4 (360p)",
        "description": "Standard MP4 • 360p • Video + Audio",
        "ext": "mp4",
        "mime": "video/mp4",
        "yt_format": "best[ext=mp4][height<=360]/bestvideo[height<=360]+bestaudio/best",
    },
    "mp4_720": {
        "label": "MP4 (720p HD)",
        "description": "HD MP4 • Up to 720p • Video + Audio",
        "ext": "mp4",
        "mime": "video/mp4",
        "yt_format": "best[ext=mp4][height<=720]/bestvideo[height<=720]+bestaudio/best",
    },
    "m4a_audio": {
        "label": "M4A (Audio Only)",
        "description": "Audio only • AAC / M4A",
        "ext": "m4a",
        "mime": "audio/mp4",
        "yt_format": "bestaudio[ext=m4a]/bestaudio/best",
    },
}


def update_job(job_id: str, **fields):
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(fields)


def cleanup_old_jobs():
    now = time.time()
    to_delete = []
    with JOBS_LOCK:
        for jid, job in JOBS.items():
            if job.get("status") in ("ready", "error") and now - job.get("created_at", now) > 1800:
                to_delete.append((jid, job.get("tmpdir")))
        for jid, _ in to_delete:
            JOBS.pop(jid, None)
    for _, tmpdir in to_delete:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def convert_media_file(source_file: Path, title: str, preset: dict, out_dir: Path, ffmpeg_exe: str, job_id: str = None, progress_msg: str = None) -> Path:
    """Convert a downloaded source file according to the selected preset."""
    final_file = source_file
    if preset["ext"] == "3gp":
        if job_id:
            update_job(job_id, status="converting", message=progress_msg or "Converting video to 3GP...")
        final_file = out_dir / f"{title}.3gp"
        vf_filter = preset.get("vf") or f"scale={preset['scale']}"
        cmd = [
            ffmpeg_exe,
            "-y",
            "-i", str(source_file),
            "-f", "3gp",
            "-vcodec", preset.get("vcodec", "mpeg4"),
            "-vf", vf_filter,
            "-r", preset["fps"],
            "-b:v", preset["v_bitrate"],
            "-acodec", preset.get("acodec", "aac"),
            "-ar", preset.get("ar", "22050"),
            "-ac", "1",
            "-b:a", preset["a_bitrate"],
            "-movflags", "+faststart",
            str(final_file),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0 or not final_file.exists():
            raise RuntimeError(f"FFmpeg 3GP conversion failed: {proc.stderr[-500:]}")
    elif preset["ext"] == "m4a" and source_file.suffix.lower() != ".m4a":
        if job_id:
            update_job(job_id, status="converting", message=progress_msg or "Extracting M4A audio...")
        final_file = out_dir / f"{title}.m4a"
        cmd = [
            ffmpeg_exe,
            "-y",
            "-i", str(source_file),
            "-vn",
            "-acodec", "aac",
            "-b:a", "128k",
            str(final_file),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0 or not final_file.exists():
            raise RuntimeError(f"FFmpeg audio conversion failed: {proc.stderr[-500:]}")
    return final_file


def prepare_media_file(url: str, fmt_key: str, job_id: str = None):
    preset = PRESETS[fmt_key]
    ffmpeg_exe = get_ffmpeg_exe()
    tmpdir = tempfile.mkdtemp(prefix="yt3gp_")
    tmp_path = Path(tmpdir)

    def progress_hook(d):
        if not job_id:
            return
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            pct = int(min(99, (downloaded / total) * 100)) if total > 0 else 0
            speed = d.get("_speed_str", "").strip()
            msg = f"Downloading video... {pct}%" + (f" ({speed})" if speed else "")
            update_job(job_id, status="downloading", progress=max(5, int(pct * 0.7)), message=msg)
        elif status == "finished":
            update_job(job_id, status="processing", progress=75, message="Download complete, processing...")

    try:
        out_template = str(tmp_path / "source.%(ext)s")
        ydl_opts = build_ydl_opts(
            noplaylist=True,
            format=preset["yt_format"],
            outtmpl=out_template,
            ffmpeg_location=ffmpeg_exe,
            progress_hooks=[progress_hook],
            merge_output_format="mp4" if preset["ext"] in ("3gp", "mp4") else None,
        )

        if job_id:
            update_job(job_id, status="downloading", progress=5, message="Starting download from YouTube...")

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

        title = sanitize_filename(info.get("title", "video"))
        downloaded_files = [p for p in tmp_path.iterdir() if p.is_file()]
        if not downloaded_files:
            raise RuntimeError("yt-dlp did not produce an output file.")

        source_file = downloaded_files[0]
        if job_id and preset["ext"] in ("3gp", "m4a"):
            update_job(job_id, progress=82)
        final_file = convert_media_file(source_file, title, preset, tmp_path, ffmpeg_exe, job_id=job_id)

        download_name = f"{title}.{preset['ext']}"
        mime_type = preset.get("mime") or mimetypes.guess_type(download_name)[0] or "application/octet-stream"

        if job_id:
            update_job(
                job_id,
                status="ready",
                progress=100,
                message="Ready! Starting download...",
                file_path=str(final_file),
                download_name=download_name,
                mime_type=mime_type,
                tmpdir=tmpdir,
                created_at=time.time(),
            )

        return tmpdir, final_file, download_name, mime_type
    except Exception as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        if job_id:
            update_job(job_id, status="error", progress=0, message=str(exc), error=str(exc))
            return None
        raise


def resolve_playlist_entry_url(entry: dict) -> str:
    raw_url = (entry.get("webpage_url") or entry.get("url") or "").strip()
    if raw_url.startswith("http://") or raw_url.startswith("https://"):
        return raw_url
    vid = (entry.get("id") or raw_url).strip()
    return f"https://www.youtube.com/watch?v={vid}" if vid else ""


TRANSIENT_NET_MARKERS = (
    "getaddrinfo failed",
    "failed to resolve",
    "transporterror",
    "timed out",
    "timeout",
    "connection",
    "temporary failure",
    "remotedisconnected",
    "incompleteread",
)


def is_transient_network_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in TRANSIENT_NET_MARKERS)


def download_with_retries(ydl_opts: dict, url: str, max_attempts: int = 3, job_id: str = None, item_label: str = ""):
    opts = {
        "retries": 5,
        "fragment_retries": 5,
        "socket_timeout": 20,
        **ydl_opts,
    }
    last_exc = None
    for attempt in range(1, max_attempts + 1):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=True)
        except Exception as exc:
            last_exc = exc
            if attempt >= max_attempts or not is_transient_network_error(exc):
                raise
            wait_sec = attempt * 3
            if job_id:
                update_job(
                    job_id,
                    status="downloading",
                    message=f"{item_label}Network/DNS error, retrying in {wait_sec}s ({attempt}/{max_attempts})...",
                )
            time.sleep(wait_sec)
    raise last_exc


def prepare_playlist_file(url: str, fmt_key: str, job_id: str = None):
    preset = PRESETS[fmt_key]
    ffmpeg_exe = get_ffmpeg_exe()
    tmpdir = tempfile.mkdtemp(prefix="yt3gp_pl_")
    tmp_path = Path(tmpdir)

    try:
        if job_id:
            update_job(job_id, status="downloading", progress=3, message="Loading playlist items...")

        flat_opts = build_ydl_opts(
            extract_flat=True,
            skip_download=True,
            noplaylist=False,
        )
        with yt_dlp.YoutubeDL(flat_opts) as ydl:
            pl_info = ydl.extract_info(url, download=False)

        entries = [e for e in (pl_info.get("entries") or []) if e]
        if not entries:
            raise RuntimeError("No downloadable videos found in this playlist.")

        playlist_title = sanitize_filename(pl_info.get("title") or "youtube_playlist")
        zip_path = tmp_path / f"{playlist_title}_{fmt_key}.zip"
        total = len(entries)
        converted_count = 0
        failed_count = 0
        network_failed_count = 0

        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
            for idx, entry in enumerate(entries, start=1):
                entry_url = resolve_playlist_entry_url(entry)
                if not entry_url:
                    failed_count += 1
                    continue

                base_pct = int(((idx - 1) / total) * 90)
                if job_id:
                    update_job(
                        job_id,
                        status="downloading",
                        progress=max(5, base_pct),
                        message=f"Video {idx}/{total}: Downloading...",
                    )

                item_dir = tmp_path / f"item_{idx}"
                item_dir.mkdir(parents=True, exist_ok=True)
                try:
                    ydl_opts = build_ydl_opts(
                        noplaylist=True,
                        format=preset["yt_format"],
                        outtmpl=str(item_dir / "source.%(ext)s"),
                        ffmpeg_location=ffmpeg_exe,
                        merge_output_format="mp4" if preset["ext"] in ("3gp", "mp4") else None,
                    )

                    info = download_with_retries(
                        ydl_opts,
                        entry_url,
                        max_attempts=3,
                        job_id=job_id,
                        item_label=f"Video {idx}/{total}: ",
                    )

                    downloaded_files = [p for p in item_dir.iterdir() if p.is_file()]
                    if not downloaded_files:
                        failed_count += 1
                        continue

                    title = sanitize_filename(info.get("title") or entry.get("title") or f"video_{idx}")
                    if job_id:
                        update_job(job_id, progress=min(95, base_pct + int(45 / total)))
                    final_file = convert_media_file(
                        downloaded_files[0],
                        title,
                        preset,
                        item_dir,
                        ffmpeg_exe,
                        job_id=job_id,
                        progress_msg=f"Video {idx}/{total}: Converting to {preset['ext'].upper()}...",
                    )
                    arcname = f"{idx:02d} - {title}.{preset['ext']}"
                    zf.write(final_file, arcname=arcname)
                    converted_count += 1
                except Exception as exc:
                    failed_count += 1
                    if is_transient_network_error(exc):
                        network_failed_count += 1
                finally:
                    shutil.rmtree(item_dir, ignore_errors=True)
                    if idx < total:
                        time.sleep(0.5)

        if converted_count == 0:
            raise RuntimeError("Could not download any videos from this playlist.")

        download_name = f"{playlist_title}_{fmt_key}.zip"
        summary = f"Ready! {converted_count}/{total} videos packaged into ZIP."
        if failed_count:
            if network_failed_count:
                summary += f" ({failed_count} failed, {network_failed_count} due to internet/DNS drop)"
            else:
                summary += f" ({failed_count} unavailable skipped)"

        if job_id:
            update_job(
                job_id,
                status="ready",
                progress=100,
                message=summary,
                file_path=str(zip_path),
                download_name=download_name,
                mime_type="application/zip",
                tmpdir=tmpdir,
                created_at=time.time(),
            )

        return tmpdir, zip_path, download_name, "application/zip"
    except Exception as exc:
        shutil.rmtree(tmpdir, ignore_errors=True)
        if job_id:
            update_job(job_id, status="error", progress=0, message=str(exc), error=str(exc))
            return None
        raise


class DownloaderHandler(BaseHTTPRequestHandler):
    server_version = "YT3GPDownloader/1.1"

    def log_message(self, fmt, *args):
        print(f"[{self.client_address[0]}] {fmt % args}")

    def send_json(self, status_code: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def stream_file_response(self, file_path: Path, download_name: str, mime_type: str):
        file_size = file_path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", mime_type)
        self.send_header("Content-Disposition", build_content_disposition(download_name))
        self.send_header("Content-Length", str(file_size))
        self.end_headers()

        with file_path.open("rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        query = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/":
            self.serve_index()
            return

        if parsed.path == "/api/info":
            url = (query.get("url") or [""])[0].strip()
            mode = (query.get("mode") or ["video"])[0].strip()
            self.handle_info(url, mode)
            return

        if parsed.path == "/api/prepare":
            url = (query.get("url") or [""])[0].strip()
            fmt_key = (query.get("format") or ["3gp_240"])[0].strip()
            mode = (query.get("mode") or ["video"])[0].strip()
            self.handle_prepare(url, fmt_key, mode)
            return

        if parsed.path.startswith("/api/status/"):
            job_id = parsed.path[len("/api/status/"):].strip("/")
            self.handle_status(job_id)
            return

        if parsed.path.startswith("/api/file/"):
            job_id = parsed.path[len("/api/file/"):].strip("/")
            self.handle_file(job_id)
            return

        if parsed.path == "/download":
            url = (query.get("url") or [""])[0].strip()
            fmt_key = (query.get("format") or ["3gp_240"])[0].strip()
            self.handle_direct_download(url, fmt_key)
            return

        self.send_json(404, {"error": "Not found"})

    def serve_index(self):
        index_path = BASE_DIR / "index.html"
        content = index_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def handle_info(self, url: str, mode: str = "video"):
        if not url:
            self.send_json(400, {"error": "Please provide a YouTube URL."})
            return
        if mode not in ("video", "playlist"):
            self.send_json(400, {"error": f"Unsupported mode '{mode}'."})
            return

        is_playlist = mode == "playlist"
        ydl_opts = build_ydl_opts(
            noplaylist=not is_playlist,
            extract_flat=is_playlist,
            skip_download=True,
        )
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:
            self.send_json(400, {"error": f"Failed to fetch info: {exc}"})
            return

        if is_playlist:
            entries = [e for e in (info.get("entries") or []) if e]
            if not entries:
                self.send_json(400, {"error": "This URL is not a valid YouTube playlist (or has no videos). Try 'Single Video' mode instead."})
                return
            thumbnails = info.get("thumbnails") or []
            thumb = thumbnails[-1].get("url", "") if thumbnails else ""
            if not thumb:
                first_thumbs = entries[0].get("thumbnails") or []
                thumb = first_thumbs[-1].get("url", "") if first_thumbs else ""
            title = info.get("title", "YouTube Playlist")
            uploader = info.get("uploader") or info.get("channel") or "Playlist"
            duration = f"{len(entries)} videos"
        else:
            thumb = info.get("thumbnail", "")
            title = info.get("title", "YouTube Video")
            uploader = info.get("uploader", "")
            duration = format_duration(info.get("duration"))

        options = []
        encoded_url = urllib.parse.quote(url, safe="")
        for key, preset in PRESETS.items():
            options.append({
                "key": key,
                "label": preset["label"],
                "description": preset["description"],
                "ext": "zip" if is_playlist else preset["ext"],
                "downloadUrl": "" if is_playlist else f"/download?url={encoded_url}&format={key}",
            })

        self.send_json(200, {
            "mode": mode,
            "id": info.get("id", ""),
            "title": title,
            "uploader": uploader,
            "duration": duration,
            "thumbnail": thumb,
            "options": options,
        })

    def handle_prepare(self, url: str, fmt_key: str, mode: str = "video"):
        if not url:
            self.send_json(400, {"error": "Missing 'url' parameter."})
            return
        if fmt_key not in PRESETS:
            self.send_json(400, {"error": f"Unsupported format '{fmt_key}'."})
            return
        if mode not in ("video", "playlist"):
            self.send_json(400, {"error": f"Unsupported mode '{mode}'."})
            return

        cleanup_old_jobs()
        job_id = uuid.uuid4().hex
        with JOBS_LOCK:
            JOBS[job_id] = {
                "status": "queued",
                "progress": 2,
                "message": "Preparing playlist download..." if mode == "playlist" else "Preparing download...",
                "error": None,
                "created_at": time.time(),
            }

        target_fn = prepare_playlist_file if mode == "playlist" else prepare_media_file
        t = threading.Thread(target=target_fn, args=(url, fmt_key, job_id), daemon=True)
        t.start()
        self.send_json(200, {"jobId": job_id})

    def handle_status(self, job_id: str):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job:
                self.send_json(404, {"error": "Job not found."})
                return
            payload = {
                "status": job["status"],
                "progress": job["progress"],
                "message": job["message"],
                "error": job.get("error"),
                "fileUrl": f"/api/file/{job_id}" if job["status"] == "ready" else None,
            }
        self.send_json(200, payload)

    def handle_file(self, job_id: str):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if not job or job.get("status") != "ready":
                self.send_json(404, {"error": "File not ready or expired."})
                return
            file_path = Path(job["file_path"])
            download_name = job["download_name"]
            mime_type = job["mime_type"]
            tmpdir = job.get("tmpdir")

        if not file_path.exists():
            self.send_json(404, {"error": "File no longer exists."})
            return

        try:
            self.stream_file_response(file_path, download_name, mime_type)
        finally:
            with JOBS_LOCK:
                JOBS.pop(job_id, None)
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)

    def handle_direct_download(self, url: str, fmt_key: str):
        if not url:
            self.send_json(400, {"error": "Missing 'url' parameter."})
            return
        if fmt_key not in PRESETS:
            self.send_json(400, {"error": f"Unsupported format '{fmt_key}'."})
            return

        tmpdir = None
        try:
            tmpdir, final_file, download_name, mime_type = prepare_media_file(url, fmt_key)
            self.stream_file_response(final_file, download_name, mime_type)
        except Exception as exc:
            try:
                self.send_json(500, {"error": str(exc)})
            except Exception:
                pass
        finally:
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)


def main():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), DownloaderHandler)
    print(f"YouTube to 3GP Downloader running at http://0.0.0.0:{PORT}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
