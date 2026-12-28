#!/usr/bin/env python3
"""
AI Media Studio one-command launcher.

On first run this script:
  1. Creates ./venv when missing.
  2. Installs/checks requirements.txt inside that environment.
  3. Re-launches itself using the venv Python.
  4. Starts the Flask server on 127.0.0.1.
  5. Checks for cloudflared, installs it from Cloudflare's official Debian
     package repository when missing, and starts a temporary Quick Tunnel.

Quick Tunnels are for development/testing. Anyone with the generated URL can
reach this local web application while the tunnel is running.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Bootstrap: standard library only. Do not import Flask before venv is ready.
# ---------------------------------------------------------------------------
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import venv
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
VENV_DIR = BASE_DIR / "venv"
REQUIREMENTS = BASE_DIR / "requirements.txt"
HOST = os.environ.get("AI_MEDIA_HOST", "127.0.0.1")
PORT = int(os.environ.get("AI_MEDIA_PORT", "5000"))
LOCAL_URL = f"http://{HOST}:{PORT}"
AUTO_TUNNEL = os.environ.get("AI_MEDIA_AUTO_TUNNEL", "0").strip().lower() in {
    "1", "true", "yes", "on"
}
MAX_FILE_SIZE = 100 * 1024 * 1024


def say(message: str) -> None:
    print(f"[AI Media Studio] {message}", flush=True)


def venv_python() -> Path:
    if os.name == "nt":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def bootstrap_environment() -> None:
    if not REQUIREMENTS.is_file():
        raise SystemExit(
            f"ERROR: requirements.txt not found beside app.py: {REQUIREMENTS}"
        )

    if not VENV_DIR.exists():
        say("Creating Python virtual environment: ./venv")
        venv.create(VENV_DIR, with_pip=True)

    python_exe = venv_python()
    if not python_exe.is_file():
        raise SystemExit(f"ERROR: virtual-environment Python not found: {python_exe}")

    marker = os.environ.get("AI_MEDIA_VENV_READY") == "1"
    if not marker or Path(sys.prefix).resolve() != VENV_DIR.resolve():
        say("Checking/installing requirements.txt inside venv...")
        command = [str(python_exe), "-m", "pip", "install", "-r", str(REQUIREMENTS)]
        result = subprocess.run(command, cwd=BASE_DIR)
        if result.returncode != 0:
            raise SystemExit("ERROR: pip could not install requirements.txt.")

        env = os.environ.copy()
        env["AI_MEDIA_VENV_READY"] = "1"
        say("Starting AI Media Studio from the virtual environment...")
        os.execve(str(python_exe), [str(python_exe), str(Path(__file__).resolve())], env)


bootstrap_environment()

# Flask is imported only after the venv re-exec above.
import logging
import signal
import uuid
from datetime import datetime, timezone

from flask import Flask, jsonify, request, send_file, send_from_directory
from PIL import Image, ImageEnhance, ImageFilter, ImageOps
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename
from werkzeug.serving import make_server

STATIC_DIR = BASE_DIR / "static"
UPLOAD_DIR = Path(os.environ.get("AI_MEDIA_UPLOAD_DIR", BASE_DIR / "private_uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger("ai_media_studio")

app = Flask(
    __name__,
    static_folder=str(STATIC_DIR),
    static_url_path="/static",
)
app.config["MAX_CONTENT_LENGTH"] = MAX_FILE_SIZE + 1024 * 1024
app.config["JSON_SORT_KEYS"] = False


def allowed_extension(filename: str) -> str | None:
    safe_name = secure_filename(filename or "")
    ext = Path(safe_name).suffix.lower()
    return ext if ext in ALLOWED_EXTENSIONS else None


def signature_matches(extension: str, header: bytes) -> bool:
    if extension in {".jpg", ".jpeg"}:
        return header.startswith(b"\xff\xd8\xff")
    if extension == ".png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == ".webp":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP"
    if extension == ".mp4":
        return len(header) >= 8 and header[4:8] == b"ftyp"
    if extension == ".webm":
        return header.startswith(b"\x1a\x45\xdf\xa3")
    return False


@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    return response


@app.get("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/api/health")
def health():
    return jsonify(
        ok=True,
        service="AI Media Studio",
        upload_enabled=True,
        enhancement_enabled=True,
        enhancement_type='Pillow image filters (not a trained AI model)',
    )


@app.post("/api/upload")
@app.post("/upload-files")
def upload_file():
    uploaded = request.files.get("file")
    if uploaded is None or not uploaded.filename:
        return jsonify(error="Choose a file before uploading."), 400

    extension = allowed_extension(uploaded.filename)
    if extension is None:
        return jsonify(
            error="Unsupported file type. Use JPG, PNG, WEBP, MP4, or WEBM."
        ), 415

    header = uploaded.stream.read(16)
    uploaded.stream.seek(0)
    if not signature_matches(extension, header):
        return jsonify(error="File contents do not match the selected file type."), 415

    upload_id = uuid.uuid4().hex
    # Group uploads by the server's local calendar date.
    date_folder = UPLOAD_DIR / datetime.now().astimezone().strftime("%Y-%m-%d")
    date_folder.mkdir(parents=True, exist_ok=True)
    destination = date_folder / f"{upload_id}_source{extension}"

    try:
        uploaded.save(destination)
        size = destination.stat().st_size
        if size <= 0 or size > MAX_FILE_SIZE:
            destination.unlink(missing_ok=True)
            message = "The uploaded file is empty." if size == 0 else "File exceeds 100 MiB."
            return jsonify(error=message), 400 if size == 0 else 413
    except Exception:
        destination.unlink(missing_ok=True)
        logger.exception("Upload storage failed (upload_id=%s)", upload_id)
        return jsonify(error="The server could not store this file."), 500

    logger.info(
        "Media stored: id=%s mime=%s bytes=%d",
        upload_id, ALLOWED_EXTENSIONS[extension], size
    )
    return jsonify(
        ok=True,
        upload_id=upload_id,
        status="stored",
        size_bytes=size,
        enhancement_enabled=True,
        enhancement_type='Pillow image filters (not a trained AI model)',
        message=(
            "File received and stored. AI enhancement is not connected yet; "
            "there is no enhanced download at this stage."
        ),
    ), 201


def enhance_image_file(source_path: Path, output_path: Path, profile: str) -> dict:
    """Apply real Pillow image filters; this is not a trained AI model."""
    if profile not in {"upscale", "sharpen", "denoise", "restore", "color"}:
        raise ValueError("Unsupported image enhancement profile.")
    with Image.open(source_path) as opened:
        image = ImageOps.exif_transpose(opened)
        image.load()
    if image.width * image.height > 30_000_000:
        raise ValueError("Image exceeds the 30-megapixel processing limit.")
    if profile == "upscale":
        scale = min(2.0, (36_000_000 / (image.width * image.height)) ** 0.5)
        image = image.resize(
            (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
            Image.Resampling.LANCZOS,
        )
        result = image.convert("RGB").filter(
            ImageFilter.UnsharpMask(radius=1.6, percent=125, threshold=3)
        )
    elif profile == "sharpen":
        result = image.convert("RGB").filter(
            ImageFilter.UnsharpMask(radius=2.0, percent=145, threshold=3)
        )
    elif profile == "denoise":
        result = image.convert("RGB").filter(ImageFilter.MedianFilter(size=3))
    elif profile == "restore":
        result = image.convert("RGB").filter(ImageFilter.MedianFilter(size=3))
        result = ImageEnhance.Contrast(result).enhance(1.08)
        result = ImageEnhance.Color(result).enhance(1.06)
        result = result.filter(ImageFilter.UnsharpMask(radius=1.5, percent=120, threshold=4))
    else:
        result = image.convert("RGB")
        result = ImageEnhance.Color(result).enhance(1.12)
        result = ImageEnhance.Contrast(result).enhance(1.08)
        result = ImageEnhance.Brightness(result).enhance(1.04)

    ext = source_path.suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        ext = ".jpg"
    if ext in {".jpg", ".jpeg"}:
        result.save(output_path, "JPEG", quality=94, optimize=True)
    elif ext == ".png":
        result.save(output_path, "PNG", optimize=True)
    else:
        result.save(output_path, "WEBP", quality=94, method=6)
    return {
        "width": result.width, "height": result.height,
        "format": ext.lstrip(".").upper(),
        "size_bytes": output_path.stat().st_size,
    }


@app.post("/api/enhance")
def enhance_upload():
    uploaded = request.files.get("file")
    if uploaded is None or not uploaded.filename:
        return jsonify(error="Choose an image first."), 400
    extension = allowed_extension(uploaded.filename)
    if extension not in {".jpg", ".jpeg", ".png", ".webp"}:
        return jsonify(error="Image enhancement supports JPG, PNG and WEBP only. Video enhancement is not available yet."), 415
    header = uploaded.stream.read(16)
    uploaded.stream.seek(0)
    if not signature_matches(extension, header):
        return jsonify(error="File contents do not match the selected image type."), 415
    profile = (request.form.get("profile") or "upscale").strip().lower()
    upload_id = uuid.uuid4().hex
    # Store both versions in a date-based folder, with unique filenames.
    date_folder = UPLOAD_DIR / datetime.now().astimezone().strftime("%Y-%m-%d")
    date_folder.mkdir(parents=True, exist_ok=True)
    original_path = date_folder / f"{upload_id}_original{extension}"
    enhanced_path = date_folder / f"{upload_id}_enhanced{extension}"
    try:
        uploaded.save(original_path)
        original_size = original_path.stat().st_size
        if original_size <= 0 or original_size > MAX_FILE_SIZE:
            return jsonify(error="Image is empty or exceeds the 100 MiB limit."), 413
        details = enhance_image_file(original_path, enhanced_path, profile)
    except (ValueError, OSError) as exc:
        logger.warning("Enhancement failed for %s: %s", upload_id, exc)
        return jsonify(ok=False, upload_id=upload_id, original_saved=original_path.exists(),
                       error=f"Original saved, but enhancement failed: {exc}"), 422
    except Exception:
        logger.exception("Unexpected enhancement failure (id=%s)", upload_id)
        return jsonify(ok=False, upload_id=upload_id, original_saved=original_path.exists(),
                       error="Image processing failed. Check the server log."), 500
    logger.info("Enhanced image id=%s profile=%s", upload_id, profile)
    return jsonify(
        ok=True, upload_id=upload_id, status="enhanced", profile=profile,
        original_size_bytes=original_size, enhanced=details,
        preview_url=f"/api/result/{upload_id}",
        download_url=f"/api/download/{upload_id}",
        engine="Pillow image processing", ai_model=False,
    ), 201


def private_result(upload_id: str) -> Path | None:
    if not re.fullmatch(r"[a-f0-9]{32}", upload_id or ""):
        return None

    # New layout: private_uploads/YYYY-MM-DD/<upload_id>_enhanced.ext
    # Search date folders while keeping existing API URLs unchanged.
    if UPLOAD_DIR.is_dir():
        for date_folder in sorted(UPLOAD_DIR.iterdir(), reverse=True):
            if not date_folder.is_dir() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_folder.name):
                continue
            for result in date_folder.glob(f"{upload_id}_enhanced.*"):
                if result.is_file():
                    return result

    # Backward compatibility with results created before date folders.
    legacy_folder = UPLOAD_DIR / upload_id
    legacy_results = list(legacy_folder.glob("enhanced.*")) if legacy_folder.is_dir() else []
    return legacy_results[0] if legacy_results and legacy_results[0].is_file() else None


@app.get("/api/result/<upload_id>")
def view_enhanced_result(upload_id):
    path = private_result(upload_id)
    if path is None:
        return jsonify(error="Enhanced image not found."), 404
    return send_file(path, as_attachment=False, download_name=path.name)


@app.get("/api/download/<upload_id>")
def download_enhanced_result(upload_id):
    path = private_result(upload_id)
    if path is None:
        return jsonify(error="Enhanced image not found."), 404
    return send_file(path, as_attachment=True,
                     download_name=f"ai-media-studio-{upload_id[:8]}{path.suffix}")


@app.errorhandler(RequestEntityTooLarge)
def too_large(_error):
    return jsonify(error="Upload is too large. Maximum allowed size is 100 MiB."), 413


@app.errorhandler(404)
def not_found(_error):
    if request.path.startswith("/api/") or request.path == "/upload-files":
        return jsonify(error="Endpoint not found."), 404
    return "Page not found.", 404


def find_cloudflared() -> str | None:
    candidate = shutil.which("cloudflared")
    if candidate:
        return candidate
    # Also check common manually-installed locations.
    for path in ("/usr/local/bin/cloudflared", "/usr/bin/cloudflared", "/bin/cloudflared"):
        if Path(path).is_file() and os.access(path, os.X_OK):
            return path
    return None


def install_cloudflared_debian() -> str | None:
    """Install cloudflared from Cloudflare's signed Debian package repository."""
    if not sys.platform.startswith("linux") or not Path("/etc/debian_version").exists():
        say("Automatic cloudflared installation is currently configured for Debian/Kali Linux.")
        say("Install it using Cloudflare's official guide: https://developers.cloudflare.com/tunnel/downloads/")
        return None

    sudo = [] if os.geteuid() == 0 else (["sudo"] if shutil.which("sudo") else [])
    if sudo and not shutil.which("sudo"):
        say("sudo is unavailable; cannot install cloudflared automatically.")
        return None

    key_url = "https://pkg.cloudflare.com/cloudflare-main.gpg"
    key_tmp = BASE_DIR / ".cloudflare-main.gpg"
    try:
        say("cloudflared is missing. Downloading Cloudflare's official repository signing key...")
        request_obj = urllib.request.Request(
            key_url, headers={"User-Agent": "AI-Media-Studio-setup"}
        )
        with urllib.request.urlopen(request_obj, timeout=30) as response:
            key_data = response.read(1024 * 1024)
        if not key_data:
            raise RuntimeError("Cloudflare signing key download was empty.")
        key_tmp.write_bytes(key_data)

        commands = [
            sudo + ["install", "-d", "-m", "0755", "/usr/share/keyrings"],
            sudo + [
                "install", "-m", "0644", str(key_tmp),
                "/usr/share/keyrings/cloudflare-main.gpg",
            ],
            sudo + [
                "sh", "-c",
                "printf '%s\\n' "
                "'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] "
                "https://pkg.cloudflare.com/cloudflared any main' "
                "> /etc/apt/sources.list.d/cloudflared.list",
            ],
            sudo + ["apt-get", "update"],
            sudo + ["apt-get", "install", "-y", "cloudflared"],
        ]
        for command in commands:
            say("Running: " + " ".join(command[:4]) + (" ..." if len(command) > 4 else ""))
            result = subprocess.run(command, cwd=BASE_DIR)
            if result.returncode != 0:
                say("cloudflared installation step failed.")
                return None
    except Exception as exc:
        say(f"Could not install cloudflared automatically: {exc}")
        return None
    finally:
        key_tmp.unlink(missing_ok=True)

    installed = find_cloudflared()
    if installed:
        say("cloudflared installation completed.")
    return installed


