"""Files and voice notes in WhatsApp chats.

Agents can send images, videos, audio, documents and voice notes; customers' files are shown in
the CRM. Every file is kept under MEDIA_DIR so the chat can display it. WhatsApp's own limits apply:
images JPG/PNG up to 5 MB, video MP4/3GP up to 16 MB, audio up to 16 MB, documents up to 100 MB
(other image or video formats are sent as documents). Voice notes are converted to Ogg/Opus with
ffmpeg, the format WhatsApp plays as a voice note.
"""

import mimetypes
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from app.core.config import PROJECT_ROOT, get_settings
from app.core.errors import ApiError

MB = 1024 * 1024
RULES: dict[str, tuple[set[str], int]] = {
    "image": ({"image/jpeg", "image/png"}, 5 * MB),
    "video": ({"video/mp4", "video/3gpp"}, 16 * MB),
    "audio": ({"audio/aac", "audio/mp4", "audio/mpeg", "audio/amr", "audio/ogg"}, 16 * MB),
}
MAX_DOCUMENT = 100 * MB
LABEL = {"image": "📷 Photo", "video": "🎬 Video", "audio": "🎵 Audio", "voice": "🎤 Voice note",
         "document": "📄 Document", "sticker": "Sticker"}


def media_dir() -> Path:
    p = Path(get_settings().media_dir)
    p = p if p.is_absolute() else PROJECT_ROOT / p
    p.mkdir(parents=True, exist_ok=True)
    return p


def safe_name(name: str) -> str:
    name = re.sub(r"[^\w.\- ]+", "_", Path(name or "file").name).strip(" .") or "file"
    return name[:120]


def classify(mime: str, size: int) -> str:
    """Which WhatsApp message type a file goes as (image / video / audio / document)."""
    base = (mime or "").split(";")[0].strip().lower()
    for kind, (types, limit) in RULES.items():
        if base in types and size <= limit:
            return kind
    if size > MAX_DOCUMENT:
        raise ApiError(413, "file_too_large", "This file is larger than WhatsApp's 100 MB limit.")
    return "document"


def store(data: bytes, filename: str) -> str:
    """Save a file under MEDIA_DIR; returns the stored file name."""
    ext = Path(filename).suffix.lower()[:10]
    stored = f"{uuid.uuid4().hex}{ext}"
    (media_dir() / stored).write_bytes(data)
    return stored


def to_voice_note(src: str) -> str:
    """Convert a browser recording (WebM/MP4) to Ogg/Opus mono; returns the new stored name."""
    out = f"{Path(src).stem}.ogg"
    # Clean mono Ogg/Opus at 48 kHz with no carried-over tags (browser WebM metadata can make
    # WhatsApp's media check reject the file).
    _ffmpeg(src, out, ["-map_metadata", "-1", "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k",
                       "-application", "voip"])
    (media_dir() / src).unlink(missing_ok=True)
    return out


def to_mp3(src: str) -> str:
    """Fallback for voice notes WhatsApp refuses as Ogg: MP3 always goes through (shown as audio)."""
    out = f"{Path(src).stem}.mp3"
    _ffmpeg(src, out, ["-map_metadata", "-1", "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "64k"])
    return out


def _ffmpeg(src: str, out: str, args: list[str]) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise ApiError(503, "voice_unavailable", "Voice notes need ffmpeg on the server.")
    result = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(media_dir() / src), "-vn", *args,
                             str(media_dir() / out)], capture_output=True, timeout=120, check=False)
    if result.returncode != 0:
        raise ApiError(422, "voice_convert_failed", "Could not process this recording. Please try again.")


def guess_mime(filename: str, given: str | None) -> str:
    if given and given != "application/octet-stream":
        return given.split(";")[0].strip()
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"
