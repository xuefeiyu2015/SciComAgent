"""Uploaded PDFs: kept on this server for the run, and in Storage for later.

The pipeline reads a PDF from a local path. On Railway that disk is wiped on
every redeploy, so each upload is also stored at `uploads/<user_id>/<name>` in
Supabase Storage, and `ensure_local` puts it back before a redraft reads it.
"""

from __future__ import annotations

import logging
from pathlib import Path

from api.identity import User
from api.store import StoreUnavailable, get_store

_log = logging.getLogger(__name__)

BUCKET = "uploads"

# Where uploads live on this server. The ONLY folder a `pdf` source may point
# into (see `owned_upload`), so a caller cannot name another file on the disk.
UPLOAD_DIR = Path(__file__).resolve().parent.parent / "outputs" / "uploads"


def store_upload(user: User, upload_dir: Path, name: str, data: bytes) -> Path:
    """Write the PDF locally and to Storage. Returns the local path.

    Raises:
        StoreUnavailable: Storage refused it; the local copy is removed so a
            run cannot start from a file that will not survive a redeploy.
    """
    upload_dir.mkdir(parents=True, exist_ok=True)
    path = upload_dir / name
    path.write_bytes(data)
    try:
        get_store().put_object(BUCKET, f"{user.id}/{path.name}", data, "application/pdf")
    except StoreUnavailable:
        path.unlink(missing_ok=True)
        raise
    return path


def owned_upload(source: str, user: User) -> None:
    """Refuse a local pdf `source` that is not one of `user`'s own uploads.

    A URL is fine (it is fetched). A local path must sit directly in
    UPLOAD_DIR and be a file this user uploaded (it is in their Storage
    folder) — otherwise a caller could make the server read, or restore into,
    any path on its disk.

    Raises:
        ValueError: the path is not the caller's upload.
    """
    if source.startswith(("http://", "https://")):
        return
    path = Path(source)
    try:
        inside = path.resolve().parent == UPLOAD_DIR.resolve()
    except OSError:
        inside = False
    if not inside or not path.name or path.name.startswith("."):
        raise ValueError("that PDF is not one of your uploads — upload it again")
    try:
        get_store().signed_url(BUCKET, f"{user.id}/{path.name}", 60)
    except StoreUnavailable as err:
        raise ValueError("that PDF is not one of your uploads — upload it again") from err


def ensure_local(source: str, user_id: str) -> str:
    """`source` as a local path that exists, downloading it back if needed.

    Returns `source` unchanged when the file is already there, or when Storage
    has no copy either — the pipeline then reports the missing file itself.
    """
    path = Path(source)
    if path.exists():
        return source
    try:
        data = get_store().get_object(BUCKET, f"{user_id}/{path.name}")
    except StoreUnavailable as err:
        _log.warning("upload %s is not on disk and Storage is unreachable (%s)", path.name, err)
        return source
    if data is None:
        return source
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return source


__all__ = ["BUCKET", "ensure_local", "store_upload"]
