"""
YouTube / Multi-Platform Video Downloader Backend
Flask + yt-dlp  |  Zero-Tolerance Error Handling
"""

import os
import re
import uuid
import time
import json
import glob
import shutil
import logging
import threading
import traceback
import unicodedata
from pathlib import Path

from flask import Flask, request, jsonify, send_file, Response, send_from_directory
from flask_cors import CORS
import yt_dlp

# ──────────────────────────────────────────────────────────────
# Logging  (console + rotating file)
# ──────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(
            os.path.join(os.path.dirname(__file__), "downloader.log"),
            encoding="utf-8",
        ),
    ],
)
log = logging.getLogger("downloader")

# ──────────────────────────────────────────────────────────────
# Flask app
# ──────────────────────────────────────────────────────────────
app = Flask(__name__, static_folder="static", static_url_path="/static")
CORS(app)

BASE_DIR        = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_FOLDER = os.path.join(BASE_DIR, "downloads")
STATIC_FOLDER   = os.path.join(BASE_DIR, "static")

os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)
os.makedirs(STATIC_FOLDER,   exist_ok=True)

# Progress store  { task_id: { status, percent, speed, eta } }
progress_store: dict = {}
progress_lock  = threading.Lock()

# ──────────────────────────────────────────────────────────────
# Common browser User-Agent
# ──────────────────────────────────────────────────────────────
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)

# ──────────────────────────────────────────────────────────────
# Format map  (with single-file fallbacks when no FFmpeg)
# ──────────────────────────────────────────────────────────────
FORMAT_MAP = {
    "360p":  "bestvideo[height<=360][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=360]+bestaudio/best[height<=360]/best",
    "480p":  "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=480]+bestaudio/best[height<=480]/best",
    "720p":  "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best",
    "1080p": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
    "4k":    "bestvideo[height<=2160][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=2160]+bestaudio/best",
    "audio": "bestaudio[ext=m4a]/bestaudio/best",
    "best":  "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
}

# No-ffmpeg single-file fallbacks
FORMAT_MAP_NOFF = {
    "360p":  "best[height<=360][ext=mp4]/best[height<=360]/best",
    "480p":  "best[height<=480][ext=mp4]/best[height<=480]/best",
    "720p":  "best[height<=720][ext=mp4]/best[height<=720]/best",
    "1080p": "best[height<=1080][ext=mp4]/best[height<=1080]/best",
    "4k":    "best[ext=mp4]/best",
    "audio": "bestaudio[ext=m4a]/bestaudio/best",
    "best":  "best[ext=mp4]/best",
}

# ──────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────

def check_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def sanitize_filename(name: str) -> str:
    """Remove / replace filesystem-unsafe characters."""
    # Normalize unicode
    name = unicodedata.normalize("NFKD", name)
    # Replace path separators and control chars
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    # Collapse multiple underscores / spaces
    name = re.sub(r"[\s_]+", "_", name).strip("_.")
    return name[:180] or "video"


def find_downloaded_file(task_dir: str) -> str | None:
    """
    Robustly find the biggest file inside task_dir.
    yt-dlp can produce .mp4 / .webm / .mkv / .m4a / .mp3 etc.
    We pick the largest file (the merged output).
    """
    candidates = []
    for f in Path(task_dir).rglob("*"):
        if f.is_file() and not f.name.endswith(".part") and not f.name.endswith(".ytdl"):
            candidates.append(f)

    if not candidates:
        return None

    # Return the largest file (the merged output if ffmpeg ran)
    best = max(candidates, key=lambda p: p.stat().st_size)
    log.info("Found downloaded file: %s (%.1f MB)", best, best.stat().st_size / 1_048_576)
    return str(best)


def cleanup_task_dir(task_dir: str, delay: int = 300):
    """Delete task folder after `delay` seconds (background thread)."""
    def _do():
        time.sleep(delay)
        shutil.rmtree(task_dir, ignore_errors=True)
        log.debug("Cleaned up task dir: %s", task_dir)
    threading.Thread(target=_do, daemon=True).start()


