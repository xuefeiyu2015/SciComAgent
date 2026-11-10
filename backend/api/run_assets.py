"""A run's generated images, kept in Supabase Storage as well as on disk.

`api.assets` renders images to `outputs/images/<session_id>/` (unchanged).
After a run finishes, `upload_images` copies each one to
`images/<owner_id>/<session_id>/<file>`, so they survive a redeploy. Serving
prefers the local file and falls back to a short-lived signed URL.
"""

from __future__ import annotations

import logging
import mimetypes
from pathlib import Path
from typing import Literal

from api.paths import is_safe_session_id
from api.schema import AgentOutput
from api.store import StoreUnavailable, get_store

_log = logging.getLogger(__name__)

BUCKET = "images"
SIGNED_URL_TTL_S = 300


def _object_path(owner_id: str, session_id: str, file: str) -> str:
    return f"{owner_id}/{session_id}/{file}"


def upload_images(session_id: str, owner_id: str, out: AgentOutput) -> None:
    """Copy each image of `out` to Storage. Failures are logged, never raised."""
    from api import assets  # local: assets owns the on-disk layout

    for image in out.images:
        if not image.path:
            continue
        local = assets._REPO_ROOT / image.path
        try:
            data = local.read_bytes()
        except OSError as err:
            _log.warning("image %s of %s is not on disk (%s)", image.path, session_id, err)
            continue
        content_type = mimetypes.guess_type(local.name)[0] or "application/octet-stream"
        try:
            get_store().put_object(BUCKET, _object_path(owner_id, session_id, local.name), data, content_type)
        except StoreUnavailable as err:
            _log.warning("image %s of %s could not be stored (%s)", local.name, session_id, err)


def image_location(
    images_dir: Path, session_id: str, file: str, owner_id: str
) -> tuple[Literal["file", "url"], str] | None:
    """Where to serve an image from: the local file, a signed URL, or nowhere."""
    if not is_safe_session_id(session_id) or not file or "/" in file or "\\" in file or file.startswith("."):
        return None
    local = images_dir / session_id / file
    if local.is_file():
        return "file", str(local)
    try:  # signing a missing object fails, so this doubles as the existence check
        return "url", get_store().signed_url(BUCKET, _object_path(owner_id, session_id, file), SIGNED_URL_TTL_S)
    except StoreUnavailable:
        return None


__all__ = ["BUCKET", "image_location", "upload_images"]