TUNNEL_STATUS_FILE = BASE_DIR / "cloudflared.status"
# Isolated config path — prevents cloudflared from reading ~/.cloudflared/config.yml
# (named-tunnel configs carry a catch-all http_status:404 that swallows quick
# tunnel traffic and produces the edge 404 symptom).
TUNNEL_ISOLATED_CONFIG = BASE_DIR / ".cloudflared-quick.yml"


def clear_tunnel_status(pid: int | None = None) -> None:
    try:
        if not TUNNEL_STATUS_FILE.is_file():
            return
        if pid is not None:
            lines = TUNNEL_STATUS_FILE.read_text().splitlines()
            if not lines or lines[0] != str(pid):
                return
        TUNNEL_STATUS_FILE.unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not clear Cloudflare status file.")


def _prepare_isolated_config() -> str:
    """Write a minimal comment-only config so cloudflared cannot pick up
    a named-tunnel config from ~/.cloudflared/config.yml."""
    try:
        TUNNEL_ISOLATED_CONFIG.write_text("# isolated quick-tunnel config\n")
    except OSError:
        logger.exception("Could not write isolated cloudflared config.")
        return "/dev/null"
    return str(TUNNEL_ISOLATED_CONFIG)


def _force_local_host_header(host: str, port: int) -> dict[str, str]:
    """cloudflared's quick tunnel forwards with a Host: <trycloudflare host>
    header. Flask's route matching doesn't care, but some WSGI setups and
    proxies do — force a local Host header on the origin request."""
    return {"http": f"http://{host}:{port}"}