def cleanup_old_downloads(max_age: int = 3600):
    """Delete task folders older than max_age seconds."""
    try:
        now = time.time()
        for entry in os.scandir(DOWNLOAD_FOLDER):
            if entry.is_dir() and now - entry.stat().st_mtime > max_age:
                shutil.rmtree(entry.path, ignore_errors=True)
                log.debug("Removed old task dir: %s", entry.path)
    except Exception:
        pass


def make_progress_hook(task_id: str):
    def hook(d: dict):
        try:
            status = d.get("status", "")
            with progress_lock:
                if status == "downloading":
                    raw = d.get("_percent_str", "0%").strip().replace("%", "")
                    try:
                        pct = float(raw)
                    except ValueError:
                        pct = 0.0
                    progress_store[task_id] = {
                        "status":  "downloading",
                        "percent": round(min(pct, 99.9), 1),
                        "speed":   d.get("_speed_str", "").strip() or "—",
                        "eta":     d.get("_eta_str",   "").strip() or "—",
                    }
                elif status == "finished":
                    progress_store[task_id] = {
                        "status":  "finished",
                        "percent": 100,
                        "speed":   "",
                        "eta":     "",
                    }
                elif status == "error":
                    progress_store[task_id] = {
                        "status":  "error",
                        "percent": 0,
                        "speed":   "",
                        "eta":     "",
                    }
        except Exception:
            pass
    return hook


def set_error_state(task_id: str):
    with progress_lock:
        progress_store[task_id] = {
            "status": "error", "percent": 0, "speed": "", "eta": "",
        }


# ──────────────────────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────────────────────

@app.route("/")
def home():
    return send_from_directory(BASE_DIR, "index1.html")


@app.route("/health")
def health():
    ffmpeg_ok = check_ffmpeg()
    log.info("Health check — FFmpeg: %s", ffmpeg_ok)
    return jsonify({
        "status":  "ok",
        "ffmpeg":  ffmpeg_ok,
        "version": yt_dlp.version.__version__,
    })


