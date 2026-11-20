"""Page image handling and cell crops.

The original scan and the OCR CSV describe one task: the crop shown to the
human and the PNG shipped to the reviewer must always come from the same
decoded pixels.  PNG files are therefore re-encoded into a canonical form on
upload (metadata dropped, palette/16-bit images normalised), and every saved
transcription records a hash of the exact crop pixels it was entered against.

Crop rectangles are rounded to whole pixel edges by :func:`pricing.layout.
pixel_rect`; this module only cuts rectangles it is given.
"""

from __future__ import annotations

import hashlib
import io
import threading
from collections import OrderedDict

from PIL import Image, ImageFile

ImageFile.LOAD_TRUNCATED_IMAGES = False

# Guard against decompression bombs while still allowing large newspaper
# scans (60 megapixels is roughly a 7750x7750 page).
MAX_PIXELS = 60_000_000

SUPPORTED_MODES = ("RGB", "RGBA")


class ImageError(ValueError):
    """The uploaded file is not a usable PNG page image."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = list(details or [])


def _is_png(raw):
    return len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n"


def _has_alpha(image):
    return image.mode in ("RGBA", "LA", "PA") or (
        image.mode == "P" and "transparency" in image.info
    )


def _pixels(image):
    return image.tobytes()


def canonicalise(raw):
    """Decode an uploaded PNG and re-encode it into canonical PNG bytes.

    Returns (data, width, height, mode, pixel_sha).  The pixel hash covers
    the decoded RGB(A) buffer, so the same page saved twice with different
    PNG metadata hashes alike.
    """
    if not raw:
        raise ImageError("图片文件为空")
    if not _is_png(raw):
        raise ImageError("页图必须是 PNG 文件", ["请先把图片另存为 PNG 再上传"])
    try:
        image = Image.open(io.BytesIO(raw))
        image.load()
    except Exception as error:  # Pillow raises a wide range of errors
        raise ImageError("PNG 无法解码", [str(error)]) from None

    if image.width * image.height > MAX_PIXELS:
        raise ImageError("图片像素过多", [f"上限 {MAX_PIXELS // 1_000_000} 百万像素"])
    if image.width < 1 or image.height < 1:
        raise ImageError("图片尺寸无效")

    if image.mode not in SUPPORTED_MODES:
        # Palettes, greyscale, CMYK, 16-bit: convert to plain RGB/RGBA so the
        # pixel buffer is comparable across re-uploads of the same page.
        image = image.convert("RGBA" if _has_alpha(image) else "RGB")

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=False)
    return (buffer.getvalue(), image.width, image.height, image.mode,
            hashlib.sha256(_pixels(image)).hexdigest())


def load(data):
    """Decode stored canonical PNG bytes into an Image."""
    handle = Image.open(io.BytesIO(data))
    handle.load()
    return handle


def crop(image, rect):
    """Cut (left, top, right, bottom) pixel rectangle out of an image."""
    left, top, right, bottom = rect
    return image.crop((left, top, right, bottom))


def crop_png(image, rect):
    buffer = io.BytesIO()
    crop(image, rect).save(buffer, format="PNG")
    return buffer.getvalue()


def crop_sha(image, rect):
    return hashlib.sha256(_pixels(crop(image, rect))).hexdigest()


# ---------------------------------------------------------------------------
# Small decoded-image / crop-hash caches
# ---------------------------------------------------------------------------
# Re-reading a multi-megabyte PNG on every JSON state request is wasteful.
# Cache entries are keyed by the whole-image pixel hash, so a replaced image
# with different pixels can never reuse a stale entry.  Crop hashes are keyed
# by (image hash, rectangle) and therefore survive line edits that leave a
# crop unchanged.

_IMAGE_CACHE = OrderedDict()
_HASH_CACHE = OrderedDict()
_LOCK = threading.Lock()
IMAGE_CACHE_SIZE = 3
HASH_CACHE_SIZE = 4096


def cached_image(token, loader):
    """Return a decoded image, caching by the image's pixel hash.

    ``loader`` is a callable returning bytes (the stored PNG), so the decode
    only happens on a cache miss.
    """
    token = token or ""
    with _LOCK:
        if token in _IMAGE_CACHE:
            _IMAGE_CACHE.move_to_end(token)
            return _IMAGE_CACHE[token]
    image = load(loader())
    with _LOCK:
        _IMAGE_CACHE[token] = image
        _IMAGE_CACHE.move_to_end(token)
        while len(_IMAGE_CACHE) > IMAGE_CACHE_SIZE:
            _IMAGE_CACHE.popitem(last=False)
    return image


def cached_crop_sha(token, image, rect):
    key = (token or "", tuple(rect))
    with _LOCK:
        if key in _HASH_CACHE:
            _HASH_CACHE.move_to_end(key)
            return _HASH_CACHE[key]
    digest = crop_sha(image, rect)
    with _LOCK:
        _HASH_CACHE[key] = digest
        _HASH_CACHE.move_to_end(key)
        while len(_HASH_CACHE) > HASH_CACHE_SIZE:
            _HASH_CACHE.popitem(last=False)
    return digest


def summary(row):
    if row is None:
        return None
    return {
        "filename": row["filename"],
        "width": row["width"],
        "height": row["height"],
        "mode": row["mode"],
        "pixel_sha": row["pixel_sha"],
    }


def clear_caches():
    """Drop cached images (used by tests to avoid cross-test leakage)."""
    with _LOCK:
        _IMAGE_CACHE.clear()
        _HASH_CACHE.clear()
