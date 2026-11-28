"""Attachment storage: files live under DATA_DIR/attachments/<yyyy>/<random>, never under their own name."""

import hashlib
import mimetypes
import re
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from .config import get_settings
from .models import Attachment

# Shown inline (images only; SVG is never inline because it can carry script)
INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/heic"}
BLOCKED_EXT = {".exe", ".msi", ".bat", ".cmd", ".com", ".scr", ".ps1", ".vbs", ".jar", ".app", ".dll"}


def safe_name(name: str) -> str:
    name = Path(name or "file").name
    name = re.sub(r"[^\w.\- ()+,@]", "_", name).strip(" .") or "file"
    return name[-180:]


async def save_uploads(db: Session, files: list[UploadFile] | None, *, uploader_id: int | None,
                       ticket_id: int | None = None, comment_id: int | None = None,
                       article_id: int | None = None, task_id: int | None = None,
                       internal: bool = False) -> list[Attachment]:
    s = get_settings()
    real = [f for f in (files or []) if f is not None and f.filename]
    if len(real) > s.max_files_per_post:
        raise HTTPException(400, f"At most {s.max_files_per_post} files at once.")
    limit = s.max_upload_mb * 1024 * 1024
    out: list[Attachment] = []
    sub = s.attachments_dir / datetime.now().strftime("%Y")
    sub.mkdir(parents=True, exist_ok=True)
    for f in real:
        name = safe_name(f.filename)
        if Path(name).suffix.lower() in BLOCKED_EXT:
            raise HTTPException(400, f"{name}: program files can't be attached. Zip it first if you must.")
        stored = f"{sub.name}/{secrets.token_hex(16)}"
        dest = s.attachments_dir / stored
        h = hashlib.sha256()
        size = 0
        with open(dest, "wb") as fh:
            while chunk := await f.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    raise HTTPException(400, f"{name} is larger than {s.max_upload_mb} MB.")
                h.update(chunk)
                fh.write(chunk)
        if size == 0:
            dest.unlink(missing_ok=True)
            continue
        ctype = (f.content_type or "").split(";")[0].strip().lower() or \
            (mimetypes.guess_type(name)[0] or "application/octet-stream")
        a = Attachment(filename=name, stored=stored, size=size, content_type=ctype[:120], sha256=h.hexdigest(),
                       uploaded_by_id=uploader_id, ticket_id=ticket_id, comment_id=comment_id,
                       article_id=article_id, task_id=task_id, internal=internal)
        db.add(a)
        out.append(a)
    return out


def serve(a: Attachment, download: bool = False) -> FileResponse:
    path = get_settings().attachments_dir / a.stored
    if not path.is_file():
        raise HTTPException(404, "That file is missing from storage.")
    inline = (not download) and a.content_type in INLINE_TYPES
    media = a.content_type if inline else "application/octet-stream"
    resp = FileResponse(path, media_type=media, filename=a.filename,
                        content_disposition_type="inline" if inline else "attachment")
    resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"