def start_tunnel(cloudflared_path: str) -> subprocess.Popen | None:
    isolated_config = _prepare_isolated_config()

    command = [
        cloudflared_path,
        "--config", isolated_config,
        "--no-autoupdate",
        "tunnel",
        "--no-autoupdate",
        "--url", LOCAL_URL,
        "--protocol", "http2",
        "--hostname", "localhost",
    ]
    say("Starting Cloudflare Quick Tunnel...")
    say("Command: " + " ".join(command))
    try:
        process = subprocess.Popen(
            command,
            cwd=BASE_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        say(f"Could not start cloudflared: {exc}")
        return None

    def read_tunnel_output():
        url_pattern = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
        assert process.stdout is not None
        try:
            for line in process.stdout:
                line = line.rstrip()
                match = url_pattern.search(line)
                if match and process.poll() is None:
                    url = match.group(0)
                    try:
                        temporary = TUNNEL_STATUS_FILE.with_name(
                            TUNNEL_STATUS_FILE.name + ".tmp"
                        )
                        temporary.write_text(f"{process.pid}\n{url}\n")
                        temporary.replace(TUNNEL_STATUS_FILE)
                    except OSError:
                        logger.exception("Could not save Cloudflare tunnel status.")
                    say("PUBLIC HTTPS LINK: " + url)
                elif line:
                    if "ERR" in line or "error" in line.lower() or "INF" in line:
                        say("Cloudflare: " + line[:500])
        finally:
            clear_tunnel_status(process.pid)

    threading.Thread(target=read_tunnel_output, daemon=True).start()
    return process


def main() -> None:
    # nohup/background launch can inherit SIGINT as ignored.
    # Restore Python's normal handler so KeyboardInterrupt runs cleanup.
    signal.signal(signal.SIGINT, signal.default_int_handler)

    say("Checking local server configuration...")
    say(f"Project directory: {BASE_DIR}")
    say(f"Python environment: {VENV_DIR}")
    say(f"Local website: {LOCAL_URL}")

    server = make_server(HOST, PORT, app, threaded=True)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    say(f"Flask server is running: {LOCAL_URL}")

    tunnel_process = None
    try:
        if AUTO_TUNNEL:
            cloudflared = find_cloudflared()
            if cloudflared:
                say(f"cloudflared found: {cloudflared}")
            else:
                cloudflared = install_cloudflared_debian()

            if cloudflared:
                tunnel_process = start_tunnel(cloudflared)
                if tunnel_process is None:
                    say("Tunnel did not start. Local server remains available.")
            else:
                say("Cloudflare tunnel unavailable. Local server remains available.")
        else:
            say("Cloudflare tunnel disabled (AI_MEDIA_AUTO_TUNNEL=0).")

        say("Press Ctrl+C to stop the server and tunnel.")
        while True:
            if tunnel_process is not None and tunnel_process.poll() is not None:
                clear_tunnel_status(tunnel_process.pid)
                say("Cloudflare tunnel stopped. Local server is still running.")
                tunnel_process = None
            time.sleep(1)

    except KeyboardInterrupt:
        say("Stopping AI Media Studio...")
    finally:
        if tunnel_process is not None and tunnel_process.poll() is None:
            tunnel_process.terminate()
            try:
                tunnel_process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                tunnel_process.kill()
        if tunnel_process is not None:
            clear_tunnel_status(tunnel_process.pid)
        server.shutdown()
        server_thread.join(timeout=3)
        say("Server and tunnel stopped.")


if __name__ == "__main__":
    main()