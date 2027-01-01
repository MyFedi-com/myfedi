"""The size limit of an uploaded picture: the one number, the check every upload path makes before it stores anything,
and the limit the client APIs tell apps."""
from __future__ import annotations

from flask import current_app

MAX_IMAGE_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB


def over_image_cap(upload, cap: int = MAX_IMAGE_UPLOAD_BYTES) -> bool:
    """Whether `upload`, a form's file or any seekable stream, holds more than `cap` bytes. Ask it before the upload is
    stored or decoded. Measured from the stream, as a declared length can lie; the stream is left rewound."""
    upload.seek(0, 2)
    size = upload.tell()
    upload.seek(0)
    return size > cap


def advertised_image_cap() -> int:
    """The largest picture an app may send, for the client APIs' configuration documents: the cap, or the limit of a
    whole request where a site sets that lower."""
    return min(MAX_IMAGE_UPLOAD_BYTES, current_app.config['MAX_CONTENT_LENGTH'])