# ── /info ──────────────────────────────────────────────────────
@app.route("/info", methods=["POST"])
def get_info():
    data = request.get_json(silent=True) or {}
    url  = (data.get("url") or "").strip()

    if not url:
        return jsonify({"success": False, "error": "URL is required."}), 400

    log.info("Fetching info for: %s", url)

    ydl_opts = {
        "quiet":         True,
        "no_warnings":   True,
        "skip_download": True,
        "extract_flat":  False,
        "http_headers":  {"User-Agent": UA},
        # Bypass age-gate issues
        "age_limit":     99,
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

        if info is None:
            return jsonify({"success": False, "error": "No video info returned by yt-dlp."}), 400

        # Build available resolution list
        available = set()
        for f in info.get("formats", []):
            h = f.get("height")
            if h:
                if h <= 360:  available.add("360p")
                if h <= 480:  available.add("480p")
                if h <= 720:  available.add("720p")
                if h <= 1080: available.add("1080p")
                if h <= 2160: available.add("4k")
        available.add("audio")

        ordered = [r for r in ["360p", "480p", "720p", "1080p", "4k", "audio"] if r in available]

        duration_s = int(info.get("duration") or 0)
        mins, secs = divmod(duration_s, 60)

        log.info("Info ok: %s  |  formats: %s", info.get("title", ""), ordered)

        return jsonify({
            "success":    True,
            "title":      info.get("title",    "Unknown"),
            "thumbnail":  info.get("thumbnail", ""),
            "duration":   f"{mins}:{secs:02d}",
            "uploader":   info.get("uploader", "Unknown"),
            "view_count": info.get("view_count", 0),
            "like_count": info.get("like_count", 0),
            "webpage_url": info.get("webpage_url", url),
            "formats":    ordered,
        })

    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        log.warning("yt-dlp DownloadError (info): %s", msg)
        # Friendly messages for common errors
        if "sign in" in msg.lower() or "login" in msg.lower():
            msg = "This video requires a login. Age-restricted or private videos cannot be fetched."
        elif "private" in msg.lower():
            msg = "This video is private and cannot be accessed."
        elif "not available" in msg.lower():
            msg = "This video is not available in your region or has been removed."
        return jsonify({"success": False, "error": msg}), 400

    except Exception as e:
        log.error("Unexpected error in /info: %s\n%s", e, traceback.format_exc())
        return jsonify({"success": False, "error": f"Server error: {e}"}), 500


# ── /download ──────────────────────────────────────────────────
@app.route("/download", methods=["POST"])
def download():
    data       = request.get_json(silent=True) or {}
    url        = (data.get("url") or "").strip()
    resolution = (data.get("resolution") or "720p").strip().lower()
    task_id    = (data.get("task_id") or str(uuid.uuid4())).strip()

    if not url:
        return jsonify({"success": False, "error": "URL is required."}), 400

    if resolution not in FORMAT_MAP:
        resolution = "720p"

    log.info("Download request  task=%s  res=%s  url=%s", task_id, resolution, url)

    # ── Init progress
    with progress_lock:
        progress_store[task_id] = {
            "status": "starting", "percent": 0, "speed": "", "eta": "",
        }

    # ── Per-task isolated directory
    task_dir = os.path.join(DOWNLOAD_FOLDER, task_id)
    os.makedirs(task_dir, exist_ok=True)

    # ── Cleanup old tasks (background)
    threading.Thread(target=cleanup_old_downloads, daemon=True).start()

    ffmpeg_ok = check_ffmpeg()
    log.info("FFmpeg available: %s", ffmpeg_ok)

    fmt = (FORMAT_MAP if ffmpeg_ok else FORMAT_MAP_NOFF).get(resolution, "best")

    is_audio = (resolution == "audio")

    ydl_opts = {
        "format":          fmt,
        "outtmpl":         os.path.join(task_dir, "%(title).150s.%(ext)s"),
        "progress_hooks":  [make_progress_hook(task_id)],
        "quiet":           True,
        "no_warnings":     True,
        "http_headers":    {"User-Agent": UA},
        "age_limit":       99,
        "retries":         5,
        "fragment_retries":5,
        "file_access_retries": 3,
        # Prevent partial files from being left behind
        "keepvideo":       False,
    }

    if ffmpeg_ok:
        ydl_opts["merge_output_format"] = "mp4"
        if is_audio:
            ydl_opts["postprocessors"] = [{
                "key":            "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]
            # For audio the output template should end with %(ext)s
            # (yt-dlp will change ext to mp3 after postprocessing)
    else:
        # No ffmpeg — skip merge; try to get a single-container mp4
        ydl_opts.pop("merge_output_format", None)

    actual_file = None

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)

        if info is None:
            raise RuntimeError("yt-dlp returned no info after download.")

        # ── Locate the output file (most robust approach: scan the directory)
        actual_file = find_downloaded_file(task_dir)

        if not actual_file:
            # Last-resort: try prepare_filename
            try:
                candidate = ydl_opts.get("outtmpl", "").replace("%(title).150s", sanitize_filename(info.get("title", "video")))
                for ext in ("mp4", "mkv", "webm", "m4a", "mp3", "opus", "ogg"):
                    p = Path(candidate).with_suffix("." + ext)
                    if p.is_file():
                        actual_file = str(p)
                        break
            except Exception:
                pass

        if not actual_file or not os.path.isfile(actual_file):
            log.error("File not found after download in task_dir=%s", task_dir)
            set_error_state(task_id)
            return jsonify({
                "success": False,
                "error":   "Download completed but output file could not be located. Try a different resolution.",
            }), 500

        file_size = os.path.getsize(actual_file)
        log.info("Sending file: %s  (%.2f MB)", actual_file, file_size / 1_048_576)

        base = os.path.basename(actual_file)
        ext  = os.path.splitext(base)[1].lower()

        MIME = {
            ".mp4":  "video/mp4",
            ".mkv":  "video/x-matroska",
            ".webm": "video/webm",
            ".mp3":  "audio/mpeg",
            ".m4a":  "audio/mp4",
            ".opus": "audio/ogg",
            ".ogg":  "audio/ogg",
        }
        mime = MIME.get(ext, "application/octet-stream")

        response = send_file(
            actual_file,
            as_attachment=True,
            download_name=base,
            mimetype=mime,
        )

        # Schedule cleanup AFTER response is sent (5 min window)
        cleanup_task_dir(task_dir, delay=300)

        return response

    except yt_dlp.utils.DownloadError as e:
        err = str(e)
        log.warning("yt-dlp DownloadError (download): %s", err)
        set_error_state(task_id)

        # Human-readable error messages
        if "ffmpeg" in err.lower():
            err = (
                "FFmpeg is required to merge video+audio for this quality. "
                "Install FFmpeg and add it to your system PATH, then restart the server."
            )
        elif "sign in" in err.lower() or "login" in err.lower():
            err = "This video requires a login. Cannot download age-restricted or private videos."
        elif "unavailable" in err.lower() or "not available" in err.lower():
            err = "Video is unavailable. It may have been removed or is blocked in your region."
        elif "private" in err.lower():
            err = "This is a private video and cannot be downloaded."
        elif "copyright" in err.lower():
            err = "This video is blocked due to copyright restrictions."
        elif "rate" in err.lower() or "429" in err:
            err = "YouTube is rate-limiting requests. Please wait a few minutes and try again."

        shutil.rmtree(task_dir, ignore_errors=True)
        return jsonify({"success": False, "error": err}), 400

    except OSError as e:
        log.error("OS/IO error during download: %s\n%s", e, traceback.format_exc())
        set_error_state(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)
        return jsonify({"success": False, "error": f"File system error: {e}"}), 500

    except Exception as e:
        log.error("Unexpected error in /download: %s\n%s", e, traceback.format_exc())
        set_error_state(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)
        return jsonify({"success": False, "error": f"Unexpected server error: {e}"}), 500


# ── /progress/<task_id> ────────────────────────────────────────
@app.route("/progress/<task_id>")
def progress(task_id: str):
    """Server-Sent Events: stream download progress to the browser."""

    def generate():
        # Stream for up to 15 minutes (very large videos)
        max_iter = 9000   # 9000 × 0.1 s = 900 s = 15 min
        for _ in range(max_iter):
            time.sleep(0.1)
            with progress_lock:
                state = dict(progress_store.get(task_id, {}))
            yield f"data: {json.dumps(state)}\n\n"
            if state.get("status") in ("finished", "error"):
                break

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control":    "no-cache",
            "X-Accel-Buffering":"no",
            "Connection":       "keep-alive",
        },
    )


# ── Error handlers ─────────────────────────────────────────────
@app.errorhandler(404)
def not_found(e):
    return jsonify({"success": False, "error": "Endpoint not found."}), 404


@app.errorhandler(405)
def method_not_allowed(e):
    return jsonify({"success": False, "error": "Method not allowed."}), 405


@app.errorhandler(500)
def internal_error(e):
    log.error("Flask 500: %s\n%s", e, traceback.format_exc())
    return jsonify({"success": False, "error": "Internal server error. Check server logs."}), 500


# ──────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("\n" + "=" * 60)
    print("  🎬  Txyber Video Downloader Backend")
    print("  🌐  http://127.0.0.1:5000")
    ffmpeg_ok = check_ffmpeg()
    print(f"  FFmpeg : {'✅ Found' if ffmpeg_ok else '⚠️  NOT FOUND  (install for HD merging)'}")
    print(f"  yt-dlp : {yt_dlp.version.__version__}")
    print(f"  Logs   : {os.path.join(BASE_DIR, 'downloader.log')}")
    print("=" * 60 + "\n")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
