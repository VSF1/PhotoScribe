#!/usr/bin/env python3
"""
PhotoScribe - AI-Powered Photo Metadata Generator
Uses local Ollama models (Gemma 3) to analyse photographs and generate
title, caption, and keywords, then writes them directly to IPTC/XMP metadata.

Requires: Python 3.10+, PySide6, Pillow, requests, rawpy, exiftool (system)
"""

import sys
import os
import re
import copy
import json
import base64
import threading
from contextlib import contextmanager
import time
import traceback
import subprocess
import shutil
from pathlib import Path
from io import BytesIO
from dataclasses import dataclass, field
from typing import Optional
from datetime import datetime as _datetime, timezone, timedelta
import bisect

import requests
from PIL import Image, ImageOps

# RAW support (optional but recommended)
try:
    import rawpy
    HAS_RAWPY = True
except ImportError:
    HAS_RAWPY = False

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()  # Lets PIL open .heic/.heif (iPhone photos)
    HAS_HEIF = True
except ImportError:
    HAS_HEIF = False


# On Windows, each child process (exiftool, etc.) would pop a console window
# that steals focus from whatever you're doing. These wrappers suppress it;
# on other platforms creationflags=0 is a harmless no-op.
_real_run = subprocess.run
_real_popen = subprocess.Popen


def _run(cmd, **kwargs):
    if sys.platform == "win32":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    if os.path.splitext(os.path.basename(cmd[0]))[0].lower() == "exiftool":
        return _run_exiftool(cmd, **kwargs)
    return _real_run(cmd, **kwargs)


def _run_exiftool(cmd, text=False, **kwargs):
    """Run ExifTool with its arguments on stdin and all text as UTF-8. On
    Windows, accents in command-line arguments reach it damaged, file names
    included, and Python would read its output in the system's code page."""
    args = [str(a) for a in cmd[1:]]
    if any("\n" in a or "\r" in a for a in args):
        # One argument per line, so line breaks in values are sent as HTML
        # entities (-E). Paths must stay as they are.
        args = ["-E"] + [
            MetadataWriter._escape_value(a) if a.startswith("-") and "=" in a
            else a for a in args]
    data = "\n".join(args) + "\n"
    if text or kwargs.get("encoding"):
        # Bytes that aren't UTF-8, as in some Linux file names, survive this
        kwargs.update(encoding="utf-8", errors="surrogateescape")
    else:
        data = data.encode("utf-8", "surrogateescape")
    return _real_run([cmd[0], "-charset", "filename=utf8", "-@", "-"],
                     input=data, **kwargs)


def _popen(*args, **kwargs):
    if sys.platform == "win32":
        kwargs.setdefault("creationflags", subprocess.CREATE_NO_WINDOW)
    return _real_popen(*args, **kwargs)


# Single source of truth for the app version (the build reads this too).
APP_VERSION = "1.8.5.15"
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QGridLayout, QLabel, QPushButton, QTextEdit, QLineEdit, QComboBox,
    QProgressBar, QScrollArea, QFrame, QSplitter, QGroupBox, QCheckBox,
    QFileDialog, QMessageBox, QTableWidget, QTableWidgetItem, QHeaderView,
    QTabWidget, QSpinBox, QMenu, QToolButton, QSizePolicy, QPlainTextEdit,
    QAbstractItemView, QStyledItemDelegate, QStyle
)
from PySide6.QtCore import (
    Qt, Signal, QThread, QSize, QMimeData, QTimer, QSettings, QUrl, QRectF, QPointF
)
from PySide6.QtGui import (
    QPixmap, QImage, QDragEnterEvent, QDropEvent, QFont, QColor,
    QPalette, QIcon, QAction, QPainter, QFontDatabase, QPen, QPainterPath
)

from collapsible_groupbox import CollapsibleGroupBox
from keyword_tree import KeywordTree, save_additions
from keyword_ai import GroupSuggester
from keyword_review import (
    EditKeywordsDialog, NewKeywordsDialog, SavedChoicesDialog)
from write_preview import WritePreviewDialog
import secret_store


# ─────────────────────────────────────────────────────────
# Supported file formats
# ─────────────────────────────────────────────────────────

SUPPORTED_EXTENSIONS = {
    # Standard image formats
    ".jpg", ".jpeg", ".tif", ".tiff", ".png", ".webp",
    ".heic", ".heif",
    # RAW formats
    ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".raf",
    ".rw2", ".pef", ".srw", ".x3f", ".3fr", ".mrw", ".nrw",
    ".raw", ".sr2", ".srf", ".erf",
}

RAW_EXTENSIONS = {
    ".cr2", ".cr3", ".nef", ".arw", ".orf", ".raf", ".rw2",
    ".dng", ".pef", ".srw", ".x3f", ".3fr", ".mrw", ".nrw",
    ".raw", ".sr2", ".srf", ".erf",
}


# Previews smaller than this are too small for useful analysis
_MIN_PREVIEW = 512
# Previews sit near the start of most RAW files, before the sensor data
_PREVIEW_SEARCH_BYTES = 4 * 1024 * 1024
# LibRaw's rotation codes as EXIF orientations
_FLIP_TO_EXIF = {3: 3, 5: 8, 6: 6}


def _smaller_preview(filepath, largest, size):
    """The smallest JPEG preview in a RAW file that is still about `size`
    pixels or more, or None. `largest` is the size of the largest preview.
    LibRaw only gives the largest, often as big as the photo itself."""
    with open(filepath, "rb") as f:
        data = f.read(_PREVIEW_SEARCH_BYTES)
    best = None
    pos = data.find(b"\xff\xd8\xff")
    while pos >= 0:
        try:
            img = Image.open(BytesIO(memoryview(data)[pos:]), formats=["JPEG"])
            # The same shape, so not a cropped or padded version
            same = abs(img.width * largest[1] / (img.height * largest[0]) - 1) < 0.03
            if (same and max(_MIN_PREVIEW, size * 0.9) <= max(img.size)
                    < max(best.size if best else largest)):
                img.load()  # fails if it's cut off or not really an image
                best = img
        except Exception:
            pass
        pos = data.find(b"\xff\xd8\xff", pos + 3)
    return best


def _raw_preview(filepath, size):
    """The preview embedded in a RAW file, turned upright, or None."""
    with rawpy.imread(filepath) as raw:
        thumb = raw.extract_thumb()
        flip = raw.sizes.flip
    if thumb.format == rawpy.ThumbFormat.JPEG:
        img = Image.open(BytesIO(thumb.data))
        orientation = img.getexif().get(0x0112)
    else:
        img, orientation = Image.fromarray(thumb.data), None
    if max(img.size) < _MIN_PREVIEW:
        return None
    # Some previews leave the rotation to the RAW file's own tag
    sideways = flip in (5, 6) and img.width > img.height
    if (orientation is None and flip == 3) or (orientation in (None, 1) and sideways):
        orientation = _FLIP_TO_EXIF[flip]
    smaller = (_smaller_preview(filepath, img.size, size)
               if max(img.size) > size else None)
    if smaller is not None:
        img = smaller
    elif img.format == "JPEG":
        # Decode at a reduced size, but never below the one asked for
        scale = size / max(img.size)
        img.draft("RGB", (int(img.width * scale), int(img.height * scale)))
    img = img.convert("RGB")
    # Set on the image, as a smaller preview often has no tag of its own
    img.getexif()[0x0112] = orientation or 1
    return ImageOps.exif_transpose(img)


def load_photo_image(filepath, size):
    """A photo as an upright RGB image, for the model and for Results. RAW
    files give their embedded preview, at about `size` pixels or more if there
    is one. The image isn't reduced to `size` here."""
    if Path(filepath).suffix.lower() not in RAW_EXTENSIONS:
        img = Image.open(filepath)
        img.load()  # turns TIFFs upright by itself, and clears their tag
        return ImageOps.exif_transpose(img).convert("RGB")
    if not HAS_RAWPY:
        raise RuntimeError("rawpy not installed. Run: pip install rawpy")
    # Prefer the preview: it's fast and avoids LibRaw postprocess edge cases
    # (some DNGs — phone/linear/HDR — decode dark or blank, which makes the AI
    # return nothing).
    try:
        img = _raw_preview(filepath, size)
    except Exception:
        img = None
    if img is None:
        with rawpy.imread(filepath) as raw:
            img = Image.fromarray(raw.postprocess(  # turns it upright too
                use_camera_wb=True,
                half_size=True,  # Faster, plenty for AI analysis
                no_auto_bright=False,
            ))
    return img


def _is_supported_file(path) -> bool:
    """True for a real, supported image — excludes macOS AppleDouble stubs
    (._foo) and hidden dotfiles, which carry image extensions but aren't photos."""
    name = os.path.basename(path)
    if name.startswith("."):
        return False
    return Path(path).suffix.lower() in SUPPORTED_EXTENSIONS

# ─────────────────────────────────────────────────────────
# Folder context detection
# ─────────────────────────────────────────────────────────

# Patterns for folder name date detection
_FOLDER_DATE_PATTERNS = [
    re.compile(r"^(\d{4})(\d{2})(\d{2})\s*[-–—]\s*(.+)$"),
    re.compile(r"^(\d{4})[-.](\d{2})[-.](\d{2})\s*[-–—]\s*(.+)$"),
    re.compile(r"^(\d{4})(\d{2})(\d{2})\s+(.+)$"),
    re.compile(r"^(\d{4})[-.](\d{2})[-.](\d{2})\s+(.+)$"),
]

@dataclass
class FolderContext:
    date_str: str = ""
    location: str = ""
    raw_folder: str = ""
    subfolder: str = ""

def parse_folder_name(folder_name: str) -> Optional[tuple]:
    """Try all patterns, return (date_str, description) or None."""
    name = folder_name.strip()
    for pattern in _FOLDER_DATE_PATTERNS:
        m = pattern.match(name)
        if m:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            description = m.group(4).strip()
            try:
                dt = _datetime(year, month, day)
                date_str = dt.strftime("%-d %B %Y") if sys.platform != "win32" else dt.strftime("%#d %B %Y")
            except ValueError:
                continue
            return date_str, description
    return None

def detect_folder_context(filepath: str, max_levels: int = 5) -> Optional[FolderContext]:
    """Walk up directory tree looking for matching folder."""
    path = Path(filepath).resolve()
    current = path.parent
    subfolder_parts = []
    for _ in range(max_levels):
        folder_name = current.name
        if not folder_name:
            break
        result = parse_folder_name(folder_name)
        if result:
            date_str, description = result
            subfolder = " / ".join(reversed(subfolder_parts)) if subfolder_parts else ""
            return FolderContext(date_str=date_str, location=description, raw_folder=folder_name, subfolder=subfolder)
        else:
            subfolder_parts.append(folder_name)
        current = current.parent
    return None

def detect_batch_folder_context(filepaths: list) -> Optional[FolderContext]:
    """Return most common context from a batch of files."""
    contexts = {}
    for fp in filepaths:
        ctx = detect_folder_context(fp)
        if ctx:
            key = (ctx.date_str, ctx.location)
            if key not in contexts:
                contexts[key] = (ctx, 0)
            contexts[key] = (contexts[key][0], contexts[key][1] + 1)
    if not contexts:
        return None
    best = max(contexts.values(), key=lambda x: x[1])
    return best[0]

# ─────────────────────────────────────────────────────────
# Keyword deduplication
# ─────────────────────────────────────────────────────────

def deduplicate_keywords(keywords: list) -> list:
    """Remove near-duplicate keywords (plurals, case variants).
    Keeps the first occurrence of each unique concept.
    """
    if not keywords:
        return keywords

    def normalise(kw):
        kw = kw.lower().strip()
        if kw.endswith("ies") and len(kw) > 4:
            kw = kw[:-3] + "y"
        elif kw.endswith("es") and len(kw) > 3 and (
            kw.endswith("ches") or kw.endswith("shes") or
            kw.endswith("ses") or kw.endswith("xes") or
            kw.endswith("zes") or kw.endswith("oes")
        ):
            kw = kw[:-2]
        elif kw.endswith("s") and not kw.endswith("ss") and len(kw) > 3:
            kw = kw[:-1]
        return kw

    seen_normalised = {}
    result = []
    for kw in keywords:
        norm = normalise(kw)
        if norm not in seen_normalised:
            seen_normalised[norm] = kw
            result.append(kw)
    return result

# ─────────────────────────────────────────────────────────
# Reading a photo's metadata for the prompt
# ─────────────────────────────────────────────────────────

# What each reader below asks ExifTool for. Their options differ (-n, -struct,
# -sep), so they stay separate reads.
_DATE_ARGS = ("-DateTimeOriginal",)
_GPS_ARGS = ("-n", "-GPSLatitude", "-GPSLongitude")
# (json-key, exiftool-tag) in the order we want them to appear.
_LOCATION_FIELDS = (
    ("Sublocation", "-XMP-iptcCore:Location"),
    ("Location", "-IPTC:Sub-location"),
    ("City", "-IPTC:City"),
    ("City", "-XMP-photoshop:City"),
    ("State", "-IPTC:Province-State"),
    ("State", "-XMP-photoshop:State"),
    ("Country", "-IPTC:Country-PrimaryLocationName"),
    ("Country", "-XMP-photoshop:Country"),
)
_LOCATION_ARGS = tuple(tag for _, tag in _LOCATION_FIELDS)
_PERSONS_ARGS = ("-sep", ", ", "-XMP-excire:all", "-XMP-iptcExt:PersonInImage",
                 "-RegionName")
# darktable keeps its tags in lr:HierarchicalSubject, so a file tagged there
# would otherwise look untagged to us.
_KEYWORDS_ARGS = ("-IPTC:Keywords", "-XMP-dc:Subject",
                  "-XMP-lr:HierarchicalSubject")
# -struct is crucial to get the structured data for regions
_FACES_ARGS = ("-struct", "-XMP-mwg-rs:RegionInfo")

_read_ahead = threading.local()  # .found: {(args, file): entry}


def _exif_entry(args, target, timeout=15):
    """The tags one ExifTool read finds in one file, or {}."""
    found = getattr(_read_ahead, "found", None) or {}
    if (args, str(target)) in found:
        return found[args, str(target)]
    exiftool = MetadataWriter.find_exiftool() or "exiftool"
    result = _run([exiftool, "-j", *args, str(target)],
                  capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0 or not result.stdout:
        return {}
    data = json.loads(result.stdout)
    return data[0] if data else {}


@contextmanager
def read_together(filepath, reads):
    """Do several reads of a photo and its sidecars with one ExifTool start,
    which takes far longer than a read. Inside the block, and on this thread
    only, the readers use what was found. If anything goes wrong they read for
    themselves, as they do elsewhere."""
    found = {}
    try:
        exiftool = MetadataWriter.find_exiftool()
        targets = [str(filepath)] + MetadataWriter._sidecar_paths(filepath)
        wanted = [(args, target) for args in reads for target in targets]
        if exiftool and len(wanted) > 1:
            cmd = [exiftool]
            for n, (args, target) in enumerate(wanted):
                if n:
                    cmd.append("-execute")
                # -echo3 prints after the read, to tell the answers apart
                cmd += ["-charset", "filename=utf8", "-echo3", f"{{read{n}}}",
                        "-j", *args, target]
            # The first answer may be empty, so its mark needs a line break too
            out = "\n" + _run(
                cmd, capture_output=True, text=True, timeout=30).stdout
            answers = {}
            for n, key in enumerate(wanted):
                answer, mark, out = out.partition(f"\n{{read{n}}}")
                if not mark:
                    raise ValueError("ExifTool stopped early")
                data = json.loads(answer) if answer.strip() else []
                answers[key] = data[0] if data else {}
            found = answers
    except Exception:
        pass
    _read_ahead.found = found
    try:
        yield
    finally:
        _read_ahead.found = None


# ─────────────────────────────────────────────────────────
# EXIF date reading
# ─────────────────────────────────────────────────────────

def read_exif_date(filepath: str, with_time: bool = False) -> Optional[str]:
    """Read DateTimeOriginal and return it as a human-readable string.

    Checks the file and any co-located .xmp sidecar, for the same reason the
    GPS read does. With `with_time`, the clock time is kept as well — that is
    what tells a model whether it is looking at sunrise or sunset, which it
    often cannot settle from the image alone.
    """
    exiftool = MetadataWriter.find_exiftool()
    if not exiftool:
        return None
    targets = [str(filepath)] + MetadataWriter._sidecar_paths(filepath)
    for tgt in targets:
        try:
            dto = _exif_entry(_DATE_ARGS, tgt).get("DateTimeOriginal", "")
            if not dto or ":" not in dto:
                continue
            chunks = str(dto).split(" ")
            parts = chunks[0].split(":")
            if len(parts) != 3:
                continue
            hh = mm = 0
            if with_time and len(chunks) > 1:
                clock = chunks[1].split(":")
                if len(clock) >= 2 and clock[0].isdigit() and clock[1].isdigit():
                    hh, mm = int(clock[0]), int(clock[1])
            dt = _datetime(int(parts[0]), int(parts[1]), int(parts[2]), hh, mm)
            day_fmt = "%#d" if sys.platform == "win32" else "%-d"
            out = dt.strftime(f"{day_fmt} %B %Y")
            if with_time and (hh or mm):
                hour_fmt = "%#I" if sys.platform == "win32" else "%-I"
                out += dt.strftime(f", {hour_fmt}:%M %p").replace("AM", "am").replace("PM", "pm")
            return out
        except Exception:
            continue
    return None

# ─────────────────────────────────────────────────────────
# GPS reverse-geocoding
# ─────────────────────────────────────────────────────────

def read_gps_coordinates(filepath: str) -> Optional[tuple]:
    """Read GPS coordinates from a photo's EXIF/XMP data.

    Checks the file itself AND any co-located .xmp sidecar — RAW files
    (Fuji .RAF etc.) geotagged in Lightroom or Geotag Photos Pro keep the
    GPS in the sidecar, not baked into the raw, so reading only the raw
    silently misses it. Returns (latitude, longitude) as floats, or None.
    """
    exiftool = MetadataWriter.find_exiftool()
    if not exiftool:
        return None
    targets = [str(filepath)] + MetadataWriter._sidecar_paths(filepath)
    for tgt in targets:
        try:
            entry = _exif_entry(_GPS_ARGS, tgt)
            lat, lon = entry.get("GPSLatitude"), entry.get("GPSLongitude")
            if lat is not None and lon is not None:
                return (float(lat), float(lon))
        except Exception:
            continue
    return None


def read_location_fields(filepath: str) -> Optional[str]:
    """Read the human-readable location a cataloguer (e.g. Lightroom) already
    resolved — Sublocation, City, State/Province, Country — from the file AND
    any co-located .xmp sidecar. This is exact and needs no network, so it is
    preferred over GPS reverse-geocoding. Returns a "Sublocation, City, State,
    Country" string (deduped, in that order) or None if nothing is set.
    """
    exiftool = MetadataWriter.find_exiftool()
    if not exiftool:
        return None
    targets = [str(filepath)] + MetadataWriter._sidecar_paths(filepath)
    # Collect the first non-empty value per conceptual slot, preserving order
    # and de-duplicating (IPTC and XMP usually mirror each other).
    slots = ["", "", "", ""]  # sublocation, city, state, country
    slot_index = {"Sublocation": 0, "Location": 0, "City": 1,
                  "State": 2, "Country": 3}
    for tgt in targets:
        try:
            entry = _exif_entry(_LOCATION_ARGS, tgt)
            for jkey, tag in _LOCATION_FIELDS:
                idx = slot_index[jkey]
                if slots[idx]:
                    continue
                # exiftool strips the group prefix in -j output; the JSON key
                # is the bare tag name.
                bare = tag.split(":")[-1]
                val = entry.get(bare)
                if val is None:
                    # Some tags share a JSON key (City/State/Country); the
                    # first matching entry wins, which is fine.
                    val = entry.get(jkey)
                if val is not None and str(val).strip():
                    slots[idx] = str(val).strip()
        except Exception:
            continue
    parts, seen = [], set()
    for s in slots:
        if s and s.lower() not in seen:
            seen.add(s.lower())
            parts.append(s)
    return ", ".join(parts) if parts else None


# Nominatim's usage policy allows at most one request per second, and asks
# that results be cached. Photos from one shoot share a location, so caching
# on rounded coordinates (4dp ≈ 11m) turns a whole folder into one request.
_geocode_cache = {}
_forward_geocode_cache = {}
_geocode_lock = threading.Lock()
_geocode_last_call = 0.0
_GEOCODE_MIN_INTERVAL = 1.0


def reverse_geocode(lat: float, lon: float) -> Optional[str]:
    """Reverse geocode via OpenStreetMap Nominatim (free, no API key).
    NOTE: This makes an external network request. Results are cached and
    rate-limited to one request per second per Nominatim's usage policy.
    Returns place description or None.
    """
    global _geocode_last_call
    key = (round(lat, 4), round(lon, 4))
    with _geocode_lock:
        if key in _geocode_cache:
            return _geocode_cache[key]
        wait = _GEOCODE_MIN_INTERVAL - (time.monotonic() - _geocode_last_call)
        if wait > 0:
            time.sleep(wait)
        place = _reverse_geocode_uncached(lat, lon)
        _geocode_last_call = time.monotonic()
        _geocode_cache[key] = place
        return place


def _reverse_geocode_uncached(lat: float, lon: float) -> Optional[str]:
    try:
        url = (
            f"https://nominatim.openstreetmap.org/reverse"
            f"?lat={lat}&lon={lon}&format=json&zoom=14"
            f"&addressdetails=1&accept-language=en"
        )
        resp = requests.get(url, timeout=10, headers={
            "User-Agent": "PhotoScribe/1.0 (photo metadata tool)"
        })
        resp.raise_for_status()
        data = resp.json()
        addr = data.get("address", {})
        parts = []
        # "locality" and "neighbourhood" matter: rural and coastal places
        # (e.g. Gerroa, NSW) come back only under those keys, and dropping
        # them leaves you with a useless "New South Wales, Australia".
        for key in ["tourism", "natural", "leisure", "amenity",
                    "hamlet", "village", "locality", "neighbourhood",
                    "suburb", "town", "city"]:
            if key in addr:
                parts.append(addr[key])
                break
        for key in ["county", "state_district", "state"]:
            if key in addr and addr[key] not in parts:
                parts.append(addr[key])
                break
        country = addr.get("country", "")
        if country and country not in parts:
            parts.append(country)
        if parts:
            return ", ".join(parts)
        display = data.get("display_name", "")
        if display:
            return ", ".join(display.split(", ")[:3])
    except Exception:
        pass
    return None


def _nominatim_search(query: str) -> Optional[tuple]:
    """(lat, lon, place_rank) for the best Nominatim match, or None.
    Rate-limited and cached per Nominatim's usage policy."""
    global _geocode_last_call
    key = query.strip().lower()
    if not key:
        return None
    with _geocode_lock:
        if key in _forward_geocode_cache:
            return _forward_geocode_cache[key]
        wait = _GEOCODE_MIN_INTERVAL - (time.monotonic() - _geocode_last_call)
        if wait > 0:
            time.sleep(wait)
        result = None
        try:
            resp = requests.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": query, "format": "jsonv2",
                        "limit": 1, "accept-language": "en"},
                timeout=10,
                headers={"User-Agent": "PhotoScribe/1.0 (photo metadata tool)"}
            )
            resp.raise_for_status()
            data = resp.json()
            if data:
                result = (float(data[0]["lat"]), float(data[0]["lon"]),
                          int(data[0].get("place_rank", 30)))
        except Exception:
            pass
        _geocode_last_call = time.monotonic()
        _forward_geocode_cache[key] = result
        return result


# Nominatim place_rank 16 is a town or city; anything lower is a region,
# state or country, too broad to pin on a photo.
_MIN_FALLBACK_RANK = 16


def forward_geocode(place_name: str) -> Optional[tuple]:
    """(lat, lon) for a place name, or None."""
    hit = _nominatim_search(place_name)
    return (hit[0], hit[1]) if hit else None


def forward_geocode_with_fallback(place_name: str) -> tuple:
    """((lat, lon), matched_text) or (None, "").

    Tries the full text first. Places people type often have names
    OpenStreetMap doesn't know ("Shoalhaven River Estuary, Shoalhaven
    Heads"), so it then drops leading comma-separated parts one at a time
    ("Shoalhaven Heads"), accepting only town-sized or smaller matches.
    """
    parts = [x.strip() for x in place_name.split(",") if x.strip()]
    if not parts:
        return None, ""
    full = ", ".join(parts)
    hit = _nominatim_search(full)
    if hit:
        return (hit[0], hit[1]), full
    for i in range(1, len(parts)):
        tail = ", ".join(parts[i:])
        hit = _nominatim_search(tail)
        if hit and hit[2] >= _MIN_FALLBACK_RANK:
            return (hit[0], hit[1]), tail
    return None, ""


def resolve_photo_location(filepath: str,
                           fallback_coords: Optional[tuple] = None) -> Optional[str]:
    """The place this one photo was taken, or None.

    Prefers the place name a cataloguer (e.g. Lightroom) already resolved into
    the file or its .xmp sidecar — exact, and no network request. Only when
    there is no such name does it reverse-geocode the photo's GPS coordinates.
    Resolved per photo, so a folder spanning several places tags each one
    correctly.
    """
    place = read_location_fields(filepath)
    if place:
        return place
    coords = read_gps_coordinates(filepath) or fallback_coords
    if coords:
        return reverse_geocode(coords[0], coords[1])
    return None


def resolve_photo_date(filepath: str) -> Optional[str]:
    """When this one photo was taken, or None.

    Resolved per photo for the same reason the location is: sampling the first
    file and pinning its date to the whole batch labels a sunset shot with the
    morning's date the moment a folder spans more than one moment.
    """
    return read_exif_date(filepath, with_time=True)


# ─────────────────────────────────────────────────────────
# GPX track matching
# ─────────────────────────────────────────────────────────

# Interpolate between two track points only if they are this close in time;
# a longer gap means the logger lost signal or was switched off.
GPX_MAX_INTERP_GAP = 600
# Otherwise accept the nearest point if it is within this many seconds.
GPX_SNAP_TOLERANCE = 120


def _parse_gpx_time(text: str) -> float:
    s = text.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # fromisoformat accepts at most six fractional digits
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    dt = _datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)  # the GPX spec says UTC
    return dt.timestamp()


def parse_gpx(path: str) -> list:
    """Track points from a GPX file as [(epoch_seconds, lat, lon)], sorted.
    Points without a timestamp are useless for matching and are dropped."""
    import xml.etree.ElementTree as ET
    points = []
    for el in ET.parse(path).getroot().iter():
        if el.tag.rsplit("}", 1)[-1] != "trkpt":
            continue
        stamp = next((c.text for c in el
                      if c.tag.rsplit("}", 1)[-1] == "time" and c.text), None)
        if not stamp:
            continue
        try:
            points.append((_parse_gpx_time(stamp),
                           float(el.get("lat")), float(el.get("lon"))))
        except (TypeError, ValueError):
            continue
    points.sort()
    return points


def match_track(points: list, t: float) -> Optional[tuple]:
    """(lat, lon) on the track at time t, or None if t falls outside it."""
    if not points:
        return None
    i = bisect.bisect_left(points, (t,))
    before = points[i - 1] if i > 0 else None
    after = points[i] if i < len(points) else None
    if after and after[0] == t:
        return after[1], after[2]
    if before and after and after[0] - before[0] <= GPX_MAX_INTERP_GAP:
        f = (t - before[0]) / (after[0] - before[0])
        return (before[1] + (after[1] - before[1]) * f,
                before[2] + (after[2] - before[2]) * f)
    near = min((q for q in (before, after) if q), key=lambda q: abs(q[0] - t))
    if abs(near[0] - t) <= GPX_SNAP_TOLERANCE:
        return near[1], near[2]
    return None


def photo_epoch(dto: str, file_offset: str = "",
                utc_offset_hours: Optional[float] = None) -> Optional[float]:
    """Seconds since the epoch for a camera DateTimeOriginal.

    Cameras record local clock time with no zone. The zone comes from, in
    order: the camera-clock setting the user chose (it has to win, because
    the usual problem is a camera left on home time while travelling, and
    then the file's own offset is wrong too), the file's OffsetTimeOriginal,
    and finally this computer's zone on that date.
    """
    m = re.match(r"(\d{4}):(\d{2}):(\d{2}) (\d{2}):(\d{2}):(\d{2})", dto or "")
    if not m:
        return None
    y, mo, d, h, mi, sec = map(int, m.groups())
    if not (y and mo and d):
        return None  # clock never set; Linux mktime() would accept it
    hours = utc_offset_hours
    if hours is None and file_offset:
        om = re.match(r"([+-])(\d{2}):(\d{2})", file_offset)
        if om:
            hours = int(om.group(2)) + int(om.group(3)) / 60
            if om.group(1) == "-":
                hours = -hours
    try:
        if hours is not None:
            tz = timezone(timedelta(hours=hours))
            return _datetime(y, mo, d, h, mi, sec, tzinfo=tz).timestamp()
        return time.mktime((y, mo, d, h, mi, sec, 0, 0, -1))
    except (ValueError, OverflowError):
        return None


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def read_capture_times(filepaths: list) -> dict:
    """{path_key: (DateTimeOriginal, OffsetTimeOriginal)} for many files,
    in as few ExifTool calls as possible."""
    exiftool = MetadataWriter.find_exiftool()
    if not exiftool:
        return {}
    out = {}
    for start in range(0, len(filepaths), 200):
        chunk = filepaths[start:start + 200]
        try:
            r = _run([exiftool, "-j", "-DateTimeOriginal",
                      "-OffsetTimeOriginal", *chunk],
                     capture_output=True, text=True, timeout=120)
            # A non-zero exit can still carry rows for the files that worked
            for row in json.loads(r.stdout or "[]"):
                out[_path_key(row.get("SourceFile", ""))] = (
                    str(row.get("DateTimeOriginal", "")),
                    str(row.get("OffsetTimeOriginal", "")))
        except Exception:
            continue
    return out


# Camera clock zones offered in the GPX row, as hours from UTC.
GPX_UTC_OFFSETS = sorted(set(
    [float(h) for h in range(-12, 15)]
    + [-9.5, -3.5, 3.5, 4.5, 5.5, 5.75, 6.5, 8.75, 9.5, 10.5, 12.75, 13.75]))


def _fmt_utc_offset(hours: float) -> str:
    sign = "+" if hours >= 0 else "-"
    total = round(abs(hours) * 60)
    return f"UTC{sign}{total // 60:02d}:{total % 60:02d}"

# ─────────────────────────────────────────────────────────
# Data structures
# ─────────────────────────────────────────────────────────

@dataclass
class PhotoMetadata:
    title: str = ""
    caption: str = ""
    keywords: list = field(default_factory=list)
    # When set to keep what's on file and the file already had a
    # title/caption, we show (and keep) the existing value rather than the
    # AI's — these flags let the UI mark it as "kept".
    title_kept: bool = False
    caption_kept: bool = False
    # What was on file before we wrote, and the text we last wrote. If the
    # file still holds what we wrote, a second write starts again from the
    # original instead of adding to our own text.
    title_base: str = ""
    title_written: str = ""
    caption_base: str = ""
    caption_written: str = ""
    # Ready-to-post text for social platforms, keyed by POST_TARGETS id. Shown
    # in Results with a copy button; never written into the photo.
    posts: dict = field(default_factory=dict)
    # Fields left out of generation (the Generate: title/caption/keywords
    # options). While such a field is empty, writing leaves whatever the file
    # already has rather than blanking it.
    skipped_fields: list = field(default_factory=list)

    # Generated words that strict mode left out because the Lightroom keyword
    # list doesn't have them or has several, for Review New Keywords.
    new_words: list = field(default_factory=list)

    # [(plain name, hierarchical path)] worked out from the Lightroom keyword
    # list just before writing. None: no list, so write the keywords as they are.
    keyword_pairs: Optional[list] = None

    def leaves_alone(self, name):
        if name == "keywords" and self.keyword_pairs == []:
            return True  # none are in the list: don't blank the file's own
        return name in self.skipped_fields and not getattr(self, name)

@dataclass
class PhotoItem:
    filepath: str
    filename: str
    thumbnail: Optional[QPixmap] = None
    metadata: Optional[PhotoMetadata] = None
    status: str = "pending"  # pending, processing, done, error
    error_msg: str = ""
    gpx_coords: Optional[tuple] = None  # (lat, lon) matched from a GPX track


# ─────────────────────────────────────────────────────────
# Existing titles and captions
# ─────────────────────────────────────────────────────────

# What to do when a file already has a title (or caption).
TEXT_MODES = [
    ("replace", "Replace"),
    ("keep", "Keep existing"),
    ("add", "Add to existing"),
]
TEXT_JOIN = {"title": " – ", "caption": " "}

# Text cameras put in EXIF ImageDescription by themselves. Not a caption.
CAMERA_DESCRIPTION_RE = re.compile(
    r"((olympus|konica minolta|minolta|pentax|samsung|kodak|sony) )?"
    r"digital (still )?camera"
    r"|samsung camera pictures|sony dsc"
    r"|exif[_ ]jpeg([_ ]picture)?|dcf 1\.0|default"
    r"|dcim[\\/]\S+|dji_\d+(\.\w+)?",
    re.IGNORECASE)


def same_text(a, b):
    """Equal apart from whitespace."""
    return " ".join(str(a).split()) == " ".join(str(b).split())


def original_text(name, metadata, existing):
    """The title or caption on file before PhotoScribe wrote to it."""
    written = getattr(metadata, name + "_written")
    if written and same_text(existing, written):
        return getattr(metadata, name + "_base")
    return existing


def text_to_write(name, metadata, existing, mode):
    """The title or caption to put in the file, or None to leave it alone."""
    text = getattr(metadata, name)
    if metadata.leaves_alone(name):
        return None
    base = original_text(name, metadata, existing)
    if mode == "keep" and base:
        return None
    if mode == "add" and base:
        if not text.strip() or same_text(base, text):
            text = base
        else:
            text = base + TEXT_JOIN[name] + text
    setattr(metadata, name + "_base", base)
    setattr(metadata, name + "_written", text)
    return text


# ─────────────────────────────────────────────────────────
# Output styles
# ─────────────────────────────────────────────────────────

# How the caption written INTO the photo is styled. That field is read by
# Lightroom, Flickr, WordPress and the stock agencies, so these change the
# title, caption and keywords themselves. "catalogue" is the long-standing
# default and adds nothing to the prompt.
FILE_STYLES = [
    ("catalogue", "Catalogue (factual, searchable)", ""),
    ("stock", "Stock (Adobe Stock, Shutterstock, Alamy)",
     "This metadata is for stock photography agencies such as Adobe Stock, "
     "Shutterstock and Alamy, whose buyers find photos by searching. "
     "Title: a plain, literal statement of what the photo shows, up to about "
     "ten words, with no artistic or poetic phrasing. "
     "Caption: one or two factual sentences describing the subject, the "
     "setting and any action, worded the way a buyer would search for it. "
     "Keywords: give 25 to 45 keywords, overriding any smaller number asked "
     "for above, ordered most important first: the main subject, then the "
     "setting and location, then concepts, mood and uses. Use no brand names, "
     "logos or trademarks, and no subjective praise such as 'stunning' or "
     "'beautiful'. If the photo shows identifiable people, recognisable "
     "brands or a news event it can only be licensed as editorial; in that "
     "case begin the caption with the place and date in the form "
     "'[Town], [Region], [Country] - [day month year]: ' and then the factual "
     "description, using only a place and date that were provided to you."),
    ("flickr", "Flickr (read from the file on upload)",
     "This metadata will be uploaded to Flickr, which reads the title, "
     "caption and keywords straight from the file. Title: evocative but "
     "accurate, up to about eight words. Caption: two to four sentences, "
     "warmer and more descriptive than a catalogue entry (the scene, the "
     "light, the mood), as you would write under a photo in a gallery. "
     "Keywords become Flickr tags: give 15 to 25, including any place names "
     "at several levels (town, region, country) as separate tags."),
]
FILE_STYLE_IDS = [sid for sid, _, _ in FILE_STYLES]

# Extra, ready-to-paste text generated alongside the metadata. These platforms
# strip embedded metadata on upload, so writing this into the photo would do
# nothing for them and leave hashtags in the catalogue for good. They live in
# PhotoMetadata.posts and are shown in Results with a copy button instead.
# (id, label, character limit or None, instructions)
POST_TARGETS = [
    ("instagram", "Instagram", 2200,
     "an Instagram caption: open with a short line that makes someone stop "
     "scrolling, follow it with two or three conversational sentences about "
     "the photo, then a blank line and 3 to 5 relevant hashtags built from "
     "the subject and the place."),
    ("facebook", "Facebook", None,
     "a Facebook post: two to four warm, story-led sentences about the "
     "photo, natural rather than promotional, with no more than two "
     "hashtags. It may end with a light question that invites comments."),
    ("threads_bluesky", "Threads / Bluesky", 300,
     "a Threads or Bluesky post: one or two short, punchy sentences, 280 "
     "characters or fewer in total including any hashtags, with no more "
     "than two hashtags."),
    ("mastodon", "Mastodon", 500,
     "a Mastodon post: one to three sentences, then 2 to 4 hashtags written "
     "in CamelCase (#GoldenHour rather than #goldenhour) so screen readers "
     "can say them. 450 characters or fewer in total."),
    ("alt_text", "Alt text", 150,
     "alt text for screen readers: a plain, literal description of what is "
     "visible, 125 characters or fewer, with no hashtags and no opinions, "
     "and not starting with 'Image of' or 'Photo of'."),
]
POST_TARGET_IDS = [pid for pid, _, _, _ in POST_TARGETS]
POST_TARGET_LABELS = {pid: label for pid, label, _, _ in POST_TARGETS}
POST_TARGET_LIMITS = {pid: limit for pid, _, limit, _ in POST_TARGETS}

def load_prompt_skills(skills_dir="prompt_skills", log=None):
    """Load prompt fragments from the .txt files in the skills directory,
    searching recursively. Keyed by file name without its extension."""
    log = log or (lambda msg: None)
    skills = {}
    skills_path = _get_resource_path(skills_dir)
    if not os.path.isdir(skills_path):
        log(f"Prompt skills directory not found: {skills_path}")
        return skills
    for root, _, files in os.walk(skills_path):
        for filename in sorted(files):
            if not filename.endswith(".txt"):
                continue
            key = re.sub(r'^\d+_', '', os.path.splitext(filename)[0])  # legacy names
            try:
                with open(os.path.join(root, filename), encoding="utf-8") as f:
                    skills[key] = f.read()
            except Exception as e:
                log(f"Could not load prompt skill '{filename}': {e}")
    return skills


def format_duration(seconds):
    """45s, 1m 30s, 1h 30m 10s"""
    m, s = divmod(int(round(seconds)), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h {m}m {s}s"
    return f"{m}m {s}s" if m else f"{s}s"


def format_seconds(seconds):
    """Exact seconds, with the readable form from a minute up:
    8.2s, 90.4s (1m 30s)"""
    text = f"{seconds:.1f}s"
    return f"{text} ({format_duration(seconds)})" if seconds >= 60 else text


LOCAL_SERVERS = ("http://localhost:1234", "http://localhost:11434")


def find_models(url, api_key=""):
    """Ask the server at url for its models, then the usual local addresses
    if it has none. Slow when nothing answers, so not for the UI thread.
    Returns (model names, backend name, address that answered)."""
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def _probe(probe_url):
        """Try Ollama then OpenAI-compatible API at probe_url."""
        # Ollama
        try:
            resp = requests.get(f"{probe_url}/api/tags", timeout=3, headers=headers)
            resp.raise_for_status()
            names = [m["name"] for m in resp.json().get("models", [])]
            if names:
                return names, "Ollama"
        except Exception:
            pass
        # OpenAI-compatible (LM Studio, Jan, etc.)
        try:
            resp = requests.get(f"{probe_url}/v1/models", timeout=3, headers=headers)
            resp.raise_for_status()
            SKIP = ("embed", "rerank", "whisper", "tts", "dall-e")
            names = [
                m["id"] for m in resp.json().get("data", [])
                if isinstance(m, dict)
                and not any(s in m["id"].lower() for s in SKIP)
            ]
            if names:
                return names, "LM Studio"
        except Exception:
            pass
        return [], ""

    for candidate in [url] + [f for f in LOCAL_SERVERS if f != url]:
        names, label = _probe(candidate)
        if names:
            return names, label, candidate
    return [], "", url


# ─────────────────────────────────────────────────────────
# Ollama API worker thread
# ─────────────────────────────────────────────────────────

class OllamaWorker(QThread):
    """Processes photos through a local AI backend (Ollama or LM Studio)."""
    progress = Signal(int, str)        # index, status
    result = Signal(int, object)       # index, PhotoMetadata or error string
    finished_all = Signal()
    log_message = Signal(str)

    # At or under this many existing tags, treat them as deliberate (a
    # specialist tagger, or the photographer's own) and trust them. Above it,
    # the library has been through an auto-tagger and they're only hints.
    _DELIBERATE_TAG_LIMIT = 8
    # How many of those hints to show at all — no point pasting in forty.
    _MAX_TAG_HINTS = 12

    # Below this many tokens a second (averaged over the whole request), the
    # model is almost certainly too big for the memory it has and is being
    # read back from disk as it runs. Measured on an M2 Max with 32GB: Gemma 4
    # 12B ran at 33 tok/s; a 27B and a 26B-A4B that didn't fit ran at 3-6.
    _SLOW_TOKENS_PER_SEC = 8.0
    # Needs a reasonably long answer to judge, or start-up time dominates.
    _SLOW_MIN_TOKENS = 60
    # Warn once per session, not once per photo.
    _slow_warned = False

    def __init__(self, photos, model, prompt, context, ollama_url,
                 api_key=None, keywords_list=None, backend="ollama",
                 max_tokens=2048, describe_people=True, use_face_tags=True,
                 timeout=180, image_size=1024, prompt_skills=None,
                 generate_title=True, generate_caption=True,
                 generate_keywords=True, title_mode="replace",
                 caption_mode="replace", use_sidecar=False, adobe_naming=False,
                 gps_lookup=False, has_manual_location=False,
                 gps_overwrite=False,
                 exif_date=False, has_manual_date=False,
                 file_style="catalogue", post_targets=None, first_person=False,
                 posts_only=False, skip_complete=False, force_paths=None,
                 keyword_tree=None, strict_keywords=False, parallel=1):
        super().__init__()
        self.photos = photos
        # How many photos are at the model at once
        self.parallel = max(1, int(parallel))
        self._at_once = 1  # the same, but never more than there are photos
        self._lock = threading.Lock()
        self._local = threading.local()  # what belongs to one photo's call
        self.model = model
        self.prompt = prompt
        self.context = context
        self.ollama_url = ollama_url
        self.api_key = api_key
        self.keywords_list = keywords_list or []
        self.backend = backend
        self.max_tokens = max_tokens
        self.describe_people = describe_people
        self.use_face_tags = use_face_tags
        self.timeout = timeout
        self.image_size = image_size
        self.prompt_skills = (load_prompt_skills() if prompt_skills is None
                              else prompt_skills)
        self.title_mode = title_mode
        self.caption_mode = caption_mode
        self.use_sidecar = use_sidecar
        self.adobe_naming = adobe_naming
        # Location is resolved per photo at generation time (not once at load),
        # so ticking the option or re-running Regenerate takes effect, and a
        # folder spanning several places tags each photo with its own.
        # A location typed into the context fields overrides all of that.
        self.gps_lookup = gps_lookup
        self.has_manual_location = has_manual_location
        # Let a photo's own GPS/place name win over the typed location.
        self.gps_overwrite = gps_overwrite
        # The capture date is resolved per photo for the same reason, so a
        # folder spanning a whole day doesn't get the first frame's timestamp
        # stamped on every shot in it.
        self.exif_date = exif_date
        self.has_manual_date = has_manual_date
        # What the file caption is for, and which posts to write alongside it.
        self.file_style = file_style if file_style in FILE_STYLE_IDS else "catalogue"
        wanted = set(post_targets or [])
        self.post_targets = [pid for pid in POST_TARGET_IDS if pid in wanted]
        self.first_person = first_person
        # Write posts for photos that already have their metadata, without
        # regenerating the title, caption or keywords (Results → Write posts).
        self.posts_only = posts_only and bool(self.post_targets)
        # Leave out photos that already have a title, caption and keywords, so
        # a folder can be run again for its new or failed photos. Photos the
        # user asked to regenerate are never left out.
        self.skip_complete = skip_complete and not self.posts_only
        self.force_paths = set(force_paths or [])
        # Lightroom keyword list that generated keywords are translated to.
        # Strict drops anything that isn't in it.
        self.keyword_tree = keyword_tree
        self.strict_keywords = strict_keywords and keyword_tree is not None
        self._unmatched = {}  # word -> times seen, for the summary
        self._logged_no_location = False
        self.generate_title = generate_title
        self.generate_caption = generate_caption
        self.generate_keywords = generate_keywords
        self._cancelled = False
        self.batch_total_time = 0.0
        self.batch_processed = 0
        self.batch_avg_time = 0.0

    def cancel(self):
        self._cancelled = True

    # (tokens, seconds) of the last call. Photos are generated on several
    # threads, so each one has its own.
    @property
    def _last_rate(self):
        return getattr(self._local, "rate", None)

    @_last_rate.setter
    def _last_rate(self, value):
        self._local.rate = value

    def _token_budget(self):
        """Tokens the current call may use: more when it is a retry."""
        return self.max_tokens * getattr(self._local, "budget_factor", 1)

    def _apply_existing_text(self, photo, meta):
        """When keeping, the existing title/caption is what stays on the file,
        so show that (marked "kept") in Results, not the AI's discarded one.
        (We still generate, because keywords are always produced.) When
        adding, note what the new text will be added to."""
        modes = {"title": self.title_mode, "caption": self.caption_mode}
        if set(modes.values()) == {"replace"}:
            return
        on_file = MetadataWriter.read_existing_text(
            photo.filepath, self.use_sidecar, self.adobe_naming)
        for name, existing in zip(("title", "caption"), on_file):
            if modes[name] == "keep" and existing:
                setattr(meta, name, existing)
                setattr(meta, name + "_kept", True)
            elif modes[name] == "add":
                old = photo.metadata
                if old:
                    # Regenerating: add to the original, not to our own text
                    setattr(meta, name + "_written",
                            getattr(old, name + "_written"))
                    existing = original_text(name, old, existing)
                setattr(meta, name + "_base", existing)

    def _encode_image(self, filepath):
        """Load and resize image for the model."""
        try:
            img = load_photo_image(filepath, self.image_size)

            # Resize to configured max dimension on longest side
            if max(img.size) > self.image_size:
                ratio = self.image_size / max(img.size)
                new_size = (int(img.size[0] * ratio), int(img.size[1] * ratio))
                img = img.resize(new_size, Image.BILINEAR)
            buffer = BytesIO()
            img.save(buffer, format="JPEG", quality=85)
            return base64.b64encode(buffer.getvalue()).decode("utf-8")
        except Exception as e:
            raise RuntimeError(f"Failed to load image: {e}")

    _FIELDS = ("title", "caption", "keywords")

    def _wanted_fields(self):
        """The metadata fields this run asks the model for."""
        return [f for f in self._FIELDS if getattr(self, "generate_" + f)]

    def _unwanted_fields(self):
        return [f for f in self._FIELDS if not getattr(self, "generate_" + f)]

    def _field_names(self):
        """e.g. "the title, caption and keywords", for use in the prompt."""
        names = self._wanted_fields()
        return "the " + " and ".join(
            filter(None, [", ".join(names[:-1]), names[-1]]))

    def _skill(self, name, **values):
        """A prompt_skills/ fragment with its {placeholders} filled in, or ""
        if there's no such file. Not str.format(): these files are for users
        to edit, and any other brace in them has to be harmless."""
        text = self.prompt_skills.get(name, "")
        for key, value in values.items():
            text = text.replace("{" + key + "}", value)
        return text

    def _build_prompt(self, photo=None, face_tags=None):
        """Construct the full prompt with context (per-photo, so it can weave in
        any person names already tagged on that specific image), using the
        fragments in prompt_skills/."""
        wanted = self._wanted_fields()
        if not wanted and not self.post_targets:
            return "Analyse this photograph."

        parts = []
        if not self.posts_only and wanted:
            describe = {
                "title": "a concise, descriptive title (5-10 words)",
                "caption": "a detailed description of the scene (1-3 sentences)",
                "keywords": "10-20 relevant keywords for search and "
                            "cataloguing, including any people present",
            }
            instruction = ("Analyse this photograph and generate "
                           + ", ".join(describe[f] for f in wanted) + ".")
            generic = "Analyse this photograph and generate metadata for it."
            prompt = self.prompt.strip()
            if generic in prompt:
                parts.append(prompt.replace(generic, instruction))
            else:
                parts.append(prompt)
                if self._unwanted_fields():
                    parts.append(instruction)
            if self._unwanted_fields():
                parts.append(f"Return only {self._field_names()}, even if the "
                             "instructions above mention anything else.")

        # Batch context
        ctx = self.context.strip()
        context_at = None
        if ctx and 'context' in self.prompt_skills:
            context_at = len(parts)
            parts.append(self._skill('context', context=ctx))

        # Location
        photo_location = ""
        if photo and self.gps_lookup and (
                self.gps_overwrite or not self.has_manual_location):
            photo_location = resolve_photo_location(
                photo.filepath, getattr(photo, "gpx_coords", None)) or ""
            if photo_location:
                self.log_message.emit(
                    f"Location for {photo.filename}: {photo_location}")
                if self.has_manual_location and context_at is not None:
                    # The photo's own location replaces the typed one, which
                    # always comes first in the context string.
                    ctx = re.sub(r"^Location: .*?(; (?=(Event|Date/Time|"
                                 r"Photographer|Additional context): )|$)",
                                 "", ctx, flags=re.S)
                    parts[context_at] = (
                        self._skill('context', context=ctx)
                        if ctx else "")
                # Phrase this as an instruction, not a permission. Stating only
                # "taken at X" (or worse, only forbidding other places) leaves
                # the place name in the keywords and out of the prose — the
                # same trap the Lightroom plugin hit. Tell it to use the name.
                # (The wording is in prompt_skills/location.txt.)
                parts.append(self._skill('location', location=photo_location))
            elif not self._logged_no_location:
                self._logged_no_location = True
                self.log_message.emit(f"Location lookup: no GPS or place name found on {photo.filename} (further misses won't be logged)")

        # Per-photo capture date, on the same terms as the location.
        photo_date = ""
        if photo and self.exif_date and not self.has_manual_date:
            photo_date = resolve_photo_date(photo.filepath) or ""
            if photo_date:
                parts.append(
                    f"This photo was taken on {photo_date}. Use the time of day "
                    "to judge the light — whether this is sunrise or sunset, "
                    "morning or evening — rather than guessing from the image "
                    "alone. Do not put the date itself in the title or caption."
                )

        if (ctx or photo_location or photo_date) and 'location_ground_truth' in self.prompt_skills:
            parts.append(self.prompt_skills['location_ground_truth'])

        if self.posts_only:
            # The metadata already exists: give it to the model so the posts
            # stay consistent with it, and ask for nothing else.
            meta = photo.metadata if photo is not None else None
            if meta and (meta.title or meta.caption):
                parts.append(
                    "The metadata for this photo has already been written. "
                    f'Title: "{meta.title}". Caption: "{meta.caption}". '
                    "Keep the posts consistent with it."
                )

        # The destination of the file caption. Appended after the user's own
        # prompt so prompt presets keep working: presets describe what is in
        # the photo, this describes where the metadata is going.
        style_text = dict((sid, txt) for sid, _, txt in FILE_STYLES)[self.file_style]
        if style_text and not self.posts_only:
            parts.append(style_text)

        persons = []
        if self.describe_people:
            persons = MetadataWriter.read_persons(photo.filepath) if photo else []
            if persons:
                parts.append(self._skill('people_named', persons=", ".join(persons)))
            else:
                parts.append(self._skill('people_generic'))

        # Existing keyword/species tags already on the file (e.g. bird names
        # from a specialist tagger like SuperPicky). Local generalist vision
        # models can't ID species reliably, so a known tag is worth offering.
        #
        # But offer it as a HINT, never as fact, and only a handful. A library
        # that has been through an auto-tagger carries dozens of machine labels
        # ("Rectangle", "Land lot", "Loch", "Caribbean" on a NSW beach). Calling
        # those accurate and asking the model to keep them launders someone
        # else's noise into the user's metadata — and into the caption. The
        # originals are still preserved on the file by "Append keywords to
        # existing", so nothing is lost by letting the model keyword afresh.
        existing_tags = MetadataWriter.read_keywords(photo.filepath) if photo else []
        if persons:
            _pers = {p.lower() for p in persons}
            existing_tags = [t for t in existing_tags if t.lower() not in _pers]
        # How much to trust these depends on how many there are. A specialist
        # tagger (or the photographer) applies a handful of deliberate, high
        # value tags — "Superb Fairywren", "Werri Beach" — which the model
        # genuinely cannot derive and should use. An auto-tagger applies dozens
        # of generic machine labels, and trusting those launders them into the
        # user's metadata. Count is the only reliable signal between the two.
        if existing_tags and len(existing_tags) <= self._DELIBERATE_TAG_LIMIT:
            parts.append(self._skill(
                'existing_keywords', existing_keywords=", ".join(existing_tags)))
        elif existing_tags:
            parts.append(self._skill(
                'existing_keywords_many', existing_keywords=", ".join(
                    existing_tags[:self._MAX_TAG_HINTS])))

        # Names from face regions, unless they were already given above.
        if face_tags and 'face_tags' in self.prompt_skills:
            known = {p.lower() for p in persons}
            names = [n for n in face_tags if n.lower() not in known]
            if names:
                parts.append(self._skill('face_tags', names=", ".join(names)))

        if (self.keywords_list and self.generate_keywords
                and not self.posts_only
                and 'keyword_vocabulary' in self.prompt_skills):
            vocab = ", ".join(self.keywords_list[:200])
            parts.append(self._skill('keyword_vocabulary', vocabulary=vocab))

        if self.post_targets:
            instr = {pid: text for pid, _, _, text in POST_TARGETS}
            lines = "\n".join(f'- "{pid}": {instr[pid]}' for pid in self.post_targets)
            if self.first_person:
                # Phrased as a requirement on EVERY post: asked more gently, a
                # model makes one post first person and lets the rest drift
                # into pronoun-free past tense ("The water was so still").
                # First person invites the model to invent the photographer's
                # life: "I stopped by today" on a 2015 photo, "one of my
                # favourite spots". Reactions to the photo are fine; claims
                # about when, how often, or what happened are not.
                voice = ("Write every post except the alt text as the "
                         "photographer sharing their own photo, in the first "
                         "person: each of those posts must use 'I', 'my' or "
                         "'me' at least once, in your own words and different "
                         "in each post. Use the first person only for "
                         "reactions to the photo, such as what you like about "
                         "its light, colour or composition. Never narrate what "
                         "you did, so no 'I was standing', 'I found', 'I "
                         "stopped', 'I waited' or 'I took this from'. Don't "
                         "say when it was taken relative to now ('today', "
                         "'this evening'), don't claim you were alone, and "
                         "don't claim it's a favourite or regular spot. The "
                         "alt text stays neutral.")
            else:
                voice = ("Write the posts in a neutral voice, without 'I' or "
                         "'we'.")
            intro = ("Write the following ready-to-post text for sharing this "
                     "photo" if self.posts_only else
                     f"As well as {self._field_names()}, write the "
                     "following ready-to-post text for sharing this photo"
                     if self._wanted_fields() else
                     "Write the following ready-to-post text for sharing this "
                     "photo")
            parts.append(
                intro + ', returned in a "posts" object under the key shown:\n'
                + lines + "\n"
                + voice + " The posts are separate from the metadata: never put "
                "hashtags or emoji in the title, caption or keywords. Where a "
                "location is given above, use it in the posts too. Do not "
                "invent anything that isn't shown or given, such as how long "
                "something took, what happened before or after, or anything "
                "about the photographer's experience."
            )

        # Final instructions. Anti-confabulation: small vision models will
        # happily invent a plausible-but-wrong proper noun to fill a gap, so
        # they may only name specifics given above or legible in the image.
        if 'anti_confabulation' in self.prompt_skills:
            parts.append(self.prompt_skills['anti_confabulation'])

        posts_fmt = ('"posts": {'
                     + ", ".join(f'"{pid}": "..."' for pid in self.post_targets)
                     + "}")
        if self.posts_only:
            fmt = "{" + posts_fmt + "}"
        else:
            examples = {
                "title": '"title": "Short descriptive title"',
                "caption": '"caption": "Detailed description of the image in 1-3 sentences"',
                "keywords": '"keywords": ["keyword1", "keyword2", "keyword3"]',
            }
            items = [examples[name] for name in self._wanted_fields()]
            if self.post_targets:
                items.append(posts_fmt)
            fmt = "{" + ", ".join(items) + "}"
        if 'output_format' in self.prompt_skills:
            parts.append(
                self._skill('output_format', format=fmt))

        return "\n\n".join(p.strip() for p in parts if p.strip())

    def _clean_keywords(self, raw, extra_keywords=None):
        """Normalise the model's keywords.

        - Snap to the user's exact vocabulary spelling: if a generated keyword
          matches a vocabulary term case-insensitively, use the vocabulary's
          spelling verbatim. This stops Lightroom (which matches keywords as
          case-sensitive strings) treating "sunset" as a new keyword separate
          from your existing "Sunset".
        - Drop blanks and case-insensitive duplicates, keeping first order.
        """
        canon = {v.strip().lower(): v.strip()
                 for v in self.keywords_list if v and v.strip()}
        out, seen = [], set()
        for kw in raw:
            # A model may return a numeric keyword (e.g. a year) as a JSON
            # number — coerce to str so .strip()/.lower() are safe.
            kw = str(kw).strip() if kw is not None else ""
            if not kw:
                continue
            final = canon.get(kw.lower(), kw)
            key = final.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(final)
        # Add extra keywords (like face tags) if they aren't already present
        if extra_keywords:
            for kw in extra_keywords:
                if kw.lower() not in seen:
                    seen.add(kw.lower())
                    out.append(kw)
        self._local.new_words = []
        if self.keyword_tree:
            out, unmatched = self.keyword_tree.apply(out, self.strict_keywords)
            if self.strict_keywords:
                self._local.new_words = [word for word, _ in unmatched]
            for word, meanings in unmatched:
                key = word.lower()
                if meanings:
                    key += f" (could be {' or '.join(meanings)})"
                with self._lock:
                    self._unmatched[key] = self._unmatched.get(key, 0) + 1
        return out

    def _log_unmatched(self):
        """List the words the Lightroom keyword list didn't cover."""
        if not self._unmatched:
            return
        ranked = sorted(self._unmatched.items(), key=lambda kv: (-kv[1], kv[0]))
        action = "left out" if self.strict_keywords else "kept as new keywords"
        self.log_message.emit(
            f"Not matched to your Lightroom keywords ({action}):\n"
            + "\n".join(f"  {word} × {n}" for word, n in ranked)
            + "\nTo add some to your list: Keywords tab → Review New Keywords")

    # ── Response parsing (tolerant of small-model malformations) ──

    @staticmethod
    def _json_candidates(text):
        """Yield every brace-balanced {...} substring in a model response, in
        order. A ```json fenced block (if any) is tried first. Scanning all
        objects — not just the first '{' — means a stray brace in a 'thinking'
        preamble can't hide the real JSON that follows."""
        if not text:
            return
        seen = set()

        def scan(s):
            i, n = 0, len(s)
            while i < n:
                if s[i] != "{":
                    i += 1
                    continue
                depth, in_str, esc = 0, False, False
                for j in range(i, n):
                    c = s[j]
                    if in_str:
                        if esc:
                            esc = False
                        elif c == "\\":
                            esc = True
                        elif c == '"':
                            in_str = False
                    elif c == '"':
                        in_str = True
                    elif c == "{":
                        depth += 1
                    elif c == "}":
                        depth -= 1
                        if depth == 0:
                            cand = s[i:j + 1]
                            if cand not in seen:
                                seen.add(cand)
                                yield cand
                            i = j + 1
                            break
                else:
                    # Unbalanced from here (truncated) — last resort span
                    end = s.rfind("}")
                    if end > i:
                        cand = s[i:end + 1]
                        if cand not in seen:
                            seen.add(cand)
                            yield cand
                    return
        s = text.strip()
        m = re.search(r"```(?:json)?\s*(.*?)```", s, re.DOTALL)
        if m:
            yield from scan(m.group(1).strip())
        yield from scan(s)

    @staticmethod
    def _repair_json(candidate, quote_bare_arrays=False):
        """Conservative structural cleanups for near-JSON. Removes
        comments/trailing commas and normalises smart quotes. With
        quote_bare_arrays, also quotes bare words in an unquoted list
        (e.g. [gulls, beach] -> ["gulls","beach"]) — last-resort only, as it
        can touch bracketed text, so it runs after safer attempts fail."""
        t = candidate
        t = re.sub(r"/\*.*?\*/", "", t, flags=re.DOTALL)   # /* block */ comments
        t = re.sub(r"(?m)//.*$", "", t)                     # // line comments
        t = (t.replace("“", '"').replace("”", '"')  # smart double quotes
              .replace("‘", "'").replace("’", "'"))  # smart single quotes
        t = re.sub(r",(\s*[}\]])", r"\1", t)                # trailing commas
        if quote_bare_arrays:
            def _q(m):
                inner = m.group(1).strip()
                if not inner:
                    return "[]"
                parts = [p.strip().replace('"', "") for p in inner.split(",")]
                return "[" + ",".join(f'"{p}"' for p in parts if p) + "]"
            # Only arrays with no quotes/braces inside (untouched if already valid)
            t = re.sub(r"\[([^\[\]{}\"]*?)\]", _q, t)
        return t

    def _parse_response(self, response_text):
        """Return a {title, caption, keywords} dict from a model response, or
        None. Tolerant: for each brace-balanced candidate, try strict JSON,
        then structural repair, then a Python-literal fallback (single-quoted
        dicts), then a bare-array repair. Prefer a dict that looks like our
        metadata (has title/caption/keywords)."""
        import ast
        fallback = None
        for candidate in self._json_candidates(response_text):
            attempts = [
                lambda c=candidate: json.loads(c),
                lambda c=candidate: json.loads(self._repair_json(c)),
                lambda c=candidate: ast.literal_eval(c),
                lambda c=candidate: json.loads(
                    self._repair_json(c, quote_bare_arrays=True)),
            ]
            for attempt in attempts:
                try:
                    data = attempt()
                except Exception:
                    continue
                if isinstance(data, dict):
                    if any(k in data for k in ("title", "caption", "keywords")):
                        return data
                    if fallback is None:
                        fallback = data
        return fallback

    # JSON schema for structured output (LM Studio / OpenAI json_schema mode).
    # Grammar-constrains decoding so the model can only emit this shape — this
    # is what stops smaller models "thinking out loud" in prose instead of
    # returning JSON. The tolerant parser stays as a secondary safety net.
    _JSON_SCHEMA = {
        "name": "photo_metadata",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "caption": {"type": "string"},
                "keywords": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["title", "caption", "keywords"],
        },
    }

    def _check_speed(self):
        """Log a one-off warning when generation is crawling. That almost
        always means the model doesn't fit in memory, which is otherwise
        invisible: nothing errors, it just takes a minute per photo."""
        if OllamaWorker._slow_warned or not self._last_rate:
            return
        tokens, secs = self._last_rate
        if tokens < self._SLOW_MIN_TOKENS or secs <= 0:
            return
        # Photos generated at once share the computer, so each is slower
        rate = tokens / secs * self._at_once
        if rate >= self._SLOW_TOKENS_PER_SEC:
            return
        OllamaWorker._slow_warned = True
        self.log_message.emit(
            f"Slow generation: {rate:.1f} tokens a second. That usually means "
            f"the model ({self.model}) is too large for the memory available, "
            "so parts of it are read back from disk as it runs. A smaller model "
            "will be several times faster; Recommend Model suggests one that "
            "fits this computer."
        )

    def _request_kwargs(self):
        """Timeout, plus the API key header when there is a key."""
        kwargs = {"timeout": self.timeout}
        if self.api_key:
            kwargs["headers"] = {"Authorization": f"Bearer {self.api_key}"}
        return kwargs

    def _schema(self):
        """The structured-output schema for this run. Identical to the base
        schema unless fields were switched off or posts were asked for, so the
        default path is unchanged; with posts, each requested platform becomes
        a required string."""
        wanted = [] if self.posts_only else self._wanted_fields()
        if not self.post_targets and len(wanted) == len(self._FIELDS):
            return self._JSON_SCHEMA
        sch = copy.deepcopy(self._JSON_SCHEMA)
        base = sch["schema"]["properties"]
        props = {name: base[name] for name in wanted}
        if self.post_targets:
            props["posts"] = {
                "type": "object",
                "properties": {pid: {"type": "string"} for pid in self.post_targets},
                "required": list(self.post_targets),
            }
        sch["schema"]["properties"] = props
        sch["schema"]["required"] = list(props)
        return sch

    _SYSTEM = ("You are a photo metadata generator. Output ONLY a valid JSON "
               "object — no reasoning, no explanation, no markdown, no text "
               "before or after the JSON.")

    def ask(self, prompt, system, schema):
        """A question without a photo. Returns the model's text."""
        call = (self._call_ollama if self.backend == "ollama"
                else self._call_openai)
        return call(None, prompt, system=system, schema=schema)

    def _call_ollama(self, img_b64, full_prompt, system=None, schema=None):
        """Ollama /api/chat format."""
        kwargs = self._request_kwargs()
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": system or self._SYSTEM,
                },
                {
                    "role": "user",
                    "content": full_prompt,
                    **({"images": [img_b64]} if img_b64 else {}),
                }
            ],
            "stream": False,
            # Constrain output to our schema (Ollama structured outputs). Stops
            # the model returning a prose/bulleted plan instead of JSON.
            "format": (schema or self._schema())["schema"],
            "options": {
                "temperature": 0.3,
                "num_predict": self._token_budget(),
            },
            # Ollama's switch for the same problem the OpenAI path solves with
            # reasoning_effort: stop the model burning num_predict on a
            # reasoning pass before it writes any JSON.
            "think": False,
        }
        url = f"{self.ollama_url}/api/chat"
        started = time.monotonic()
        resp = requests.post(url, json=payload, **kwargs)
        # Fall back gracefully if the server rejects the schema in `format`
        # (older Ollama): retry with plain "json", then with no constraint.
        if resp.status_code >= 400:
            payload["format"] = "json"
            resp = requests.post(url, json=payload, **kwargs)
            if resp.status_code >= 400:
                payload.pop("format", None)
                resp = requests.post(url, json=payload, **kwargs)
        resp.raise_for_status()
        body = resp.json()
        # Ollama reports generation time itself; fall back to wall time.
        tokens = body.get("eval_count") or 0
        secs = (body.get("eval_duration") or 0) / 1e9 or (time.monotonic() - started)
        self._last_rate = (tokens, secs)
        return body.get("message", {}).get("content", "")

    def _call_openai(self, img_b64, full_prompt, system=None, schema=None):
        """LM Studio / OpenAI-compatible chat format with vision."""
        kwargs = self._request_kwargs()
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": system or self._SYSTEM,
                },
                {
                    "role": "user",
                    "content": full_prompt if not img_b64 else [
                        {"type": "text", "text": full_prompt},
                        {"type": "image_url", "image_url": {
                            "url": f"data:image/jpeg;base64,{img_b64}"
                        }},
                    ],
                }
            ],
            "temperature": 0.3,
            "max_tokens": self._token_budget(),
            "stream": False,
            "think": False,
            # Turn off "thinking". Reasoning models (Gemma 4 et al) spend their
            # whole token budget on a reasoning pass before emitting any answer
            # — measured at 840-1200 reasoning tokens for one photo, which
            # overruns max_tokens and truncates the JSON mid-write. This flag
            # takes a request from ~1400 completion tokens to ~140. `think` is
            # the Ollama spelling and is ignored here; this is the OpenAI one.
            "reasoning_effort": "none",
            # Structured output — LM Studio grammar-constrains the model to
            # this schema, so it can't return a prose/bulleted plan. (LM Studio
            # wants json_schema, not the OpenAI json_object type.)
            "response_format": {
                "type": "json_schema",
                "json_schema": schema or self._schema(),
            },
        }
        url = f"{self.ollama_url}/v1/chat/completions"
        started = time.monotonic()
        resp = requests.post(url, json=payload, **kwargs)
        # Drop optional params one at a time if the backend rejects them, so an
        # older or stricter server still works rather than failing outright.
        for param in ("reasoning_effort", "response_format"):
            if resp.status_code == 400 and param in resp.text and param in payload:
                payload.pop(param, None)
                resp = requests.post(url, json=payload, **kwargs)
        resp.raise_for_status()
        body = resp.json()
        # The OpenAI endpoint has no timing, so rate over the whole request.
        self._last_rate = (((body.get("usage") or {}).get("completion_tokens") or 0),
                           time.monotonic() - started)
        choice = (body.get("choices") or [{}])[0]
        msg = choice.get("message", {}) or {}
        content = (msg.get("content") or "").strip()
        # A reasoning model that ran out of budget mid-thought leaves `content`
        # empty and its scratchpad in `reasoning_content`. Returning that prose
        # gets reported as "not valid JSON", which sends people off tuning the
        # model when the real cause is the token ceiling — so say so plainly.
        if not content and choice.get("finish_reason") == "length":
            raise RuntimeError(
                "ran out of tokens before finishing — raise Response length "
                "in Settings (the model spent the budget on reasoning)"
            )
        return content or msg.get("reasoning_content", "")

    def _reads_for_prompt(self):
        """The metadata reads that preparing a photo will need."""
        reads = [_KEYWORDS_ARGS]
        if self.use_face_tags:
            reads.append(_FACES_ARGS)
        if self.describe_people:
            reads.append(_PERSONS_ARGS)
        if self.gps_lookup and (self.gps_overwrite or not self.has_manual_location):
            reads += [_LOCATION_ARGS, _GPS_ARGS]
        if self.exif_date and not self.has_manual_date:
            reads.append(_DATE_ARGS)
        return reads

    def _prepare(self, photo):
        """Everything one photo's model call needs. Runs while the model works
        on an earlier photo. Returns (image, prompt, face tags, seconds)."""
        started = time.monotonic()
        img_b64 = self._encode_image(photo.filepath)
        with read_together(photo.filepath, self._reads_for_prompt()):
            face_tags = (MetadataWriter.read_face_tags(photo.filepath)
                         if self.use_face_tags else [])
            prompt = self._build_prompt(photo=photo, face_tags=face_tags)
        return img_b64, prompt, face_tags, time.monotonic() - started

    def _generate_one(self, i, photo, prepared, photo_start, call_fn):
        """Generate and report one photo. Returns the seconds it took as
        (total, preparing, waiting for that, model), or None if it failed.
        Runs on several threads at once when `parallel` > 1."""
        img_b64, full_prompt, face_tags, preparing = prepared
        waited = time.monotonic() - photo_start
        model_time = 0.0
        name = f"{photo.filename}: " if self._at_once > 1 else ""

        def log(message):
            self.log_message.emit(name + message)

        # Call the AI model with current image
        try:
            log(f"Sending to {self.model}...")
            # Call the model, retrying once if it returns nothing usable.
            meta = None
            last_reason = "no response"
            for attempt in range(2):
                if self._cancelled:
                    break
                if attempt > 0:
                    # Retrying with the identical budget just reproduces
                    # a truncated answer, so give the retry more room.
                    self._local.budget_factor = 2
                    log(
                        "Empty/unparseable response — retrying with a "
                        f"larger token budget ({self._token_budget()})..."
                    )
                call_start = time.monotonic()
                try:
                    response_text = call_fn(img_b64, full_prompt)
                except RuntimeError as e:
                    last_reason = str(e)
                    log(f"Model call failed: {e}")
                    continue
                finally:
                    self._local.budget_factor = 1
                    model_time += time.monotonic() - call_start
                log(
                    f"Response received ({len(response_text)} chars)"
                )

                if not (response_text or "").strip():
                    last_reason = "the model returned an empty response"
                    continue

                data = self._parse_response(response_text)
                if data is None:
                    last_reason = "the response wasn't valid JSON"
                    # Log the raw response so a failure is diagnosable
                    snippet = response_text.strip().replace("\n", " ")
                    if len(snippet) > 800:
                        snippet = snippet[:800] + "…"
                    log(f"Raw response was: {snippet}")
                    continue

                posts = {}
                raw_posts = data.get("posts")
                if isinstance(raw_posts, dict):
                    for pid in self.post_targets:
                        val = raw_posts.get(pid)
                        if val is not None and str(val).strip():
                            posts[pid] = str(val).strip()
                if self.posts_only and not posts:
                    last_reason = "the response had no posts in it"
                    continue
                missing = [POST_TARGET_LABELS[pid] for pid in self.post_targets
                           if pid not in posts]
                if missing:
                    log(
                        f"No post returned for: {', '.join(missing)}")
                if self.posts_only:
                    meta = PhotoMetadata(posts=posts)
                else:
                    meta = PhotoMetadata(
                        title=str(data.get("title") or "").strip()
                        if self.generate_title else "",
                        caption=str(data.get("caption") or "").strip()
                        if self.generate_caption else "",
                        keywords=self._clean_keywords(
                            data.get("keywords") or [],
                            extra_keywords=face_tags)
                        if self.generate_keywords else [],
                        # Set by _clean_keywords, just above
                        new_words=self._local.new_words
                        if self.generate_keywords else [],
                        posts=posts,
                        skipped_fields=self._unwanted_fields(),
                    )
                    if (self.strict_keywords and not meta.keywords
                            and self.generate_keywords
                            and (data.get("keywords") or face_tags)):
                        # Nothing matched. Don't let the write blank
                        # the keywords already in the file.
                        meta.skipped_fields.append("keywords")
                self._check_speed()
                break

            if meta is None:
                raise ValueError(
                    f"Couldn't read metadata — {last_reason}. "
                    f"Try a different model, or increase Keyword density."
                )

            if not self.posts_only:
                self._apply_existing_text(photo, meta)

            elapsed = time.monotonic() - photo_start
            self.result.emit(i, meta)
            self.log_message.emit(
                f"Done: {photo.filename} in {format_seconds(elapsed)} "
                f"(AI model {format_seconds(model_time)}, "
                f"prepared in {format_seconds(preparing)}, "
                f"{format_seconds(waited)} of it waited for)")
            return elapsed, preparing, waited, model_time

        except requests.exceptions.ConnectionError:
            log("Connection failed — is your AI backend running?")
            self.result.emit(i, "Cannot connect to AI backend. Check the URL and that it's running.")
        except Exception as e:
            tb_str = traceback.format_exc()
            self.log_message.emit(f"Error processing {photo.filename}:\n{tb_str}")
            self.result.emit(i, f"Error: {e}")
        return None

    def run(self):
        from collections import deque
        from concurrent.futures import ThreadPoolExecutor

        if self.backend == "ollama":
            call_fn = self._call_ollama
        else: # openai or openai_api
            call_fn = self._call_openai

        # Build list of pending photo indices. Writing posts on demand runs on
        # photos that are already done — that's the point of it.
        pending = [(i, photo) for i, photo in enumerate(self.photos)
                   if self.posts_only or photo.status != "done"]
        if self.force_paths:  # only the photos asked for
            pending = [(i, p) for i, p in pending
                       if p.filepath in self.force_paths]
        if pending and self.skip_complete:
            self.log_message.emit(
                "Checking for photos that already have a title, caption "
                "and keywords...")
            complete = MetadataWriter.find_complete(
                [p.filepath for _, p in pending
                 if p.filepath not in self.force_paths],
                self.use_sidecar, self.adobe_naming)
            if complete:
                for i, photo in pending:
                    if photo.filepath in complete:
                        self.progress.emit(i, "skipped")
                pending = [(i, p) for i, p in pending
                           if p.filepath not in complete]
                self.log_message.emit(
                    f"Skipped {len(complete)} photo"
                    f"{'s' if len(complete) != 1 else ''} that already "
                    "had a title, caption and keywords")
        if not pending or self._cancelled:
            self.finished_all.emit()
            return

        batch_start = time.monotonic()
        timings = []  # (total, preparing, waiting for that, model) per photo
        waiting = iter(pending)
        ready = deque()  # (index, photo, what is being prepared for it)

        def prepare_next(encoder):
            for i, photo in waiting:
                self.progress.emit(i, "processing")
                self.log_message.emit(f"Processing: {photo.filename}")
                ready.append(
                    (i, photo, encoder.submit(self._prepare, photo)))
                break

        def work(encoder):
            """Generate photos one after another until none are left."""
            while True:
                with self._lock:
                    if self._cancelled or not ready:
                        return
                    i, photo, job = ready.popleft()
                    # Prepare another photo while the model works on this one
                    prepare_next(encoder)
                photo_start = time.monotonic()
                try:
                    prepared = job.result()
                except Exception as e:
                    self.log_message.emit(f"Error: {e}")
                    self.result.emit(i, str(e))
                    continue
                timing = self._generate_one(
                    i, photo, prepared, photo_start, call_fn)
                if timing:
                    with self._lock:
                        timings.append(timing)

        count = self._at_once = min(self.parallel, len(pending))
        with ThreadPoolExecutor(max_workers=min(count, 4)) as encoder:
            for _ in range(count):
                prepare_next(encoder)
            if count == 1:
                work(encoder)
            else:
                self.log_message.emit(f"Generating {count} photos at a time")
                with ThreadPoolExecutor(max_workers=count) as pool:
                    for job in [pool.submit(work, encoder) for _ in range(count)]:
                        job.result()
            for i, _, job in ready:  # stopped before these were sent
                job.cancel()
                self.progress.emit(i, "pending")

        self._log_unmatched()

        # Batch timing summary (read by the UI in _on_finished)
        self.batch_total_time = time.monotonic() - batch_start
        self.batch_processed = len(timings)
        self.batch_avg_time = (
            0.0 if not timings
            # Overlapping photos: what counts is how often one is finished
            else self.batch_total_time / len(timings) if count > 1
            else sum(t[0] for t in timings) / len(timings)
        )
        if self.batch_processed:
            self.log_message.emit(
                f"Batch complete: {self.batch_processed} photos in "
                f"{format_seconds(self.batch_total_time)}, "
                f"average {format_seconds(self.batch_avg_time)} per photo"
            )
            _, preparing, waited, model = (
                format_seconds(sum(part) / len(timings)) for part in zip(*timings))
            self.log_message.emit(
                f"On average: AI model {model}, prepared in {preparing}, "
                f"{waited} of it waited for")

        self.finished_all.emit()


# ─────────────────────────────────────────────────────────
# File loader worker thread (performance: no thumbnails at load time)
# ─────────────────────────────────────────────────────────

class FileLoaderWorker(QThread):
    """Loads photo files in background without generating thumbnails."""
    progress = Signal(int, int)  # current, total
    finished_loading = Signal(list)  # list of PhotoItem

    def __init__(self, filepaths):
        super().__init__()
        self.filepaths = filepaths

    def run(self):
        items = []
        total = len(self.filepaths)
        for i, fp in enumerate(self.filepaths):
            items.append(PhotoItem(filepath=fp, filename=os.path.basename(fp)))
            if (i + 1) % 50 == 0 or i == total - 1:
                self.progress.emit(i + 1, total)
        self.finished_loading.emit(items)


# ─────────────────────────────────────────────────────────
# Metadata writer (ExifTool)
# ─────────────────────────────────────────────────────────

class MetadataWriter:
    """Writes IPTC and XMP metadata using exiftool."""

    # Common install locations on macOS (PATH is restricted inside .app bundles)
    _EXIFTOOL_PATHS_MAC = [
        "/usr/local/bin/exiftool",      # ExifTool official .pkg installer
        "/opt/homebrew/bin/exiftool",   # Homebrew (Apple Silicon)
        "/usr/local/opt/exiftool/bin/exiftool",  # old Homebrew Intel
        "/opt/local/bin/exiftool",      # MacPorts
    ]

    # Common install locations on Windows
    _EXIFTOOL_PATHS_WIN = [
        r"C:\Windows\exiftool.exe",
        r"C:\Program Files\ExifTool\exiftool.exe",
        r"C:\Program Files (x86)\ExifTool\exiftool.exe",
    ]

    @staticmethod
    def find_exiftool():
        """Return the path to exiftool, or None if not found."""
        exe = "exiftool.exe" if sys.platform == "win32" else "exiftool"

        # In a frozen build, ExifTool ships next to the app executable
        if getattr(sys, 'frozen', False):
            exedir = os.path.dirname(sys.executable)
            bundled = os.path.join(exedir, exe)
            if os.path.isfile(bundled):
                return bundled

        # Fallback: PyInstaller _MEIPASS (onefile builds / bundled data)
        meipass = getattr(sys, '_MEIPASS', None)
        if meipass:
            bundled = os.path.join(meipass, exe)
            if os.path.isfile(bundled):
                return bundled

        # Check next to this script (dev / source installs)
        script_dir = os.path.dirname(os.path.abspath(__file__))
        local_exe = os.path.join(script_dir, exe)
        if os.path.isfile(local_exe):
            return local_exe

        found = shutil.which("exiftool")
        if found:
            return found

        paths = (MetadataWriter._EXIFTOOL_PATHS_WIN if sys.platform == "win32"
                 else MetadataWriter._EXIFTOOL_PATHS_MAC)
        for path in paths:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
        return None

    @staticmethod
    def check_exiftool():
        return MetadataWriter.find_exiftool() is not None

    @staticmethod
    def _norm_keywords(kws):
        """Coerce a keyword list to clean, non-empty strings. Guards the write
        path against numeric keywords (e.g. a year), which arrive as ints from
        ExifTool's JSON or a model response and would break .lower()/.strip()."""
        return [str(k).strip() for k in (kws or [])
                if k is not None and str(k).strip()]

    @staticmethod
    def _keyword_pairs(metadata):
        """(plain name, hierarchical path) for each keyword to write."""
        if metadata.keyword_pairs is not None:
            return metadata.keyword_pairs
        return [(k, k) for k in MetadataWriter._norm_keywords(metadata.keywords)]

    @staticmethod
    def _append_keyword_args(tag, pairs, existing):
        """Arguments that add keywords to a file that keeps its own. tag is
        the plain XMP tag. A keyword the file already has still gets its
        hierarchical path, in place of an entry without one."""
        have = {k.lower() for k in existing}
        hier = "-XMP-lr:HierarchicalSubject"
        args = []
        for name, path in pairs:
            new = name.lower() not in have
            if new:
                args.append(f"{tag}+={name}")
            if path != name:
                # -= first, so a path that's already there isn't doubled
                args += [f"{hier}-={name}", f"{hier}-={path}", f"{hier}+={path}"]
            elif new:
                args.append(f"{hier}+={name}")
        return args

    @staticmethod
    def read_existing_metadata(filepath, strict=False):
        """Read existing title, caption, keywords across IPTC, XMP and EXIF.

        Checking all carriers (not just IPTC) means the skip/append logic works
        regardless of where the existing tool stored them — e.g. Photo Mechanic
        and Lightroom often write the caption to XMP dc:description, not just
        IPTC:Caption-Abstract.

        strict raises if the file can't be read, so a write that must preserve
        existing text never mistakes a failed read for an empty field.
        """
        try:
            exiftool = MetadataWriter.find_exiftool() or "exiftool"
            result = _run(
                [exiftool, "-j", *MetadataWriter._READ_TAGS, filepath],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode == 0:
                # Numbers stay as text: an ID like 2024.10 isn't 2024.1
                data = json.loads(result.stdout, parse_int=str, parse_float=str)
                if data:
                    return MetadataWriter._parse_entry(data[0])
            elif strict:
                raise RuntimeError(result.stderr or "ExifTool failed")
        except Exception as e:
            if strict:
                raise RuntimeError(f"couldn't read existing metadata: {e}")
        return "", "", []

    _READ_TAGS = ["-IPTC:ObjectName", "-XMP:Title",
                  "-IPTC:Caption-Abstract", "-XMP:Description",
                  "-EXIF:ImageDescription", "-IPTC:Keywords", "-XMP:Subject"]

    @staticmethod
    def _parse_entry(entry):
        """(title, caption, keywords) from one ExifTool -j entry."""
        title = MetadataWriter._first_text(entry, ("ObjectName", "Title"))
        caption = MetadataWriter._first_text(
            entry, ("Caption-Abstract", "Description", "ImageDescription"),
            title=title)
        keywords = entry.get("Keywords")
        if not keywords:
            keywords = entry.get("Subject") or []
        # ExifTool -j returns a purely-numeric keyword (e.g. a year like 2025)
        # as a JSON number, and a single value isn't a list. Normalise to a
        # list of non-empty strings so callers can safely call .lower()/.strip()
        # on every element.
        if not isinstance(keywords, list):
            keywords = [keywords]
        keywords = [str(k).strip() for k in keywords
                    if k is not None and str(k).strip()]
        return title, caption, keywords

    @staticmethod
    def read_many(filepaths, use_sidecar=False, adobe_naming=False, chunk=50,
                  cancelled=lambda: False):
        """{photo: [(title, caption, keywords) or None if unreadable, for each
        file a write would look in: a RAW's sidecar first, then the RAW]}.
        Reads many files per ExifTool call, because a folder can hold
        thousands."""
        key = lambda f: os.path.normcase(os.path.abspath(str(f)))
        sources = {}  # photo -> files to read, most important first
        for fp in filepaths:
            files = []
            if use_sidecar and Path(fp).suffix.lower() in RAW_EXTENSIONS:
                xmp_path = MetadataWriter._sidecar_path(fp, adobe_naming)
                if xmp_path.exists():
                    files.append(str(xmp_path))
            files.append(str(fp))
            sources[fp] = files
        wanted = [f for files in sources.values() for f in files]
        found = {}
        exiftool = MetadataWriter.find_exiftool() or "exiftool"
        for start in range(0, len(wanted), chunk):
            if cancelled():
                break
            part = wanted[start:start + chunk]
            try:
                result = _run([exiftool, "-j", "-Error",
                               *MetadataWriter._READ_TAGS, *part],
                              capture_output=True, text=True, timeout=120)
                data = json.loads(result.stdout or "[]",
                                  parse_int=str, parse_float=str)
            except Exception:
                continue
            for entry in data:
                if "Error" not in entry:
                    found[key(entry.get("SourceFile", ""))] = \
                        MetadataWriter._parse_entry(entry)
        return {fp: [found.get(key(f)) for f in files]
                for fp, files in sources.items()}

    @staticmethod
    def _merge_text(reads):
        """(title, caption) from what read_many found for one photo."""
        title = caption = ""
        for t, c, _ in filter(None, reads):
            title, caption = title or t, caption or c
        return title, caption

    @staticmethod
    def find_complete(filepaths, use_sidecar=False, adobe_naming=False,
                      chunk=50):
        """The files that already have a title, a caption and keywords. Camera
        text in the caption field doesn't count."""
        complete = set()
        for fp, reads in MetadataWriter.read_many(
                filepaths, use_sidecar, adobe_naming, chunk).items():
            title, caption = MetadataWriter._merge_text(reads)
            if title and caption and any(r[2] for r in reads if r):
                complete.add(fp)
        return complete

    @staticmethod
    def preview(metadata, reads, append_keywords=False, title_mode="replace",
                caption_mode="replace"):
        """((title, caption, keywords) in the file now, and after a write), or
        None if a file couldn't be read. reads comes from read_many. Follows
        the same rules as _embedded_args and _write_sidecar."""
        if None in reads:
            return None
        title, caption = MetadataWriter._merge_text(reads)
        before = title, caption, reads[0][2]  # a sidecar's keywords, if any
        meta = copy.copy(metadata)  # text_to_write notes what it wrote
        new_title = text_to_write("title", meta, title, title_mode)
        new_caption = text_to_write("caption", meta, caption, caption_mode)
        keywords = list(dict.fromkeys(
            name for name, _ in MetadataWriter._keyword_pairs(meta)))
        if append_keywords or meta.leaves_alone("keywords"):
            have = {k.lower() for k in before[2]}
            keywords = before[2] + [k for k in keywords if k.lower() not in have]
        return before, (title if new_title is None else new_title,
                        caption if new_caption is None else new_caption,
                        keywords)

    @staticmethod
    def _first_text(entry, tags, title=None):
        """First tag holding real text. For captions (title given), camera
        boilerplate and a bare copy of the title don't count."""
        values = []
        for tag in tags:
            value = entry.get(tag)
            text = "" if value is None else str(value).strip()
            if text and title is not None and (
                    CAMERA_DESCRIPTION_RE.fullmatch(text)
                    or same_text(text, title)):
                continue
            if text:
                values.append(text)
        if not values:
            return ""
        first = values[0]
        # IPTC cuts titles at 64 bytes and captions at 2000, so use the full
        # version when another field has it.
        if len(first.encode("utf-8")) >= 60:
            for other in values[1:]:
                if len(other) > len(first) and other.startswith(first[:-2]):
                    return other
        return first

    @staticmethod
    def _sidecar_path(raw_path, adobe_naming=False):
        """The XMP sidecar to write for a RAW file."""
        adobe = Path(raw_path).with_suffix(".xmp")
        full = Path(str(raw_path) + ".xmp")
        xmp_path, other = (adobe, full) if adobe_naming else (full, adobe)
        # If a sidecar already exists under the OTHER naming convention, write
        # to that one instead of creating a second file. Two sidecars for one
        # RAW means the cataloguer keeps reading its own and never sees what we
        # wrote — and any rating/label living in it gets stranded.
        if not xmp_path.exists() and other.exists():
            return other
        return xmp_path

    @staticmethod
    def read_existing_text(filepath, use_sidecar=False, adobe_naming=False,
                           strict=False):
        """Existing (title, caption) as a write would find them: for a RAW
        with a sidecar, the sidecar first, then the RAW itself."""
        title = caption = ""
        if use_sidecar and Path(filepath).suffix.lower() in RAW_EXTENSIONS:
            xmp_path = MetadataWriter._sidecar_path(filepath, adobe_naming)
            if xmp_path.exists():
                title, caption, _ = MetadataWriter.read_existing_metadata(
                    str(xmp_path), strict=strict)
        if not (title and caption):
            t, c, _ = MetadataWriter.read_existing_metadata(
                str(filepath), strict=strict)
            title, caption = title or t, caption or c
        return title, caption

    @staticmethod
    def _sidecar_paths(filepath):
        """Existing XMP sidecars for a file — both naming conventions."""
        paths = []
        base = os.path.splitext(str(filepath))[0]
        for cand in (base + ".xmp", str(filepath) + ".xmp"):
            if os.path.isfile(cand) and cand not in paths:
                paths.append(cand)
        return paths

    @staticmethod
    def read_persons(filepath):
        """Names of people already tagged on the image, read from the file AND
        any co-located XMP sidecar (HEIC/RAW often keep them there). Sources:
        Excire FaceTags, IPTC PersonInImage, MWG face-region names. Returns []
        when nothing is found. Based on @Boui3D's reference in issue #9."""
        try:
            targets = [str(filepath)] + MetadataWriter._sidecar_paths(filepath)
            names, seen = [], set()
            for tgt in targets:
                try:
                    entry = _exif_entry(_PERSONS_ARGS, tgt)
                except ValueError:  # not JSON
                    continue
                for key in ("FaceTags", "PersonInImage", "RegionName"):
                    val = entry.get(key, "")
                    if val and not isinstance(val, list):
                        val = [str(val)]
                    if isinstance(val, list):
                        val = ", ".join(str(x) for x in val)
                    for n in (x.strip() for x in str(val).split(",") if x.strip()):
                        if n.lower() not in seen:
                            seen.add(n.lower())
                            names.append(n)
            return names
        except Exception:
            return []

    @staticmethod
    def read_keywords(filepath):
        """Keyword / subject tags already on the image (and any co-located XMP
        sidecar) — e.g. species names written by a specialist tagger like
        SuperPicky (birds), or place/event tags. Weaving these into the prompt
        lets the caption use the real subject ('a Superb Fairywren' instead of
        'a small bird'), which local generalist vision models can't identify on
        their own. Returns [] when nothing is found."""
        try:
            targets = [str(filepath)] + MetadataWriter._sidecar_paths(filepath)
            tags, seen = [], set()
            for tgt in targets:
                try:
                    entry = _exif_entry(_KEYWORDS_ARGS, tgt)
                except ValueError:  # not JSON
                    continue
                for key in ("Keywords", "Subject", "HierarchicalSubject"):
                    val = entry.get(key, "")
                    if val and not isinstance(val, list):
                        val = [str(val)]
                    if isinstance(val, list):
                        val = "\n".join(str(x) for x in val)
                    for t in (x.strip() for x in str(val).split("\n") if x.strip()):
                        # A hierarchical tag is "Places|Australia|Gerroa" —
                        # the leaf is the useful part for prompt context.
                        if key == "HierarchicalSubject" and "|" in t:
                            t = t.rsplit("|", 1)[-1].strip()
                        if t and t.lower() not in seen:
                            seen.add(t.lower())
                            tags.append(t)
            return tags
        except Exception:
            return []

    @staticmethod
    def read_face_tags(filepath: str) -> list[str]:
        """Person names from the face regions (mwg-rs) in a photo and any
        co-located XMP sidecar, where RAW files keep them."""
        names = []
        for tgt in [str(filepath)] + MetadataWriter._sidecar_paths(filepath):
            try:
                info = _exif_entry(_FACES_ARGS, tgt).get("RegionInfo") or {}
                regions = info.get("RegionList") or []
                # A single region can be a dict rather than a list of them
                for region in regions if isinstance(regions, list) else [regions]:
                    name = region.get("Name")
                    if name and str(name).strip():
                        names.append(str(name).strip())
            except Exception:
                continue
        return list(dict.fromkeys(names))  # Deduplicate

    @staticmethod
    def _embedded_args(filepath, metadata, backup=True, append_keywords=False,
                       title_mode="replace", caption_mode="replace"):
        """ExifTool arguments that write the title, caption and keywords into
        one file. Every embedded write goes through here, so a fix to one
        can't miss the others."""
        # Keywords that weren't generated: "append nothing" keeps what's there
        append_keywords = append_keywords or metadata.leaves_alone("keywords")
        args = []
        if not backup:
            args.append("-overwrite_original")

        # Mark the IPTC block as UTF-8 so accented keywords (e.g. "Château de
        # Chenonceau") survive. Without this, exiftool falls back to Latin-1
        # and readers like Lightroom show a "?" for the accented characters.
        # Copying the file's own IPTC first re-encodes what's already there;
        # otherwise an existing accented city or byline would be garbled.
        # Keywords stay out of the copy because they are rebuilt below.
        args += ["-tagsFromFile", "@", "-iptc:all", "--iptc:Keywords",
                 "-codedcharacterset=utf8"]

        # Check existing metadata if we need to keep it or add to it
        title, caption, existing_keywords = "", "", []
        if append_keywords or title_mode != "replace" or caption_mode != "replace":
            title, caption, existing_keywords = \
                MetadataWriter.read_existing_metadata(filepath, strict=True)

        text = text_to_write("title", metadata, title, title_mode)
        if text is not None:
            args.append(f"-IPTC:ObjectName={text}")
            args.append(f"-XMP:Title={text}")

        text = text_to_write("caption", metadata, caption, caption_mode)
        if text is not None:
            args.append(f"-IPTC:Caption-Abstract={text}")
            args.append(f"-XMP:Description={text}")
            args.append(f"-EXIF:ImageDescription={text}")

        # Keywords. ExifTool processes args in order, so a bare = clears the
        # list and the assignments after it build the new one. IPTC is rebuilt
        # even when appending, so old keywords are re-encoded as UTF-8 too.
        pairs = MetadataWriter._keyword_pairs(metadata)
        args.append("-IPTC:Keywords=")
        if append_keywords:
            existing_lower = {k.lower() for k in existing_keywords}
            for kw in existing_keywords:
                args.append(f"-IPTC:Keywords={kw}")
            for name, _ in pairs:
                if name.lower() not in existing_lower:
                    args.append(f"-IPTC:Keywords={name}")
            args += MetadataWriter._append_keyword_args(
                "-XMP:Subject", pairs, existing_keywords)
        else:
            args.append("-XMP:Subject=")
            args.append("-XMP-lr:HierarchicalSubject=")
            for name in dict.fromkeys(name for name, _ in pairs):
                args.append(f"-IPTC:Keywords={name}")
                args.append(f"-XMP:Subject={name}")
            for _, path in pairs:
                # darktable only reads keywords from here
                args.append(f"-XMP-lr:HierarchicalSubject={path}")
        return args

    @staticmethod
    def _argfile_lines(args):
        """Args for ExifTool's -@ input, which takes one per line. A line break
        inside a caption would be read as a new argument, so those files are
        sent with HTML escaping (-E)."""
        if not any("\n" in a or "\r" in a for a in args):
            return list(args)
        return ["-E"] + [MetadataWriter._escape_value(a) for a in args]

    @staticmethod
    def _escape_value(arg):
        return (arg.replace("&", "&amp;").replace("\r\n", "\n")
                .replace("\r", "\n").replace("\n", "&#xa;"))

    @staticmethod
    def write_metadata(filepath, metadata: PhotoMetadata, backup=True,
                       append_keywords=False, title_mode="replace",
                       caption_mode="replace",
                       use_sidecar=False, adobe_naming=False):
        """Write title, caption, keywords to file (or XMP sidecar) via exiftool."""
        p = Path(filepath)
        if use_sidecar and p.suffix.lower() in RAW_EXTENSIONS:
            return MetadataWriter._write_sidecar(
                p, metadata, adobe_naming=adobe_naming,
                title_mode=title_mode, caption_mode=caption_mode,
                append_keywords=append_keywords, backup=backup)

        exiftool = MetadataWriter.find_exiftool() or "exiftool"
        args = [exiftool] + MetadataWriter._embedded_args(
            filepath, metadata, backup=backup, append_keywords=append_keywords,
            title_mode=title_mode, caption_mode=caption_mode) + [filepath]
        result = _run(args, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            raise RuntimeError(f"exiftool error: {result.stderr}")
        return True

    @staticmethod
    def _write_sidecar(raw_path: Path, metadata: PhotoMetadata, adobe_naming=False,
                       gps_coords=None, title_mode="replace",
                       caption_mode="replace", append_keywords=False,
                       backup=False):
        """Write metadata to an XMP sidecar alongside the RAW file.

        Lightroom keeps its edits in the same file, so only our own fields
        may change. With backup, ExifTool keeps the file as it was before
        our first write as "name.xmp_original".

        Honours the title/caption modes and append_keywords the same way the
        embedded path does, reading what's already in the sidecar (then the
        RAW) so existing captions (e.g. from Photo Mechanic) aren't overwritten.
        """
        exiftool = MetadataWriter.find_exiftool() or "exiftool"
        xmp_path = MetadataWriter._sidecar_path(raw_path, adobe_naming)
        append_keywords = append_keywords or metadata.leaves_alone("keywords")

        # Create a new sidecar from the RAW's own metadata first. Done in one
        # step with the write below, a title or keywords already inside the RAW
        # win over the ones we're setting. If the RAW has nothing to copy, no
        # file appears and the write creates it.
        keep = [] if backup and xmp_path.exists() else ["-overwrite_original"]
        if not xmp_path.exists():
            _run([exiftool, "-o", str(xmp_path), str(raw_path)],
                 capture_output=True, text=True, timeout=30)

        existing_keywords = []
        if append_keywords and xmp_path.exists():
            _, _, existing_keywords = MetadataWriter.read_existing_metadata(
                str(xmp_path), strict=True)
        title = caption = ""
        if (title_mode != "replace" or caption_mode != "replace"
                or metadata.leaves_alone("title")
                or metadata.leaves_alone("caption")):
            title, caption = MetadataWriter.read_existing_text(
                raw_path, True, adobe_naming, strict=True)

        args = [exiftool, *keep]

        # Kept text is written back too: it may only be in the RAW so far, and
        # a catalogue reading the sidecar wouldn't see it.
        text = text_to_write("title", metadata, title, title_mode)
        args.append(f"-XMP-dc:Title={title if text is None else text}")
        text = text_to_write("caption", metadata, caption, caption_mode)
        args.append(f"-XMP-dc:Description={caption if text is None else text}")

        pairs = MetadataWriter._keyword_pairs(metadata)
        if append_keywords:
            args += MetadataWriter._append_keyword_args(
                "-XMP-dc:Subject", pairs, existing_keywords)
        else:
            # Replace: clear existing keywords in a separate pass first — a
            # single "-Subject= ... +=" pass doesn't reliably clear a list tag
            # on an existing sidecar (matches the embedded path's two-pass).
            if xmp_path.exists():
                _run(
                    [exiftool, *keep, "-XMP-dc:Subject=",
                     "-XMP-lr:HierarchicalSubject=", str(xmp_path)],
                    capture_output=True, text=True, timeout=15
                )
            for name in dict.fromkeys(name for name, _ in pairs):
                args.append(f"-XMP-dc:Subject+={name}")
            for _, path in pairs:
                args.append(f"-XMP-lr:HierarchicalSubject+={path}")

        # GPS coordinates — only write if supplied and not already present
        if gps_coords:
            existing_gps = read_gps_coordinates(str(raw_path))
            if not existing_gps:
                # XMP keeps the hemisphere inside the value ("33,51.6S"),
                # so it takes a signed number; a separate Ref is ignored.
                lat, lon = gps_coords
                args.append(f"-XMP-exif:GPSLatitude={lat}")
                args.append(f"-XMP-exif:GPSLongitude={lon}")

        if xmp_path.exists():
            args.append(str(xmp_path))
        else:
            args.extend(["-o", str(xmp_path), str(raw_path)])

        result = _run(args, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            raise RuntimeError(f"exiftool sidecar error: {result.stderr}")
        return True

    @staticmethod
    def sidecar_lacks_edits(raw_path, adobe_naming=False):
        """True if a RAW's sidecar has no Lightroom or Camera Raw settings.
        Reading such a file in Lightroom can reset edits that are only in
        its catalogue."""
        try:
            xmp = MetadataWriter._sidecar_path(raw_path, adobe_naming).read_bytes()
        except OSError:
            return False
        return b"http://ns.adobe.com/camera-raw-settings/" not in xmp

    @staticmethod
    def write_metadata_batch(items, backup=True, append_keywords=False,
                             title_mode="replace", caption_mode="replace",
                             use_sidecar=False, adobe_naming=False):
        """Write metadata to multiple files using exiftool -stay_open batch mode.

        items: list of (filepath, PhotoMetadata) tuples.
        Sidecar items are handled individually (they need -o flag logic).
        Returns (success_count, errors_list).
        """
        exiftool = MetadataWriter.find_exiftool() or "exiftool"
        success = 0
        errors = []

        # Separate sidecar items from regular items
        regular_items = []
        sidecar_items = []
        for filepath, metadata in items:
            p = Path(filepath)
            if use_sidecar and p.suffix.lower() in RAW_EXTENSIONS:
                sidecar_items.append((filepath, metadata))
            else:
                regular_items.append((filepath, metadata))

        # Process regular items in batch mode
        if regular_items:
            try:
                # Nothing here reads ExifTool's output, so it must not be piped:
                # an unread pipe fills (4KB on Windows) and ExifTool then
                # blocks forever on its next write.
                proc = _popen(
                    [exiftool, "-stay_open", "True", "-@", "-"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    encoding="utf-8",
                    errors="replace",
                )

                for filepath, metadata in regular_items:
                    arg_lines = MetadataWriter._argfile_lines(
                        MetadataWriter._embedded_args(
                            filepath, metadata, backup=backup,
                            append_keywords=append_keywords,
                            title_mode=title_mode, caption_mode=caption_mode))
                    arg_lines.append(filepath)
                    arg_lines.append("-execute")

                    proc.stdin.write("\n".join(arg_lines) + "\n")
                    proc.stdin.flush()
                    success += 1

                # Close the batch session
                proc.stdin.write("-stay_open\nFalse\n")
                proc.stdin.flush()
                proc.wait(timeout=120)

            except Exception as e:
                errors.append(f"Batch write error: {e}")

        # Process sidecar items individually
        for filepath, metadata in sidecar_items:
            try:
                MetadataWriter._write_sidecar(
                    Path(filepath), metadata, adobe_naming=adobe_naming,
                    title_mode=title_mode, caption_mode=caption_mode,
                    append_keywords=append_keywords, backup=backup)
                success += 1
            except Exception as e:
                errors.append(f"{os.path.basename(filepath)}: {e}")

        return success, errors


# ─────────────────────────────────────────────────────────
# Metadata write worker thread
# ─────────────────────────────────────────────────────────

class MetadataWriteWorker(QThread):
    """Writes metadata to files in a background thread.

    Uses ExifTool's -stay_open batch mode (single persistent process) for
    regular files, giving per-file progress callbacks.  Sidecar items are
    handled individually (they need -o flag logic).
    """
    progress = Signal(int, int)  # current, total
    file_done = Signal(str, bool, str)  # filename, success, error_msg
    finished_writing = Signal(int, int)  # success_count, error_count

    def __init__(self, items, backup=True, append_keywords=False,
                 title_mode="replace", caption_mode="replace",
                 use_sidecar=False, adobe_naming=False, gps_by_file=None):
        super().__init__()
        self.items = items  # list of (filepath, PhotoMetadata)
        self.backup = backup
        self.append_keywords = append_keywords
        self.title_mode = title_mode
        self.caption_mode = caption_mode
        self.use_sidecar = use_sidecar
        self.adobe_naming = adobe_naming
        # {filepath: (lat, lon)} — only written to files with no GPS yet
        self.gps_by_file = gps_by_file or {}
        self.written = []  # paths written without an error
        self.without_edits = []  # sidecars' photos that hold no Lightroom edits
        self._cancelled = False
        self._proc = None

    def cancel(self):
        """Stop after the current file. Killing ExifTool also unblocks a
        worker that is waiting on its output, so this can't hang on quit."""
        self._cancelled = True
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    @staticmethod
    def _warnings_in(lines):
        """ExifTool's warnings for one file, without the trailing ' - path'."""
        out = []
        for line in lines:
            if line.lower().startswith("warning:"):
                text = line[len("warning:"):].strip()
                # Just means the file had no IPTC to re-encode
                if text.lower().startswith("no writable tags set from"):
                    continue
                out.append(text.rsplit(" - ", 1)[0] if " - " in text else text)
        return "; ".join(dict.fromkeys(out))

    def run(self):
        total = len(self.items)
        success_count = 0
        error_count = 0

        exiftool = MetadataWriter.find_exiftool()
        if not exiftool:
            for i, (filepath, _) in enumerate(self.items):
                self.file_done.emit(os.path.basename(filepath), False,
                                    "ExifTool not found")
                error_count += 1
                self.progress.emit(i + 1, total)
            self.finished_writing.emit(success_count, error_count)
            return

        # Separate sidecar items from regular items
        regular_items = []
        sidecar_items = []
        for filepath, metadata in self.items:
            p = Path(filepath)
            if self.use_sidecar and p.suffix.lower() in RAW_EXTENSIONS:
                sidecar_items.append((filepath, metadata))
            else:
                regular_items.append((filepath, metadata))

        progress_idx = 0

        # ── Process regular items using -stay_open batch mode ──
        if regular_items:
            try:
                # stderr is merged into stdout ON PURPOSE. ExifTool sends its
                # warnings to stderr, and a separate stderr pipe that nobody
                # reads fills up (4KB on Windows, 64KB on macOS). ExifTool then
                # blocks writing its next warning while we block reading
                # stdout, and the write stalls for good part-way through a
                # large batch. One pipe, read below, can't do that.
                proc = _popen(
                    [exiftool, "-stay_open", "True", "-@", "-"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    encoding="utf-8",
                    errors="replace",
                )
                self._proc = proc

                for filepath, metadata in regular_items:
                    if self._cancelled:
                        break
                    stopped = False
                    try:
                        arg_lines = self._build_args_for_file(
                            filepath, metadata, exiftool
                        )
                        arg_lines.append(filepath)
                        arg_lines.append("-execute")

                        proc.stdin.write("\n".join(arg_lines) + "\n")
                        proc.stdin.flush()

                        # Read exiftool's per-file response (ends with {ready})
                        output_lines = []
                        while True:
                            line = proc.stdout.readline()
                            if not line:
                                # End of output with no {ready}: ExifTool has
                                # gone. Treating that as success would mark
                                # this and every later file as written.
                                stopped = True
                                break
                            line = line.strip()
                            if line == "{ready}":
                                break
                            output_lines.append(line)

                        if stopped:
                            raise RuntimeError(
                                "cancelled" if self._cancelled
                                else "ExifTool stopped unexpectedly")

                        output_text = " ".join(output_lines)
                        if ("error" in output_text.lower()
                                and "0 image files updated" in output_text):
                            raise RuntimeError(output_text)

                        success_count += 1
                        self.written.append(filepath)
                        self.file_done.emit(
                            os.path.basename(filepath), True,
                            self._warnings_in(output_lines))

                    except Exception as e:
                        error_count += 1
                        self.file_done.emit(
                            os.path.basename(filepath), False, str(e))

                    progress_idx += 1
                    self.progress.emit(progress_idx, total)
                    if stopped:
                        raise RuntimeError(
                            "cancelled" if self._cancelled
                            else "ExifTool stopped unexpectedly")

                if self._cancelled:
                    raise RuntimeError("cancelled")

                # Close the batch session
                proc.stdin.write("-stay_open\nFalse\n")
                proc.stdin.flush()
                proc.wait(timeout=30)

            except Exception as e:
                # If the process itself failed, report remaining files as errors
                for filepath, _ in regular_items[progress_idx:]:
                    error_count += 1
                    self.file_done.emit(
                        os.path.basename(filepath), False,
                        "cancelled" if self._cancelled
                        else f"Batch process error: {e}")
                    progress_idx += 1
                    self.progress.emit(progress_idx, total)

            finally:
                # Never leave an ExifTool process behind, and wait for it so
                # it is reaped rather than left as a zombie.
                proc = self._proc
                if proc is not None:
                    try:
                        if proc.poll() is None:
                            proc.kill()
                        proc.wait(timeout=5)
                    except Exception:
                        pass

        # ── Process sidecar items individually ──
        for filepath, metadata in sidecar_items:
            if self._cancelled:
                error_count += 1
                self.file_done.emit(os.path.basename(filepath), False, "cancelled")
                progress_idx += 1
                self.progress.emit(progress_idx, total)
                continue
            try:
                MetadataWriter._write_sidecar(
                    Path(filepath), metadata,
                    adobe_naming=self.adobe_naming,
                    title_mode=self.title_mode,
                    caption_mode=self.caption_mode,
                    append_keywords=self.append_keywords,
                    gps_coords=self.gps_by_file.get(filepath),
                    backup=self.backup,
                )
                success_count += 1
                self.written.append(filepath)
                if MetadataWriter.sidecar_lacks_edits(filepath, self.adobe_naming):
                    self.without_edits.append(filepath)
                self.file_done.emit(os.path.basename(filepath), True, "")
            except Exception as e:
                error_count += 1
                self.file_done.emit(os.path.basename(filepath), False, str(e))

            progress_idx += 1
            self.progress.emit(progress_idx, total)

        self.finished_writing.emit(success_count, error_count)

    def _build_args_for_file(self, filepath, metadata, exiftool):
        """Build exiftool arg lines for a single file within the batch.

        Does NOT include the filepath or -execute terminator — those are
        appended by the caller.
        """
        arg_lines = MetadataWriter._argfile_lines(
            MetadataWriter._embedded_args(
                filepath, metadata, backup=self.backup,
                append_keywords=self.append_keywords,
                title_mode=self.title_mode, caption_mode=self.caption_mode))

        # GPS coordinates — only written if supplied and file has no GPS already
        coords = self.gps_by_file.get(filepath)
        if coords:
            existing_gps = read_gps_coordinates(filepath)
            if not existing_gps:
                lat, lon = coords
                lat_ref = "N" if lat >= 0 else "S"
                lon_ref = "E" if lon >= 0 else "W"
                arg_lines.append(f"-GPSLatitude={abs(lat)}")
                arg_lines.append(f"-GPSLatitudeRef={lat_ref}")
                arg_lines.append(f"-GPSLongitude={abs(lon)}")
                arg_lines.append(f"-GPSLongitudeRef={lon_ref}")

        return arg_lines


class WritePreviewWorker(QThread):
    """Reads the files and works out what writing would change."""
    ready = Signal(dict)  # {filepath: MetadataWriter.preview()}

    def __init__(self, items, use_sidecar, adobe_naming, **options):
        super().__init__()
        # Copies: the photos can be edited while this runs
        self.items = [(path, copy.copy(meta)) for path, meta in items]
        self.use_sidecar, self.adobe_naming = use_sidecar, adobe_naming
        self.options = options
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        reads = MetadataWriter.read_many(
            [path for path, _ in self.items], self.use_sidecar,
            self.adobe_naming, cancelled=lambda: self._cancelled)
        if not self._cancelled:
            self.ready.emit({
                path: MetadataWriter.preview(meta, reads[path], **self.options)
                for path, meta in self.items})


# ─────────────────────────────────────────────────────────
# Drop zone widget
# ─────────────────────────────────────────────────────────

class DropZone(QFrame):
    files_dropped = Signal(list)

    def __init__(self):
        super().__init__()
        self.setAcceptDrops(True)
        self.setMinimumHeight(120)
        # Colours are in style.qss and style_light.qss

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignCenter)
        layout.setSpacing(6)

        icon_label = QLabel("📷")
        icon_label.setObjectName("dropIcon")
        icon_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(icon_label, alignment=Qt.AlignCenter)

        text_label = QLabel("Drop photos here or click Browse")
        text_label.setObjectName("dropLabel")
        text_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(text_label)

        formats_label = QLabel("JPEG  ·  HEIC  ·  TIFF  ·  PNG  ·  RAW  ·  DNG  ·  CR2/CR3  ·  NEF  ·  ARW  ·  ORF  ·  RAF")
        formats_label.setObjectName("dropFormats")
        formats_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(formats_label)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.setProperty("dragging", True)
            self.style().unpolish(self)
            self.style().polish(self)

    def dragLeaveEvent(self, event: QDragEnterEvent):
        self.setProperty("dragging", False)
        self.style().unpolish(self)
        self.style().polish(self)

    def dropEvent(self, event: QDropEvent):
        self.setProperty("dragging", False)
        self.style().unpolish(self)
        self.style().polish(self)

        urls = event.mimeData().urls()
        files = []
        for url in urls:
            path = url.toLocalFile()
            if os.path.isfile(path) and _is_supported_file(path):
                files.append(path)
            elif os.path.isdir(path):
                for root, dirs, fnames in os.walk(path):
                    for f in fnames:
                        fp = os.path.join(root, f)
                        if _is_supported_file(fp):
                            files.append(fp)
        if files:
            self.files_dropped.emit(files)


# ─────────────────────────────────────────────────────────
# Drop-down menu with a visible arrow
# ─────────────────────────────────────────────────────────

class ComboBox(QComboBox):
    """The stylesheet removes Qt's own arrow, which left menus looking like
    text boxes. Drawn here so there's no image file to bundle."""

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        # From the palette, so it suits the light theme too
        colour = QColor(self.palette().color(QPalette.Active, QPalette.WindowText))
        colour.setAlpha(170 if self.isEnabled() else 60)
        painter.setPen(QPen(colour, 1.6, Qt.SolidLine,
                            Qt.RoundCap, Qt.RoundJoin))
        x, y = self.width() - 16, self.height() / 2
        painter.drawPolyline([QPointF(x - 4, y - 2), QPointF(x, y + 2),
                              QPointF(x + 4, y - 2)])
        painter.end()


def set_tone(widget, tone):
    """Colour a widget's text by meaning: muted, hint, accent, good or bad.
    The colours are in the theme files, so they suit light and dark."""
    if widget.property("tone") != tone:
        widget.setProperty("tone", tone)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


# ─────────────────────────────────────────────────────────
# Status indicator widget
# ─────────────────────────────────────────────────────────

class StatusDot(QLabel):
    # For status text in the photo list. Table cells can't be coloured from a
    # stylesheet, so these repeat the #statusDot colours in the theme files.
    COLOURS = {
        "dark": {"pending": "#8f8d89", "processing": "#d1935e",
                 "done": "#7bc9a0", "skipped": "#6f8fa8", "error": "#e2796a"},
        "light": {"pending": "#5f5f5f", "processing": "#8a5200",
                  "done": "#1b7340", "skipped": "#3f6480", "error": "#b02a1e"},
    }

    def __init__(self, status="pending"):
        super().__init__()
        self.setFixedSize(12, 12)
        self.setObjectName("statusDot")
        self.set_status(status)

    def set_status(self, status):
        self.setProperty("status", status)
        self.style().unpolish(self)
        self.style().polish(self)


# ─────────────────────────────────────────────────────────
# Main window
# ─────────────────────────────────────────────────────────

class PhotoScribe(QMainWindow):
    # Results from background lookups, delivered on the GUI thread
    _geocode_done = Signal(object, str)    # ((lat, lon) or None, matched), place
    _models_found = Signal(int, str, object)  # check number, address, find_models()
    _gpx_matched = Signal(int, object)     # run id, {filepath: coords}

    def __init__(self):
        super().__init__()
        self.setWindowTitle("PhotoScribe")
        self.setMinimumSize(900, 600)

        # Dynamic window sizing based on screen resolution
        screen = QApplication.primaryScreen()
        if screen:
            available = screen.availableGeometry()
            w = min(int(available.width() * 0.80), available.width() - 100)
            h = min(int(available.height() * 0.85), available.height() - 80)
            w = max(w, 1100)
            h = max(h, 750)
            self.resize(w, h)
            x = available.x() + (available.width() - w) // 2
            y = available.y() + (available.height() - h) // 2
            self.move(x, y)
        else:
            self.resize(1300, 850)

        self.photos: list[PhotoItem] = []
        self.worker: Optional[OllamaWorker] = None
        # Separate from the batch worker: writes posts for one photo on demand.
        self._posts_worker: Optional[OllamaWorker] = None
        self._posts_photo: Optional[PhotoItem] = None
        self.settings = QSettings("PhotoScribe", "PhotoScribe")
        self.current_theme = "dark"
        self._detected_folder_context: Optional[FolderContext] = None
        # Context fields we filled in ourselves, so Clear All can undo them
        # without also wiping anything the user typed.
        self._autofilled_fields: set = set()
        self._preview_cache = {}

        self._model_check = 0
        self._models_found.connect(self._apply_models)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.timeout.connect(self._refresh_models)

        self._init_ui()
        self._prompt_skills = self._load_prompt_skills()
        self._load_settings()
        self._check_dependencies()
        self._refresh_timer.start(500)

    def _load_prompt_skills(self):
        """Load the prompt fragments, reporting any problem in the Log."""
        return load_prompt_skills(
            log=lambda msg: self.log(f"Warning: {msg}"))

    def _set_button_icon(self, button, text, icon_name, fallback_char):
        """Sets a button's icon from the system theme on Linux,
        with a Unicode character fallback for other systems."""
        if sys.platform.startswith("linux"):
            icon = QIcon.fromTheme(icon_name)
            if not icon.isNull():
                button.setText(text)
                button.setIcon(icon)
                # Some themes need a size set to not be huge
                button.setIconSize(QSize(16, 16))
                return

        button.setText(f"{fallback_char} {text}".strip())


    def _check_dependencies(self):
        if not MetadataWriter.check_exiftool():
            self.log("⚠ ExifTool not found — writing metadata will not work.")
            QTimer.singleShot(200, self._show_exiftool_missing_dialog)
        if not HAS_RAWPY:
            self.log("⚠ rawpy not installed. RAW file support disabled.")

    def _show_exiftool_missing_dialog(self):
        import webbrowser
        is_win = sys.platform == "win32"
        msg = QMessageBox(self)
        msg.setWindowTitle("ExifTool Required")
        msg.setIcon(QMessageBox.Warning)
        msg.setText("ExifTool is not installed.")
        msg.setInformativeText(
            "ExifTool is needed to write metadata to your photo files.\n\n"
            + ("Click 'Download Installer' to get the official Windows installer. "
               "After installing, restart PhotoScribe."
               if is_win else
               "Click 'Download Installer' to get the official macOS package "
               "(no Terminal required). After installing, restart PhotoScribe.")
        )
        install_btn = msg.addButton("Download Installer", QMessageBox.AcceptRole)
        msg.addButton("Later", QMessageBox.RejectRole)
        msg.exec()
        if msg.clickedButton() == install_btn:
            webbrowser.open("https://exiftool.org/install.html")

    def _init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(16, 12, 16, 12)
        main_layout.setSpacing(8)

        # ── Header ──
        header = QHBoxLayout()

        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("PHOTOSCRIBE")
        title.setObjectName("titleLabel")
        title_col.addWidget(title)
        subtitle = QLabel(
            f"AI-powered metadata generation using local models  ·  v{APP_VERSION}"
        )
        subtitle.setObjectName("subtitleLabel")
        title_col.addWidget(subtitle)
        header.addLayout(title_col)
        header.addStretch()

        # Backend status, as a pill badge. The colour comes from the `state`
        # property so the pill restyles without rebuilding its stylesheet.
        self.ollama_status = QLabel("● Checking Ollama...")
        self.ollama_status.setObjectName("statusPill")
        self.ollama_status.setProperty("state", "wait")
        header.addWidget(self.ollama_status, alignment=Qt.AlignVCenter)

        main_layout.addLayout(header)

        # ── Splitter: left panel + right panel ──
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(3)

        # ═══ LEFT PANEL ═══
        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 8, 0)
        left_layout.setSpacing(8)

        # Drop zone
        self.drop_zone = DropZone()
        self.drop_zone.files_dropped.connect(self._on_files_dropped)
        left_layout.addWidget(self.drop_zone)

        # Browse + clear buttons
        btn_row = QHBoxLayout()
        browse_btn = QPushButton("Browse Files")
        browse_btn.clicked.connect(self._browse_files)
        btn_row.addWidget(browse_btn)

        browse_dir_btn = QPushButton("Browse Folder")
        browse_dir_btn.clicked.connect(self._browse_folder)
        btn_row.addWidget(browse_dir_btn)

        self.clear_btn = QPushButton("Clear All")
        self.clear_btn.setObjectName("dangerBtn")
        self.clear_btn.clicked.connect(self._clear_all)
        btn_row.addWidget(self.clear_btn)
        left_layout.addLayout(btn_row)

        # Photo list table
        self.photo_table = QTableWidget()
        self.photo_table.setColumnCount(4)
        self.photo_table.setHorizontalHeaderLabels(["", "Filename", "Status", "Title"])
        self.photo_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.photo_table.setColumnWidth(0, 16)
        self.photo_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.photo_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Fixed)
        self.photo_table.setColumnWidth(2, 80)
        self.photo_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.photo_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.photo_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.photo_table.verticalHeader().setVisible(False)
        self.photo_table.setShowGrid(False)
        self.photo_table.setAlternatingRowColors(True)
        self.photo_table.currentCellChanged.connect(self._on_photo_selected)
        self.photo_table.cellDoubleClicked.connect(self._on_photo_double_clicked)
        self.photo_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.photo_table.customContextMenuRequested.connect(self._photo_context_menu)
        left_layout.addWidget(self.photo_table, 1)

        # Folder name
        self.folder_name_label = QLabel("")
        self.folder_name_label.setStyleSheet(
            "font-size: 12px; font-weight: 600; border: none;"
        )
        set_tone(self.folder_name_label, "accent")
        left_layout.addWidget(self.folder_name_label)

        # Photo count
        self.photo_count_label = QLabel("0 photos loaded")
        self.photo_count_label.setObjectName("statusLabel")
        left_layout.addWidget(self.photo_count_label)

        splitter.addWidget(left_panel)

        # ═══ RIGHT PANEL ═══
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(8, 0, 0, 0)
        right_layout.setSpacing(8)

        # Tabs
        self.tabs = QTabWidget()

        # ── Settings Tab ──
        settings_tab = QWidget()
        settings_tab_layout = QVBoxLayout(settings_tab)
        settings_tab_layout.setContentsMargins(0, 0, 0, 0)
        settings_tab_layout.setSpacing(0)

        settings_scroll = QScrollArea()
        settings_scroll.setWidgetResizable(True)
        settings_scroll.setFrameShape(QFrame.NoFrame)
        settings_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        settings_tab_layout.addWidget(settings_scroll)

        settings_inner = QWidget()
        settings_scroll.setWidget(settings_inner)
        settings_layout = QVBoxLayout(settings_inner)
        settings_layout.setSpacing(14)   # consistent gap between cards
        settings_layout.setContentsMargins(0, 2, 6, 0)

        # Model selection
        self.model_group = CollapsibleGroupBox("MODEL")
        self.model_group.setChecked(True)  # Start expanded
        model_layout = QGridLayout()
        self.model_group.setLayout(model_layout)
        model_layout.setSpacing(8)

        model_layout.addWidget(QLabel("Backend:"), 0, 0)
        self.backend_combo = ComboBox()
        self.backend_combo.addItems(["Ollama", "LM Studio / Other", "OpenAI API"])
        self.backend_combo.currentIndexChanged.connect(self._on_backend_changed)
        model_layout.addWidget(self.backend_combo, 0, 1)

        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self._refresh_models)
        model_layout.addWidget(self.refresh_btn, 0, 2)

        self.recommend_btn = QPushButton("Recommend Model")
        self.recommend_btn.setToolTip("Detect your GPU/RAM and recommend the best model")
        self.recommend_btn.clicked.connect(self._recommend_model)
        model_layout.addWidget(self.recommend_btn, 0, 3)

        model_layout.addWidget(QLabel("Model:"), 1, 0)
        self.model_combo = ComboBox()
        self.model_combo.setMinimumWidth(200)
        self.model_combo.setEditable(False)
        model_layout.addWidget(self.model_combo, 1, 1, 1, 3)

        self.url_label = QLabel("URL:")
        model_layout.addWidget(self.url_label, 2, 0)
        self.ollama_url = QLineEdit("http://localhost:11434")
        self.ollama_url.setToolTip(
            "LM Studio: http://localhost:1234 (default)\n"
            "Ollama: http://localhost:11434"
        )
        self.ollama_url.textChanged.connect(self._on_url_changed)
        # The user's own server while a local one stands in for it
        self._own_url = ""
        self.ollama_url.textEdited.connect(self._forget_own_url)
        model_layout.addWidget(self.ollama_url, 2, 1, 1, 3)

        self.api_key_label = QLabel("API Key:")
        model_layout.addWidget(self.api_key_label, 3, 0)
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setPlaceholderText("Optional, for remote/hosted models")
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.api_key_edit.setToolTip("Saved in your system keyring")
        self.api_key_edit.editingFinished.connect(self._save_api_key)
        self._saved_api_key = ""
        model_layout.addWidget(self.api_key_edit, 3, 1, 1, 3)

        self.timeout_label = QLabel("Timeout (s):")
        model_layout.addWidget(self.timeout_label, 4, 0)
        self.timeout_spinbox = QSpinBox()
        self.timeout_spinbox.setRange(30, 1800)
        self.timeout_spinbox.setValue(180)
        self.timeout_spinbox.setToolTip("Timeout in seconds for waiting for a response from the AI model.")
        model_layout.addWidget(self.timeout_spinbox, 4, 1)

        self.parallel_label = QLabel("Parallel photos:")
        model_layout.addWidget(self.parallel_label, 4, 2)
        self.parallel_spinbox = QSpinBox()
        self.parallel_spinbox.setRange(1, 8)
        self.parallel_spinbox.setValue(1)
        self.parallel_spinbox.setToolTip(
            "How many photos are sent to the AI model at the same time.\n"
            "1 is right for most computers running their own model. More can be\n"
            "faster with the OpenAI API or a server with memory to spare.\n"
            "The server must allow it too (OLLAMA_NUM_PARALLEL in Ollama).\n"
            "Otherwise photos wait their turn there, and may reach the timeout.\n"
            "A change applies from the next run.")
        model_layout.addWidget(self.parallel_spinbox, 4, 3)

        model_layout.setColumnStretch(1, 1)

        settings_layout.addWidget(self.model_group)

        # Model download progress (hidden by default)
        self.model_download_widget = QWidget()
        dl_layout = QVBoxLayout(self.model_download_widget)
        dl_layout.setContentsMargins(0, 4, 0, 0)
        dl_layout.setSpacing(4)

        dl_header_layout = QHBoxLayout()
        self.model_download_label = QLabel("")
        self.model_download_label.setStyleSheet(
            "font-size: 14px; font-weight: 600; border: none;"
        )
        set_tone(self.model_download_label, "accent")
        dl_header_layout.addWidget(self.model_download_label, 1)

        self.model_download_close_btn = QPushButton("✕")
        self.model_download_close_btn.setFixedSize(20, 20)
        self.model_download_close_btn.setStyleSheet("border: none; font-size: 14px; ")
        set_tone(self.model_download_close_btn, "muted")
        self.model_download_close_btn.clicked.connect(self.model_download_widget.hide)
        dl_header_layout.addWidget(self.model_download_close_btn)
        dl_layout.addLayout(dl_header_layout)

        self.model_download_progress = QProgressBar()
        self.model_download_progress.setMinimum(0)
        self.model_download_progress.setMaximum(100)
        self.model_download_progress.setTextVisible(True)
        self.model_download_progress.setFormat("%p%")
        self.model_download_progress.setFixedHeight(14)
        dl_layout.addWidget(self.model_download_progress)
        self.model_download_widget.setVisible(False)
        settings_layout.addWidget(self.model_download_widget)

        # Prompt
        self.prompt_group = CollapsibleGroupBox("PROMPT")
        self.prompt_group.setChecked(True)
        prompt_layout = QVBoxLayout()
        self.prompt_group.setLayout(prompt_layout)
        self.prompt_edit = QTextEdit()
        # Tall enough that the default prompt reads in full without scrolling,
        # capped so a long custom prompt can't crowd out the cards below it.
        self.prompt_edit.setMinimumHeight(155)
        self.prompt_edit.setMaximumHeight(220)
        self.prompt_edit.setPlaceholderText("Enter your prompt for the AI model...")
        self.prompt_edit.setText(
            "Analyse this photograph and generate metadata for it.\n\n"
            "Title: A concise, descriptive title (5-10 words).\n"
            "Caption: A detailed description of the scene, subjects, "
            "lighting, mood, and composition (1-3 sentences).\n"
            "Keywords: 10-20 relevant keywords for search and cataloguing, "
            "covering subject matter, location type, mood, colours, "
            "photographic style, and season where apparent."
        )
        prompt_layout.addWidget(self.prompt_edit)

        preset_row = QHBoxLayout()
        preset_label = QLabel("Presets:")
        preset_label.setStyleSheet("font-size: 11px;")
        set_tone(preset_label, "muted")
        preset_row.addWidget(preset_label)

        self.prompt_preset_combo = ComboBox()
        self.prompt_preset_combo.setMinimumWidth(160)
        self.prompt_preset_combo.currentTextChanged.connect(self._on_prompt_preset_selected)
        preset_row.addWidget(self.prompt_preset_combo)

        save_preset_btn = QPushButton("Save As...")
        save_preset_btn.setFixedHeight(24)
        save_preset_btn.setStyleSheet("font-size: 11px; padding: 2px 10px;")
        save_preset_btn.clicked.connect(self._save_prompt_preset)
        preset_row.addWidget(save_preset_btn)

        overwrite_preset_btn = QPushButton("Update")
        overwrite_preset_btn.setFixedHeight(24)
        overwrite_preset_btn.setStyleSheet("font-size: 11px; padding: 2px 10px;")
        overwrite_preset_btn.clicked.connect(self._overwrite_prompt_preset)
        preset_row.addWidget(overwrite_preset_btn)

        delete_preset_btn = QPushButton("Delete")
        delete_preset_btn.setFixedHeight(24)
        delete_preset_btn.setStyleSheet("font-size: 11px; padding: 2px 10px; ")
        set_tone(delete_preset_btn, "bad")
        delete_preset_btn.clicked.connect(self._delete_prompt_preset)
        preset_row.addWidget(delete_preset_btn)

        preset_row.addStretch()
        prompt_layout.addLayout(preset_row)
        settings_layout.addWidget(self.prompt_group)

        # Initialise prompt presets
        self._init_prompt_presets()

        # Outputs: what the file caption is for, plus optional ready-to-post
        # text for social platforms (shown in Results, never written to file).
        outputs_group = QGroupBox("OUTPUTS")
        outputs_layout = QVBoxLayout(outputs_group)
        outputs_layout.setSpacing(10)

        style_row = QHBoxLayout()
        style_label = QLabel("Caption written to the file:")
        style_label.setStyleSheet("font-size: 12px;")
        set_tone(style_label, "muted")
        style_row.addWidget(style_label)
        self.file_style_combo = ComboBox()
        for sid, label, _ in FILE_STYLES:
            self.file_style_combo.addItem(label, sid)
        self.file_style_combo.setToolTip(
            "What the title, caption and keywords written INTO the photo are\n"
            "for. Lightroom, Flickr, WordPress and stock agencies all read them."
        )
        style_row.addWidget(self.file_style_combo)
        style_row.addStretch()
        outputs_layout.addLayout(style_row)

        posts_label = QLabel("Also write posts for:")
        posts_label.setStyleSheet("font-size: 12px;")
        set_tone(posts_label, "muted")
        outputs_layout.addWidget(posts_label)
        posts_row = QHBoxLayout()
        posts_row.setSpacing(18)
        self.post_checks = {}
        for pid, label, _, _ in POST_TARGETS:
            cb = QCheckBox(label)
            cb.toggled.connect(self._update_first_person_enabled)
            self.post_checks[pid] = cb
            posts_row.addWidget(cb)
        posts_row.addStretch()
        outputs_layout.addLayout(posts_row)

        self.batch_posts_check = QCheckBox(
            "Write posts for every photo during Generate"
        )
        self.batch_posts_check.setToolTip(
            "Off: write posts one photo at a time from Results, only for the\n"
            "photos you'll actually share. On: write them for the whole batch,\n"
            "which takes considerably longer."
        )
        outputs_layout.addWidget(self.batch_posts_check)

        self.first_person_check = QCheckBox(
            "Write posts in the first person, as the photographer"
        )
        self.first_person_check.setToolTip(
            "e.g. 'Caught this one just as the light went'. Off writes posts\n"
            "in a neutral voice. Alt text is always neutral."
        )
        outputs_layout.addWidget(self.first_person_check)

        outputs_hint = QLabel(
            "Use Write posts on a photo in Results to write the ticked posts "
            "for it. They are never written into the photo. Writing them for "
            "every photo during Generate roughly doubles its time with all five."
        )
        outputs_hint.setObjectName("cardHint")
        outputs_hint.setWordWrap(True)
        outputs_layout.addWidget(outputs_hint)
        settings_layout.addWidget(outputs_group)
        self._update_first_person_enabled()

        # Batch context
        context_group = CollapsibleGroupBox("BATCH CONTEXT")
        context_layout = QGridLayout()
        context_group.setLayout(context_layout)
        context_layout.setSpacing(10)
        context_layout.setContentsMargins(12, 8, 12, 12)

        # Card header row: the descriptor that used to live in the group title
        # (it reads as a hint, not a heading), then the folder-context toggle.
        folder_ctx_row = QHBoxLayout()
        context_hint = QLabel("applied to all photos")
        context_hint.setObjectName("cardHint")
        folder_ctx_row.addWidget(context_hint)

        self.folder_context_label = QLabel("")
        self.folder_context_label.setStyleSheet(
            "font-size: 11px; font-style: italic;"
        )
        set_tone(self.folder_context_label, "accent")
        folder_ctx_row.addWidget(self.folder_context_label, 1)

        self.clear_folder_ctx_btn = QPushButton("Clear detected")
        self.clear_folder_ctx_btn.setFixedHeight(24)
        self.clear_folder_ctx_btn.setStyleSheet("font-size: 11px; padding: 2px 10px;")
        self.clear_folder_ctx_btn.setVisible(False)
        self.clear_folder_ctx_btn.clicked.connect(self._clear_folder_context)
        folder_ctx_row.addWidget(self.clear_folder_ctx_btn)

        self.folder_context_check = QCheckBox("Use folder context")
        self.folder_context_check.setChecked(True)
        self.folder_context_check.toggled.connect(self._on_folder_context_toggled)
        folder_ctx_row.addWidget(self.folder_context_check)

        context_layout.addLayout(folder_ctx_row, 0, 0, 1, 2)

        fields = [
            ("Location:", "ctx_location", "e.g. Berry, NSW, Australia"),
            ("Event:", "ctx_event", "e.g. Berry Show 2026"),
            ("Date/Time:", "ctx_datetime", "e.g. Morning, March 2026"),
            ("Photographer:", "ctx_photographer", "e.g. Andy Hutchinson"),
            ("Notes:", "ctx_notes", "Any additional context for the AI"),
        ]
        self.context_fields = {}
        for row_idx, (label, key, placeholder) in enumerate(fields):
            row = row_idx + 1  # offset by 1 for the folder context row
            lbl = QLabel(label)
            lbl.setStyleSheet("font-size: 12px;")
            set_tone(lbl, "muted")
            context_layout.addWidget(lbl, row, 0)
            edit = QLineEdit()
            edit.setPlaceholderText(placeholder)
            context_layout.addWidget(edit, row, 1)
            self.context_fields[key] = edit

        # GPS coordinates row (after Notes): written to photos with no GPS
        gps_row = len(fields) + 1
        gps_lbl = QLabel("GPS:")
        gps_lbl.setStyleSheet("font-size: 12px;")
        set_tone(gps_lbl, "muted")
        context_layout.addWidget(gps_lbl, gps_row, 0)

        gps_inner = QHBoxLayout()
        gps_inner.setSpacing(4)
        self.ctx_gps_lat = QLineEdit()
        self.ctx_gps_lat.setPlaceholderText("Latitude")
        self.ctx_gps_lat.setFixedWidth(110)
        gps_inner.addWidget(self.ctx_gps_lat)
        self.ctx_gps_lon = QLineEdit()
        self.ctx_gps_lon.setPlaceholderText("Longitude")
        self.ctx_gps_lon.setFixedWidth(110)
        gps_inner.addWidget(self.ctx_gps_lon)
        self.gps_status_lbl = QLabel("")
        gps_inner.addWidget(self.gps_status_lbl)
        gps_inner.addStretch()
        self.gps_lookup_btn = QPushButton("Look up")
        self.gps_lookup_btn.setFixedHeight(26)
        self.gps_lookup_btn.setStyleSheet("font-size: 11px; padding: 2px 10px;")
        self.gps_lookup_btn.setToolTip(
            "Find coordinates for the Location text using OpenStreetMap.\n"
            "Written to every photo that has no GPS and no match in a track."
        )
        self.gps_lookup_btn.clicked.connect(self._lookup_gps_from_location)
        gps_inner.addWidget(self.gps_lookup_btn)
        context_layout.addLayout(gps_inner, gps_row, 1)

        # True while the coordinates came from a lookup rather than the user,
        # so a later edit to Location can safely replace them.
        self._gps_from_lookup = False
        for box in (self.ctx_gps_lat, self.ctx_gps_lon):
            box.textEdited.connect(self._on_gps_edited)

        # Look up coordinates a moment after the user stops typing a place.
        # textEdited, not textChanged: a location PhotoScribe filled in from a
        # folder name must never be geocoded and written without a check.
        self._gps_debounce_timer = QTimer(self)
        self._gps_debounce_timer.setSingleShot(True)
        self._gps_debounce_timer.setInterval(1500)
        self._gps_debounce_timer.timeout.connect(self._auto_geocode_location)
        self.context_fields["ctx_location"].textEdited.connect(
            self._on_location_text_edited
        )
        self._geocode_done.connect(self._apply_geocode_result)

        # GPX track row: per-photo positions from a phone or GPS logger
        gpx_row = gps_row + 1
        gpx_lbl = QLabel("Track:")
        gpx_lbl.setStyleSheet("font-size: 12px;")
        set_tone(gpx_lbl, "muted")
        context_layout.addWidget(gpx_lbl, gpx_row, 0)

        gpx_inner = QHBoxLayout()
        gpx_inner.setSpacing(4)
        self.gpx_load_btn = QPushButton("Load GPX…")
        self.gpx_load_btn.setFixedHeight(26)
        self.gpx_load_btn.setStyleSheet("font-size: 11px; padding: 2px 10px;")
        self.gpx_load_btn.setToolTip(
            "Match each photo's capture time to a GPS track recorded on your\n"
            "phone or a logger. Matched photos get their own coordinates."
        )
        self.gpx_load_btn.clicked.connect(self._load_gpx)
        gpx_inner.addWidget(self.gpx_load_btn)
        self.gpx_status_lbl = QLabel("")
        self.gpx_status_lbl.setStyleSheet("font-size: 11px;")
        set_tone(self.gpx_status_lbl, "muted")
        gpx_inner.addWidget(self.gpx_status_lbl, 1)
        clock_lbl = QLabel("Camera clock:")
        clock_lbl.setStyleSheet("font-size: 11px;")
        set_tone(clock_lbl, "muted")
        gpx_inner.addWidget(clock_lbl)
        self.gpx_offset_combo = ComboBox()
        self.gpx_offset_combo.addItem("Auto", None)
        for hours in GPX_UTC_OFFSETS:
            self.gpx_offset_combo.addItem(_fmt_utc_offset(hours), hours)
        self.gpx_offset_combo.setToolTip(
            "The time zone your camera's clock is set to.\n"
            "Auto uses the zone saved in the photo, or this computer's zone.\n"
            "Set it if the camera was left on home time while travelling."
        )
        self.gpx_offset_combo.currentIndexChanged.connect(self._match_gpx)
        gpx_inner.addWidget(self.gpx_offset_combo)
        self.gpx_clear_btn = QPushButton("Clear")
        self.gpx_clear_btn.setFixedHeight(26)
        self.gpx_clear_btn.setStyleSheet("font-size: 11px; padding: 2px 10px;")
        self.gpx_clear_btn.setVisible(False)
        self.gpx_clear_btn.clicked.connect(self._clear_gpx)
        gpx_inner.addWidget(self.gpx_clear_btn)
        context_layout.addLayout(gpx_inner, gpx_row, 1)

        self._gpx_points = []
        self._gpx_files = []
        self._gpx_match_seq = 0
        self._gpx_matched.connect(self._apply_gpx_matches)

        settings_layout.addWidget(context_group)

        # Options
        options_group = CollapsibleGroupBox("OPTIONS")
        options_layout = QVBoxLayout()
        options_group.setLayout(options_layout)

        # Checkboxes in two columns to save vertical space
        checks_grid = QGridLayout()
        checks_grid.setHorizontalSpacing(24)
        checks_grid.setColumnStretch(0, 1)
        checks_grid.setColumnStretch(1, 1)

        self.backup_check = QCheckBox("Create backup files when writing metadata")
        self.backup_check.setChecked(True)
        checks_grid.addWidget(self.backup_check, 0, 0)

        self.append_keywords_check = QCheckBox(
            "Append keywords to existing (instead of replacing)"
        )
        self.append_keywords_check.setChecked(False)
        checks_grid.addWidget(self.append_keywords_check, 0, 1)

        self.describe_people_check = QCheckBox(
            "Describe people in photos (positions, roles, actions)"
        )
        self.describe_people_check.setChecked(True)
        self.describe_people_check.setToolTip(
            "When enabled, the AI prompt includes instructions to describe\n"
            "people visible in the photo (e.g. 'bride and groom',\n"
            "'group of hikers', 'child playing'). Does not attempt\n"
            "to identify individuals by name."
        )
        checks_grid.addWidget(self.describe_people_check, 1, 1)

        self.dedup_keywords_check = QCheckBox(
            "Auto-deduplicate similar keywords (plurals, near-duplicates)"
        )
        self.dedup_keywords_check.setChecked(True)
        checks_grid.addWidget(self.dedup_keywords_check, 2, 0)

        self.face_tags_check = QCheckBox(
            "Incorporate existing face tags (from XMP)"
        )
        self.face_tags_check.setChecked(True)
        self.face_tags_check.setToolTip(
            "Reads person names from face tags written by other software\n"
            "(e.g. Lightroom, digiKam) and adds them to the context and keywords."
        )
        checks_grid.addWidget(self.face_tags_check, 2, 1)

        self.exif_date_fallback_check = QCheckBox(
            "Use EXIF date as fallback when folder date not detected"
        )
        self.exif_date_fallback_check.setChecked(True)
        checks_grid.addWidget(self.exif_date_fallback_check, 3, 0)

        self.gps_lookup_check = QCheckBox(
            "Look up location from photo GPS / metadata"
        )
        self.gps_lookup_check.setChecked(False)
        self.gps_lookup_check.setToolTip(
            "Fills the Location field from each photo's own metadata.\n"
            "Uses the place name your cataloguer (e.g. Lightroom) already\n"
            "resolved — City, State, Country, from the file or its .xmp\n"
            "sidecar — when present, with no network request. Only if no\n"
            "such place name exists does it reverse-geocode the GPS\n"
            "coordinates via OpenStreetMap Nominatim (a free public API,\n"
            "which is an external request). Off by default."
        )
        self.gps_lookup_check.toggled.connect(self._on_gps_lookup_toggled)
        checks_grid.addWidget(self.gps_lookup_check, 3, 1)

        self.gps_overwrite_check = QCheckBox(
            "Overwrite existing location with GPS data"
        )
        self.gps_overwrite_check.setToolTip(
            "When a photo has its own GPS or place name, use that instead of\n"
            "the Location typed in Batch Context. Photos without one still\n"
            "use the typed location."
        )
        self.gps_overwrite_check.setChecked(False)
        self.gps_overwrite_check.setEnabled(False)
        self.gps_lookup_check.toggled.connect(self.gps_overwrite_check.setEnabled)
        checks_grid.addWidget(self.gps_overwrite_check, 4, 0)

        self.sidecar_check = QCheckBox(
            "Write to XMP sidecar for RAW files"
        )
        self.sidecar_check.setChecked(True)
        checks_grid.addWidget(self.sidecar_check, 4, 1)

        self.auto_write_check = QCheckBox(
            "Write to files automatically after generating"
        )
        self.auto_write_check.setChecked(False)
        self.auto_write_check.setToolTip(
            "When on, each photo's metadata is written as soon as it is generated,\n"
            "while the next photo is processed. Photos you edit in Results during\n"
            "the run are written again at the end.\n"
            "Honours your backup, keyword and title/caption options."
        )
        checks_grid.addWidget(self.auto_write_check, 1, 0)

        self.skip_complete_check = QCheckBox(
            "Skip photos that already have a title, caption and keywords"
        )
        self.skip_complete_check.setChecked(False)
        self.skip_complete_check.setToolTip(
            "Leaves those photos out before anything is sent to the model,\n"
            "so you can run a whole folder again and only its new or failed\n"
            "photos are processed. Goes by what's in the file (or its .xmp\n"
            "sidecar), so photos captioned in other software count too.\n"
            "Text the camera wrote by itself doesn't count as a caption.\n"
            "Regenerate (right-click a photo) always processes it."
        )
        checks_grid.addWidget(self.skip_complete_check, 6, 0, 1, 2)

        # Generation options
        gen_options_layout = QHBoxLayout()
        gen_options_layout.setSpacing(12)
        gen_options_layout.addWidget(QLabel("Generate:"))

        self.generate_title_check = QCheckBox("Title")
        self.generate_title_check.setChecked(True)
        gen_options_layout.addWidget(self.generate_title_check)

        self.generate_caption_check = QCheckBox("Caption")
        self.generate_caption_check.setChecked(True)
        gen_options_layout.addWidget(self.generate_caption_check)

        self.generate_keywords_check = QCheckBox("Keywords")
        self.generate_keywords_check.setChecked(True)
        gen_options_layout.addWidget(self.generate_keywords_check)
        gen_options_layout.addStretch()
        checks_grid.addLayout(gen_options_layout, 5, 0, 1, 2)
        options_layout.addLayout(checks_grid)

        existing_row = QHBoxLayout()
        self.text_mode_combos = {}
        for name in ("title", "caption"):
            mode_label = QLabel(f"Existing {name}")
            mode_label.setStyleSheet("font-size: 12px;")
            set_tone(mode_label, "muted")
            mode_label.setFixedWidth(110)
            existing_row.addWidget(mode_label)
            combo = ComboBox()
            for mode_id, mode_text in TEXT_MODES:
                combo.addItem(mode_text, mode_id)
            combo.setFixedWidth(170)
            combo.setToolTip(
                f"What to do when a photo already has a {name}.\n"
                f"Photos without one always get the new {name}.\n"
                "Add to existing puts the new text after what's there. Doing\n"
                "that again to the same files in a later session adds more."
            )
            existing_row.addWidget(combo)
            existing_row.addSpacing(16)
            self.text_mode_combos[name] = combo
        existing_row.addStretch()
        options_layout.addLayout(existing_row)

        sidecar_naming_row = QHBoxLayout()
        sidecar_naming_label = QLabel("DAM")
        sidecar_naming_label.setStyleSheet("font-size: 12px;")
        set_tone(sidecar_naming_label, "muted")
        sidecar_naming_label.setFixedWidth(110)
        sidecar_naming_row.addWidget(sidecar_naming_label)
        self.sidecar_naming_combo = ComboBox()
        self.sidecar_naming_combo.addItems([
            "Adobe / Lightroom / PhotoLab  (photo.xmp)",
            "Darktable / DigiKam  (photo.cr2.xmp)",
        ])
        self.sidecar_naming_combo.setCurrentIndex(0)
        self.sidecar_naming_combo.setFixedWidth(340)
        self.sidecar_naming_combo.setToolTip(
            "How .xmp sidecar files are named, to suit your photo software.\n"
            "Only used when \"Write to XMP sidecar for RAW files\" is ticked."
        )
        sidecar_naming_row.addWidget(self.sidecar_naming_combo)
        sidecar_naming_row.addStretch()
        options_layout.addLayout(sidecar_naming_row)
        self.sidecar_check.toggled.connect(self.sidecar_naming_combo.setEnabled)
        self.sidecar_check.toggled.connect(sidecar_naming_label.setEnabled)

        image_size_row = QHBoxLayout()
        image_size_label = QLabel("Image detail level:")
        image_size_label.setStyleSheet("font-size: 12px;")
        set_tone(image_size_label, "muted")
        image_size_label.setFixedWidth(110)
        image_size_row.addWidget(image_size_label)
        self.image_size_combo = ComboBox()
        self.image_size_combo.addItems([
            "Low (512px)", "Standard (1024px)", "High (2048px)"
        ])
        self.image_size_combo.setCurrentIndex(1)
        self.image_size_combo.setToolTip("Controls the size of the image sent to the AI.\nHigher detail may improve results but is slower.")
        self.image_size_combo.setFixedWidth(200)
        image_size_row.addWidget(self.image_size_combo)
        image_size_row.addStretch()
        options_layout.addLayout(image_size_row)

        response_length_row = QHBoxLayout()
        response_length_label = QLabel("Keyword density:")
        response_length_label.setStyleSheet("font-size: 12px;")
        set_tone(response_length_label, "muted")
        response_length_label.setFixedWidth(110)
        response_length_row.addWidget(response_length_label)
        self.response_length_combo = ComboBox()
        self.response_length_combo.addItems(["Fewer keywords", "Standard", "More keywords"])
        self.response_length_combo.setCurrentIndex(1)
        self.response_length_combo.setFixedWidth(200)
        response_length_row.addWidget(self.response_length_combo)
        response_length_row.addStretch()
        options_layout.addLayout(response_length_row)

        settings_layout.addWidget(options_group)
        settings_layout.addStretch()

        self.tabs.addTab(settings_tab, "Settings")

        # ── Keywords Tab ──
        keywords_tab = QWidget()
        kw_layout = QVBoxLayout(keywords_tab)

        kw_desc = QLabel(
            "Optional: supply a keyword vocabulary. The model will prefer "
            "these terms where applicable, giving you consistent keywording."
        )
        kw_desc.setWordWrap(True)
        kw_desc.setStyleSheet("font-size: 12px; margin-bottom: 8px;")
        set_tone(kw_desc, "muted")
        kw_layout.addWidget(kw_desc)

        self.keywords_edit = QPlainTextEdit()
        self.keywords_edit.setPlaceholderText(
            "One keyword per line, or comma-separated.\n\n"
            "landscape, seascape, golden hour, blue hour,\n"
            "sunrise, sunset, cloudy, stormy, misty..."
        )
        kw_layout.addWidget(self.keywords_edit)

        kw_btn_row = QHBoxLayout()
        load_kw_btn = QPushButton("Load from File")
        load_kw_btn.clicked.connect(self._load_keywords)
        kw_btn_row.addWidget(load_kw_btn)
        clear_kw_btn = QPushButton("Clear")
        clear_kw_btn.clicked.connect(self.keywords_edit.clear)
        kw_btn_row.addWidget(clear_kw_btn)
        kw_btn_row.addStretch()
        kw_layout.addLayout(kw_btn_row)

        lr_group = QGroupBox("LIGHTROOM KEYWORD LIST")
        lr_layout = QVBoxLayout(lr_group)
        lr_desc = QLabel(
            "Optional: match generated keywords to your own Lightroom keywords, "
            "including their hierarchy and synonyms. In Lightroom Classic, choose "
            "Metadata → Export Keywords, then import that file here. If you "
            "export to the same file again, the changes are picked up."
        )
        lr_desc.setWordWrap(True)
        lr_desc.setStyleSheet("font-size: 12px;")
        set_tone(lr_desc, "muted")
        lr_layout.addWidget(lr_desc)
        lr_row = QHBoxLayout()
        lr_import_btn = QPushButton("Import Lightroom Keywords…")
        lr_import_btn.clicked.connect(self._import_keyword_tree)
        lr_row.addWidget(lr_import_btn)
        self.remove_tree_btn = QPushButton("Remove")
        self.remove_tree_btn.clicked.connect(lambda: self._set_keyword_tree(""))
        lr_row.addWidget(self.remove_tree_btn)
        self.new_keywords_btn = QPushButton("Review New Keywords…")
        self.new_keywords_btn.setToolTip(
            "Go through the words the AI used that aren't in your list, and add\n"
            "the useful ones as keywords or synonyms. Also makes a file to\n"
            "import into Lightroom. For words that fit several keywords, choose\n"
            "the one to use.")
        self.new_keywords_btn.clicked.connect(self._review_new_keywords)
        self.saved_choices_btn = QPushButton("Saved Choices…")
        self.saved_choices_btn.setToolTip(
            "The words you chose one keyword for, and those you don't want to\n"
            "see in the review. Remove one to be asked about it again.")
        self.saved_choices_btn.clicked.connect(self._edit_saved_choices)
        self.keyword_tree_label = QLabel()
        lr_row.addWidget(self.keyword_tree_label, 1)
        lr_layout.addLayout(lr_row)
        review_row = QHBoxLayout()
        review_row.addWidget(self.new_keywords_btn)
        review_row.addWidget(self.saved_choices_btn)
        review_row.addStretch()
        lr_layout.addLayout(review_row)
        self.strict_keywords_check = QCheckBox(
            "Strict: only write keywords that are in this list")
        self.strict_keywords_check.setToolTip(
            "Leaves out generated keywords, names from face tags and keywords\n"
            "typed in Results if they aren't in the list. Anything left out is\n"
            "shown in the Log. Keywords already in a file aren't affected when\n"
            "appending."
        )
        lr_layout.addWidget(self.strict_keywords_check)
        kw_layout.addWidget(lr_group)
        self._keyword_tree = None
        self._keyword_tree_path = ""
        self._keyword_tree_mtime = None
        self._keyword_choices = {}  # word -> path, for words that fit several
        self._ignored_keywords = []  # lower case, left out of the review
        self._update_keyword_tree_ui()

        self.tabs.addTab(keywords_tab, "Keywords")

        # ── Folder Presets Tab ──
        presets_tab = QWidget()
        presets_layout = QVBoxLayout(presets_tab)

        presets_desc = QLabel(
            "Define rules to auto-apply prompt presets or keyword files based on "
            "folder names. When photos are loaded, if the detected folder name "
            "contains a match, the corresponding preset/keywords are applied."
        )
        presets_desc.setWordWrap(True)
        presets_desc.setStyleSheet("font-size: 12px; margin-bottom: 8px;")
        set_tone(presets_desc, "muted")
        presets_layout.addWidget(presets_desc)

        self.presets_table = QTableWidget()
        self.presets_table.setColumnCount(3)
        self.presets_table.setHorizontalHeaderLabels(["Folder Contains", "Prompt Preset", "Keywords File"])
        self.presets_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.presets_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.presets_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.presets_table.verticalHeader().setVisible(False)
        self.presets_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.presets_table.setSelectionMode(QAbstractItemView.SingleSelection)
        presets_layout.addWidget(self.presets_table)

        presets_btn_row = QHBoxLayout()
        add_preset_btn = QPushButton("Add Rule")
        add_preset_btn.clicked.connect(self._add_folder_preset)
        presets_btn_row.addWidget(add_preset_btn)
        remove_preset_btn = QPushButton("Remove Selected")
        remove_preset_btn.clicked.connect(self._remove_folder_preset)
        presets_btn_row.addWidget(remove_preset_btn)
        presets_btn_row.addStretch()
        presets_layout.addLayout(presets_btn_row)

        self.tabs.addTab(presets_tab, "Folder Presets")

        # ── Results Tab ──
        results_tab = QWidget()
        results_layout = QVBoxLayout(results_tab)
        results_layout.setContentsMargins(0, 0, 0, 0)
        results_layout.setSpacing(0)

        results_splitter = QSplitter(Qt.Horizontal)
        results_splitter.setHandleWidth(3)

        # Left: file list
        results_list_widget = QWidget()
        results_list_layout = QVBoxLayout(results_list_widget)
        results_list_layout.setContentsMargins(0, 0, 0, 0)
        results_list_layout.setSpacing(4)

        self.results_table = QTableWidget()
        self.results_table.setColumnCount(2)
        self.results_table.setHorizontalHeaderLabels(["", "Filename"])
        self.results_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.results_table.setColumnWidth(0, 16)
        self.results_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.results_table.verticalHeader().setVisible(False)
        self.results_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.results_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.results_table.setShowGrid(False)
        self.results_table.setAlternatingRowColors(True)
        self.results_table.currentCellChanged.connect(self._on_result_selected)
        results_list_layout.addWidget(self.results_table)

        results_nav_row = QHBoxLayout()
        self.results_prev_btn = QPushButton()
        self._set_button_icon(self.results_prev_btn, "Prev", "go-previous", "◀")
        self.results_prev_btn.setFixedHeight(28)
        self.results_prev_btn.setStyleSheet("font-size: 11px; padding: 2px 10px;")
        self.results_prev_btn.clicked.connect(self._results_prev)
        results_nav_row.addWidget(self.results_prev_btn)

        self.results_pos_label = QLabel("0 / 0")
        self.results_pos_label.setAlignment(Qt.AlignCenter)
        self.results_pos_label.setStyleSheet("font-size: 11px;")
        set_tone(self.results_pos_label, "muted")
        results_nav_row.addWidget(self.results_pos_label)

        self.results_next_btn = QPushButton()
        self._set_button_icon(self.results_next_btn, "Next", "go-next", "▶")
        self.results_next_btn.setFixedHeight(28)
        self.results_next_btn.setStyleSheet("font-size: 11px; padding: 2px 10px;")
        self.results_next_btn.clicked.connect(self._results_next)
        results_nav_row.addWidget(self.results_next_btn)
        results_list_layout.addLayout(results_nav_row)

        self.edit_keywords_btn = QPushButton("Edit Keywords of Selected…")
        self.edit_keywords_btn.setToolTip(
            "Add or remove keywords on several photos. Select them with Ctrl or\n"
            "Shift, or press Ctrl+A for all.")
        self.edit_keywords_btn.setStyleSheet("font-size: 11px; padding: 4px 10px;")
        self.edit_keywords_btn.clicked.connect(self._edit_selected_keywords)
        results_list_layout.addWidget(self.edit_keywords_btn)

        results_splitter.addWidget(results_list_widget)

        # Right: detail/edit panel
        detail_widget = QWidget()
        detail_layout = QVBoxLayout(detail_widget)
        # Right margin leaves room for the scroll bar beside the copy buttons.
        detail_layout.setContentsMargins(8, 0, 14, 0)
        detail_layout.setSpacing(8)

        # Folder path in results
        self.detail_folder = QLabel("")
        self.detail_folder.setStyleSheet(
            "font-size: 11px; border: none; padding: 0;"
        )
        set_tone(self.detail_folder, "muted")
        detail_layout.addWidget(self.detail_folder)

        # Filename header
        self.detail_filename = QLabel("Select a photo to view metadata")
        self.detail_filename.setStyleSheet(
            "font-size: 14px; font-weight: 600; "
            "padding: 4px 0; border: none;"
        )
        set_tone(self.detail_filename, "accent")
        detail_layout.addWidget(self.detail_filename)

        # Photo preview
        self.detail_preview = QLabel()
        self.detail_preview.setObjectName("detailPreview")
        self.detail_preview.setFixedHeight(380)
        # Ignore the pixmap's width when sizing: otherwise a 720px preview
        # forces the panel wider than its scroll area and the right-hand edge
        # (including the copy buttons) is clipped off.
        self.detail_preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.detail_preview.setAlignment(Qt.AlignCenter)
        self.detail_preview.setText("No preview")
        detail_layout.addWidget(self.detail_preview)

        # Title
        self.detail_title_label = QLabel("TITLE")
        self.detail_title_label.setStyleSheet(
            "font-size: 10px; font-weight: 600; "
            "letter-spacing: 1px; margin-top: 4px; border: none;"
        )
        set_tone(self.detail_title_label, "muted")
        detail_layout.addLayout(self._field_header(
            self.detail_title_label,
            self._make_copy_button(lambda: self.detail_title.text(), "title")))
        self.detail_title = QLineEdit()
        self.detail_title.setPlaceholderText("Title")
        self.detail_title.textChanged.connect(self._on_detail_edited)
        detail_layout.addWidget(self.detail_title)

        # Caption
        self.detail_caption_label = QLabel("CAPTION")
        self.detail_caption_label.setStyleSheet(
            "font-size: 10px; font-weight: 600; "
            "letter-spacing: 1px; margin-top: 4px; border: none;"
        )
        set_tone(self.detail_caption_label, "muted")
        detail_layout.addLayout(self._field_header(
            self.detail_caption_label,
            self._make_copy_button(
                lambda: self.detail_caption.toPlainText(), "caption")))
        self.detail_caption = QTextEdit()
        self.detail_caption.setPlaceholderText("Caption / description")
        self.detail_caption.setMinimumHeight(80)
        self.detail_caption.setMaximumHeight(140)
        self.detail_caption.textChanged.connect(self._on_detail_edited)
        detail_layout.addWidget(self.detail_caption)

        # Keywords
        kw_label = QLabel("KEYWORDS")
        kw_label.setStyleSheet(
            "font-size: 10px; font-weight: 600; "
            "letter-spacing: 1px; margin-top: 4px; border: none;"
        )
        set_tone(kw_label, "muted")
        detail_layout.addLayout(self._field_header(
            kw_label,
            self._make_copy_button(
                lambda: self.detail_keywords.toPlainText(), "keywords")))
        self.detail_keywords = QTextEdit()
        self.detail_keywords.setPlaceholderText(
            "Comma-separated keywords"
        )
        self.detail_keywords.setMinimumHeight(80)
        self.detail_keywords.setMaximumHeight(120)
        self.detail_keywords.textChanged.connect(self._on_detail_edited)
        detail_layout.addWidget(self.detail_keywords)

        # Keyword count
        self.kw_count_label = QLabel("")
        self.kw_count_label.setStyleSheet("font-size: 11px; border: none;")
        set_tone(self.kw_count_label, "hint")
        detail_layout.addWidget(self.kw_count_label)

        # Posts: one box per platform, shown only when the photo has one.
        self.posts_header = QLabel("POSTS · copy and paste, not written to the file")
        self.posts_header.setStyleSheet(
            "font-size: 10px; font-weight: 700; "
            "letter-spacing: 1px; margin-top: 10px; border: none;"
        )
        set_tone(self.posts_header, "accent")
        self.write_posts_btn = QPushButton("Write posts")
        self.write_posts_btn.setFixedHeight(26)
        self.write_posts_btn.setStyleSheet("font-size: 11px; padding: 2px 12px;")
        self.write_posts_btn.clicked.connect(self._write_posts_for_current)
        posts_row = QHBoxLayout()
        posts_row.setContentsMargins(0, 0, 0, 0)
        posts_row.addWidget(self.posts_header)
        posts_row.addStretch()
        posts_row.addWidget(self.write_posts_btn)
        self.posts_row_widget = QWidget()
        self.posts_row_widget.setLayout(posts_row)
        self.posts_row_widget.setVisible(False)
        detail_layout.addWidget(self.posts_row_widget)
        self.post_boxes = {}
        for pid, label, limit, _ in POST_TARGETS:
            box = QWidget()
            box_layout = QVBoxLayout(box)
            box_layout.setContentsMargins(0, 0, 0, 0)
            box_layout.setSpacing(4)
            name = QLabel(label.upper())
            name.setStyleSheet(
                "font-size: 10px; font-weight: 600; "
                "letter-spacing: 1px; margin-top: 4px; border: none;"
            )
            set_tone(name, "muted")
            count = QLabel("")
            count.setStyleSheet("font-size: 11px; border: none;")
            set_tone(count, "hint")
            edit = QTextEdit()
            # Tall enough to read a typical post without an inner scroll bar;
            # the short formats get short boxes.
            short = limit is not None and limit <= 300
            edit.setMinimumHeight(78 if short else 128)
            edit.setMaximumHeight(110 if short else 220)
            edit.textChanged.connect(self._on_post_edited)
            btn = self._make_copy_button(
                lambda e=edit: e.toPlainText(), f"{label} post")
            head = self._field_header(name, btn)
            head.insertWidget(2, count)
            box_layout.addLayout(head)
            box_layout.addWidget(edit)
            box.setVisible(False)
            detail_layout.addWidget(box)
            self.post_boxes[pid] = (box, edit, count, btn)

        detail_layout.addStretch()

        # Scrollable, since a photo with several posts runs well past the
        # height of the window.
        detail_scroll = QScrollArea()
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setFrameShape(QFrame.NoFrame)
        detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        detail_scroll.setWidget(detail_widget)
        results_splitter.addWidget(detail_scroll)
        results_splitter.setSizes([250, 500])

        results_layout.addWidget(results_splitter)
        self._results_tab_index = self.tabs.addTab(results_tab, "Results")

        # Track which result is selected. The row moves as photos finish, so
        # the photo itself is kept too.
        self._current_result_index = -1
        self._discard_results = False  # the running batch was cleared
        self._results_rows = []      # the photo on each row of the list
        self._results_photo = None   # the photo the user is looking at
        self._run_photos = []
        self._write_worker = None
        self._preview_worker = None
        self._suggester = None
        self._reset_auto_write()
        self._detail_metadata = None  # what the detail panel was filled from
        self._updating_detail = False

        # ── Log Tab ──
        log_tab = QWidget()
        log_layout = QVBoxLayout(log_tab)
        self.log_text = QPlainTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setStyleSheet(
            "font-family: 'SF Mono', 'Fira Code', 'Consolas', monospace; "
            "font-size: 11px; "
        )
        set_tone(self.log_text, "muted")
        log_layout.addWidget(self.log_text)
        self.tabs.addTab(log_tab, "Log")

        right_layout.addWidget(self.tabs, 1)

        # ── Action buttons ──
        action_row = QHBoxLayout()

        self.generate_btn = QPushButton()
        self._set_button_icon(self.generate_btn, "Generate Metadata", "media-playback-start", "▶")
        self.generate_btn.setObjectName("primaryBtn")
        self.generate_btn.setMinimumHeight(40)
        self.generate_btn.clicked.connect(self._start_processing)
        action_row.addWidget(self.generate_btn)

        self.stop_btn = QPushButton()
        self._set_button_icon(self.stop_btn, "Stop", "media-playback-stop", "■")
        self.stop_btn.setObjectName("dangerBtn")
        self.stop_btn.setMinimumHeight(40)
        self.stop_btn.setVisible(False)
        self.stop_btn.clicked.connect(self._stop_processing)
        action_row.addWidget(self.stop_btn)

        self.preview_btn = QPushButton("Check Changes…")
        self.preview_btn.setObjectName("exportBtn")
        self.preview_btn.setMinimumHeight(40)
        self.preview_btn.setToolTip(
            "Shows what each file has now and what it will have after writing.\n"
            "Nothing is written until you confirm.")
        self.preview_btn.setEnabled(False)
        self.preview_btn.clicked.connect(self._preview_write)
        action_row.addWidget(self.preview_btn)

        self.write_btn = QPushButton()
        self._set_button_icon(self.write_btn, "Write Metadata to Files", "document-save", "💾")
        self.write_btn.setObjectName("writeBtn")
        self.write_btn.setMinimumHeight(40)
        self.write_btn.setEnabled(False)
        self.write_btn.clicked.connect(self._write_metadata)
        action_row.addWidget(self.write_btn)

        self.export_btn = QPushButton()
        self._set_button_icon(self.export_btn, "Export CSV", "edit-copy", "📋")
        self.export_btn.setObjectName("exportBtn")
        self.export_btn.setMinimumHeight(40)
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._export_csv)
        action_row.addWidget(self.export_btn)

        self.import_btn = QPushButton()
        self._set_button_icon(self.import_btn, "Import CSV", "document-open", "📥")
        self.import_btn.setObjectName("exportBtn")
        self.import_btn.setMinimumHeight(40)
        self.import_btn.clicked.connect(self._import_csv)
        action_row.addWidget(self.import_btn)

        action_row.addStretch()
        self.toggle_theme_btn = QPushButton()
        self.toggle_theme_btn.setMinimumHeight(40)
        self.toggle_theme_btn.clicked.connect(self._toggle_theme)
        action_row.addWidget(self.toggle_theme_btn)

        right_layout.addLayout(action_row)

        # Progress bar (for loading, generating, writing)
        self.progress_bar = QProgressBar()
        self.progress_bar.setVisible(False)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(6)
        right_layout.addWidget(self.progress_bar)

        # Status bar
        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("statusLabel")
        right_layout.addWidget(self.status_label)

        splitter.addWidget(right_panel)
        splitter.setSizes([400, 700])

        main_layout.addWidget(splitter, 1)

        # ── Footer with logo ──
        logo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logo.png")
        if os.path.exists(logo_path):
            footer = QHBoxLayout()
            footer.setContentsMargins(0, 4, 0, 0)
            logo_label = QLabel()
            logo_pixmap = QPixmap(logo_path)
            logo_pixmap = logo_pixmap.scaledToHeight(32, Qt.SmoothTransformation)
            logo_label.setPixmap(logo_pixmap)
            logo_label.setStyleSheet("border: none; opacity: 0.6;")
            footer.addWidget(logo_label)
            footer.addStretch()
            main_layout.addLayout(footer)

        # Kick off model check
        self._refresh_timer.start(500)

    def _on_backend_changed(self, index):
        """Reconfigure UI when backend is switched."""
        self._forget_own_url()
        self._model_check += 1  # ignore a check still running for the old one
        self._refresh_timer.stop()
        self.refresh_btn.setEnabled(True)
        # 0: Ollama, 1: LM Studio, 2: OpenAI API
        is_openai_api = (index == 2)

        self.ollama_url.setReadOnly(is_openai_api)
        self.refresh_btn.setVisible(not is_openai_api)
        self.recommend_btn.setVisible(not is_openai_api)
        self.model_combo.setEditable(False) # Always false for now

        if is_openai_api:
            self.ollama_url.setText("https://api.openai.com")
            self.api_key_edit.setPlaceholderText("Required for OpenAI API")
            self.api_key_label.setText("API Key:*")
            self.model_combo.clear()
            self.model_combo.addItems([
                "gpt-4o", "gpt-4-turbo", "gpt-4o-mini"
            ])
            self._set_status_pill("● OpenAI API", "on")
        else:
            self.api_key_edit.setPlaceholderText("Optional, for remote/hosted models")
            self.api_key_label.setText("API Key:")
            if index == 0: # Ollama
                self.ollama_url.setText("http://localhost:11434")
            else: # LM Studio
                self.ollama_url.setText("http://localhost:1234")
            # Trigger a refresh to discover models for the new backend
            # The old backend's models don't apply to the new one
            self.model_combo.clear()
            self._refresh_timer.start(100)

        self._save_backend(index)

    def _save_backend(self, index):
        backend_map = {0: "ollama", 1: "openai", 2: "openai_api"}
        self.backend = backend_map.get(index, "ollama")
        self.settings.setValue("backend", self.backend)

    def _forget_own_url(self, *_):
        """The user chose another address, so there is none to go back to."""
        self._own_url = ""

    def _save_url(self):
        self.settings.setValue("ollama_url", self._own_url or self.ollama_url.text())

    def _on_url_changed(self, text: str):
        """Disable model recommender if URL is not local."""
        if "localhost" in text or "127.0.0.1" in text:
            self.recommend_btn.setText("Recommend Model")
            self.recommend_btn.setToolTip("Detect your GPU/RAM and recommend the best model")
        else:
            self.recommend_btn.setText("Suggest Models")
            self.recommend_btn.setToolTip("Show a list of recommended models to install on your remote server")
        self.recommend_btn.setEnabled(True)

    def _toggle_theme(self):
        """Toggle between light and dark themes."""
        self.current_theme = "light" if self.current_theme == "dark" else "dark"
        self._apply_theme()
        for row in range(min(len(self.photos), self.photo_table.rowCount())):
            self._colour_photo_row(row)

    # ── Settings persistence ──

    def _load_settings(self):
        backend = self.settings.value("backend", "ollama")
        backend_map = {"ollama": 0, "openai": 1, "openai_api": 2}
        backend_idx = backend_map.get(backend, 0)
        self.backend_combo.setCurrentIndex(backend_idx)
        self._on_backend_changed(backend_idx) # Apply UI changes, but don't refresh models yet

        url = self.settings.value("ollama_url", "http://localhost:11434")
        # Migrate anyone who accidentally saved the wrong default
        if not url:
            url = "http://localhost:11434"
        self.ollama_url.setText(url)
        self._load_api_key()
        timeout = self.settings.value("timeout", "180")
        self.timeout_spinbox.setValue(int(timeout))
        self.parallel_spinbox.setValue(int(self.settings.value("parallel", "1")))
        prompt = self.settings.value("prompt", "")
        if prompt:
            self.prompt_edit.setText(prompt)
        # batch settings
        photographer = self.settings.value("photographer", "")
        if photographer:
            self.context_fields["ctx_photographer"].setText(photographer)
        backup = self.settings.value("create_backup", "true")
        # options settings
        self.backup_check.setChecked(backup == "true")
        append_kw = self.settings.value("append_keywords", "false")
        self.append_keywords_check.setChecked(append_kw == "true")
        # Before 1.8.3 one checkbox covered both the title and the caption
        old_skip = self.settings.value("skip_existing", "false") == "true"
        for name, combo in self.text_mode_combos.items():
            mode = self.settings.value(
                f"{name}_mode", "keep" if old_skip else "replace")
            combo.setCurrentIndex(max(combo.findData(mode), 0))
        auto_write = self.settings.value("auto_write", "false")
        self.auto_write_check.setChecked(auto_write == "true")
        gps_overwrite = self.settings.value("gps_overwrite", "false")
        self.gps_overwrite_check.setChecked(gps_overwrite == "true")
        self.skip_complete_check.setChecked(
            self.settings.value("skip_complete", "false") == "true")
        sidecar = self.settings.value("use_sidecar", "true")
        self.sidecar_check.setChecked(sidecar == "true")
        face_tags = self.settings.value("use_face_tags", "true")
        self.face_tags_check.setChecked(face_tags == "true")
        sidecar_naming = self.settings.value("sidecar_naming", "0")
        self.sidecar_naming_combo.setCurrentIndex(int(sidecar_naming))
        image_size = self.settings.value("image_size", "1")
        self.image_size_combo.setCurrentIndex(int(image_size))
        response_length = self.settings.value("response_length", "1")
        self.response_length_combo.setCurrentIndex(int(response_length))
        # keywords
        keywords_vocab = self.settings.value("keywords_vocab", "")
        if keywords_vocab:
            self.keywords_edit.setPlainText(keywords_vocab)
        self.strict_keywords_check.setChecked(
            self.settings.value("strict_keywords", "false") == "true")
        try:
            saved = json.loads(str(self.settings.value("keyword_choices", "") or "{}"))
            self._keyword_choices = dict(saved.get("choices", {}))
            self._ignored_keywords = list(saved.get("ignored", []))
        except (ValueError, TypeError, AttributeError):
            self.log("The saved keyword choices couldn't be read")
        self._set_keyword_tree(str(self.settings.value("keyword_tree_path", "") or ""))
        # apply theme settings
        self.current_theme = self.settings.value("theme", "dark")
        self._apply_theme()
        # load presets
        # These used to reset on every launch, so a ticked location lookup
        # silently turned itself off between sessions (#18 follow-up).
        gps_lookup = self.settings.value("gps_lookup", "false")
        # Restoring a ticked box must not re-open the one-time consent dialog.
        self.gps_lookup_check.blockSignals(True)
        self.gps_lookup_check.setChecked(gps_lookup == "true")
        self.gps_lookup_check.blockSignals(False)
        self.gps_overwrite_check.setEnabled(gps_lookup == "true")
        folder_context = self.settings.value("folder_context", "true")
        self.folder_context_check.setChecked(folder_context == "true")
        clock = self.settings.value("gpx_camera_clock", "Auto")
        idx = self.gpx_offset_combo.findText(str(clock))
        if idx >= 0:
            self.gpx_offset_combo.setCurrentIndex(idx)
        exif_date_fallback = self.settings.value("exif_date_fallback", "true")
        self.exif_date_fallback_check.setChecked(exif_date_fallback == "true")
        idx = self.file_style_combo.findData(
            self.settings.value("file_style", "catalogue"))
        self.file_style_combo.setCurrentIndex(max(idx, 0))
        saved_posts = set(filter(None, str(
            self.settings.value("post_targets", "") or "").split(",")))
        for pid, cb in self.post_checks.items():
            cb.setChecked(pid in saved_posts)
        self.first_person_check.setChecked(
            self.settings.value("posts_first_person", "false") == "true")
        self.batch_posts_check.setChecked(
            self.settings.value("posts_in_batch", "false") == "true")
        self._update_first_person_enabled()
        self._load_folder_presets()

        generate_title = self.settings.value("generate_title", "true")
        self.generate_title_check.setChecked(generate_title == "true")
        generate_caption = self.settings.value("generate_caption", "true")
        self.generate_caption_check.setChecked(generate_caption == "true")
        generate_keywords = self.settings.value("generate_keywords", "true")
        self.generate_keywords_check.setChecked(generate_keywords == "true")




    # ── API key (system keyring) ──
    # The settings only record that a key was saved, so the keyring is left
    # alone, and never asks to be unlocked, for people who don't use one.

    def _load_api_key(self):
        self._saved_api_key = ""
        old = str(self.settings.value("api_key", "") or "")
        if old:
            # Up to 1.8.5.2 the key was stored in the settings as plain text
            self.api_key_edit.setText(old)
            if self._save_api_key():
                self.log("Moved the API key from the settings file to the "
                         "system keyring.")
            return
        self.settings.remove("api_key")
        if self.settings.value("api_key_in_keyring", "false") != "true":
            return
        try:
            self._saved_api_key = secret_store.load_api_key()
            self.api_key_edit.setText(self._saved_api_key)
        except secret_store.SecretStoreError as e:
            self.log(f"Could not read the API key from the system keyring: {e}")

    def _save_api_key(self):
        """Save the key if it changed. Returns False if the keyring failed:
        the key then works until the app closes, but isn't written to disk."""
        key = self.api_key_edit.text().strip()
        if key == self._saved_api_key:
            return True
        try:
            secret_store.save_api_key(key)
        except secret_store.SecretStoreError as e:
            self.log(f"Could not save the API key in the system keyring: {e}. "
                     "It will be used until PhotoScribe closes.")
            self.status_label.setText("API key not saved: see the Log tab")
            return False
        self._saved_api_key = key
        self.settings.setValue("api_key_in_keyring", "true" if key else "false")
        self.settings.remove("api_key")
        self.settings.sync()
        return True

    def _save_settings(self):
        # Persist settings
        
        # LLM settings
        self._save_url()
        self._save_api_key()
        self.settings.setValue("timeout", self.timeout_spinbox.value())
        self.settings.setValue("parallel", self.parallel_spinbox.value())
        self.settings.setValue("prompt", self.prompt_edit.toPlainText())
        self.settings.setValue("backend", self.backend)

        # Batch settings
        self.settings.setValue(
            "create_backup",
            "true" if self.backup_check.isChecked() else "false"
        )
        self.settings.setValue(
            "append_keywords",
            "true" if self.append_keywords_check.isChecked() else "false"
        )
        for name in self.text_mode_combos:
            self.settings.setValue(f"{name}_mode", self._text_mode(name))
        self.settings.setValue(
            "auto_write",
            "true" if self.auto_write_check.isChecked() else "false"
        )
        self.settings.setValue(
            "gps_overwrite",
            "true" if self.gps_overwrite_check.isChecked() else "false"
        )
        self.settings.setValue(
            "skip_complete",
            "true" if self.skip_complete_check.isChecked() else "false"
        )
        self.settings.setValue(
            "use_sidecar",
            "true" if self.sidecar_check.isChecked() else "false"
        )
        self.settings.setValue(
            "gps_lookup",
            "true" if self.gps_lookup_check.isChecked() else "false"
        )
        self.settings.setValue(
            "gpx_camera_clock", self.gpx_offset_combo.currentText())
        self.settings.setValue(
            "folder_context",
            "true" if self.folder_context_check.isChecked() else "false"
        )
        self.settings.setValue(
            "exif_date_fallback",
            "true" if self.exif_date_fallback_check.isChecked() else "false"
        )
        self.settings.setValue(
            "file_style", self.file_style_combo.currentData() or "catalogue")
        self.settings.setValue(
            "post_targets", ",".join(self._selected_post_targets()))
        self.settings.setValue(
            "posts_first_person",
            "true" if self.first_person_check.isChecked() else "false"
        )
        self.settings.setValue(
            "posts_in_batch",
            "true" if self.batch_posts_check.isChecked() else "false"
        )
        self.settings.setValue("sidecar_naming", str(self.sidecar_naming_combo.currentIndex()))
        self.settings.setValue("response_length", str(self.response_length_combo.currentIndex()))
        self.settings.setValue(
            "use_face_tags",
            "true" if self.face_tags_check.isChecked() else "false"
        )
        self.settings.setValue("sidecar_naming", str(self.sidecar_naming_combo.currentIndex()))
        self.settings.setValue("image_size", str(self.image_size_combo.currentIndex()))
        self.settings.setValue("response_length", str(self.response_length_combo.currentIndex()))
        # batch context
        self.settings.setValue("photographer", self.context_fields["ctx_photographer"].text())
        # keywords
        self.settings.setValue("keywords_vocab", self.keywords_edit.toPlainText())
        self.settings.setValue("keyword_tree_path", self._keyword_tree_path)
        self.settings.setValue(
            "strict_keywords",
            "true" if self.strict_keywords_check.isChecked() else "false")
        # save current theme
        self.settings.setValue("theme", self.current_theme)
        self._save_folder_presets()
        self.settings.setValue(
            "generate_title",
            "true" if self.generate_title_check.isChecked() else "false"
        )
        self.settings.setValue(
            "generate_caption",
            "true" if self.generate_caption_check.isChecked() else "false"
        )
        self.settings.setValue(
            "generate_keywords",
            "true" if self.generate_keywords_check.isChecked() else "false"
        )



    def _background_threads(self):
        """Every worker thread the window may own, running or not."""
        names = ("worker", "_posts_worker", "_write_worker", "_file_loader",
                 "_pull_thread", "_preview_worker", "_suggester")
        return [t for t in (getattr(self, n, None) for n in names) if t is not None]

    def _hard_exit(self):
        """Leave at once, skipping interpreter teardown. Only used when a
        worker thread won't stop: tearing down with a QThread still running
        makes Qt abort the process, which Windows reports as a crash."""
        os._exit(0)

    def closeEvent(self, event):
        writer = getattr(self, "_write_worker", None)
        if (writer is not None and writer.isRunning()) or self._write_queue:
            reply = QMessageBox.question(
                self, "Still writing metadata",
                "PhotoScribe is still writing metadata to your files.\n\n"
                "Quit anyway? Files already written are fine, but the rest "
                "won't be written.",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            if reply != QMessageBox.Yes:
                event.ignore()
                return
        # Nothing that still arrives may start another write
        self._reset_auto_write()
        self._run_photos = []
        self._discard_results = self.worker is not None

        self._save_settings()
        # Save progress if there are processed photos
        if any(p.status == "done" for p in self.photos):
            self._save_progress()

        # Ask every worker to stop, then give each a moment. Closing the
        # window used to wait only for the generation worker, so quitting
        # during a write (or a stalled one) tore the app down around a live
        # thread and Qt aborted: "QThread: Destroyed while thread is still
        # running".
        threads = self._background_threads()
        for t in threads:
            if t.isRunning() and hasattr(t, "cancel"):
                t.cancel()
        still_running = [t for t in threads if t.isRunning() and not t.wait(4000)]
        if still_running:
            # e.g. a model request that hasn't timed out yet. Everything worth
            # keeping is already saved above.
            self.settings.sync()
            self._hard_exit()
        event.accept()

    # ── Logging ──

    def _text_mode(self, name):
        """replace, keep or add, for "title" or "caption"."""
        return self.text_mode_combos[name].currentData() or "replace"

    def _image_size(self):
        """Longest side, in pixels, of the images sent to the model."""
        return {0: 512, 1: 1024, 2: 2048}.get(
            self.image_size_combo.currentIndex(), 1024)

    def _worker_settings(self, post_targets, posts_only=False, photos=None):
        """Everything a generation run needs from the UI, shared by Generate
        and by Write posts so the two can't drift apart."""
        max_tokens_map = {0: 2048, 1: 4096, 2: 8192}
        base = 1024 if posts_only else max_tokens_map.get(
            self.response_length_combo.currentIndex(), 2048)
        return dict(
            photos=self.photos if photos is None else photos,
            model=self.model_combo.currentText(),
            prompt=self.prompt_edit.toPlainText(),
            context=self._get_context_string(),
            ollama_url=self.ollama_url.text().rstrip("/"),
            api_key=self.api_key_edit.text().strip() or (
                os.environ.get("OPENAI_API_KEY")
                if self.backend == "openai_api" else None),
            timeout=self.timeout_spinbox.value(),
            parallel=self.parallel_spinbox.value(),
            image_size=self._image_size(),
            prompt_skills=self._prompt_skills,
            use_face_tags=self.face_tags_check.isChecked(),
            generate_title=self.generate_title_check.isChecked(),
            generate_caption=self.generate_caption_check.isChecked(),
            generate_keywords=self.generate_keywords_check.isChecked(),
            keywords_list=self._get_keywords_list(),
            keyword_tree=self._keyword_tree,
            strict_keywords=self._strict_keywords(),
            backend=getattr(self, "backend", "ollama"),
            # Each post adds a few hundred tokens of output on top.
            max_tokens=base + 300 * len(post_targets),
            describe_people=self.describe_people_check.isChecked(),
            title_mode=self._text_mode("title"),
            caption_mode=self._text_mode("caption"),
            use_sidecar=self.sidecar_check.isChecked(),
            adobe_naming=self.sidecar_naming_combo.currentIndex() == 0,
            gps_lookup=self.gps_lookup_check.isChecked(),
            has_manual_location=bool(
                self.context_fields["ctx_location"].text().strip()),
            gps_overwrite=self.gps_overwrite_check.isChecked(),
            exif_date=self.exif_date_fallback_check.isChecked(),
            has_manual_date=bool(
                self.context_fields["ctx_datetime"].text().strip()),
            file_style=self.file_style_combo.currentData() or "catalogue",
            post_targets=post_targets,
            first_person=self.first_person_check.isChecked(),
            posts_only=posts_only,
            skip_complete=self.skip_complete_check.isChecked(),
            force_paths=getattr(self, "_force_paths", None),
        )

    def _write_posts_for_current(self):
        """Results → Write posts: write the ticked posts for the photo on
        screen, leaving its title, caption and keywords alone."""
        targets = self._selected_post_targets()
        completed = self._get_completed_photos()
        idx = self._current_result_index
        if not targets or not (0 <= idx < len(completed)):
            return
        if (self.worker and self.worker.isRunning()) or \
                (self._posts_worker and self._posts_worker.isRunning()):
            self.status_label.setText("Wait for the current generation to finish")
            return
        if not self.model_combo.currentText():
            self.status_label.setText("No model selected — click Refresh to connect")
            return
        photo = completed[idx]
        self._posts_photo = photo
        self._posts_worker = OllamaWorker(**self._worker_settings(
            post_targets=targets, posts_only=True, photos=[photo]))
        self._posts_worker.result.connect(self._on_posts_result)
        self._posts_worker.log_message.connect(self.log)
        self._posts_worker.finished_all.connect(self._on_posts_finished)
        self.write_posts_btn.setEnabled(False)
        self.write_posts_btn.setText("Writing posts…")
        self.status_label.setText(f"Writing posts for {photo.filename}…")
        self._posts_worker.start()

    def _on_posts_result(self, index, result):
        photo = getattr(self, "_posts_photo", None)
        if photo is None:
            return
        if isinstance(result, PhotoMetadata):
            # Merge: a rewrite replaces the platforms asked for and keeps any
            # others the photo already had.
            photo.metadata.posts.update(result.posts)
            self._save_progress()
            completed = self._get_completed_photos()
            if 0 <= self._current_result_index < len(completed) and \
                    completed[self._current_result_index] is photo:
                self._load_detail(photo)
            self.status_label.setText(f"Posts written for {photo.filename}")
        else:
            self.status_label.setText(f"Couldn't write posts: {result}")

    def _on_posts_finished(self):
        self._posts_photo = None
        QTimer.singleShot(500, lambda: setattr(self, "_posts_worker", None))
        self._update_write_posts_btn()

    def _update_write_posts_btn(self, *_):
        """Enabled only with a photo on screen and at least one post ticked."""
        if not hasattr(self, "write_posts_btn"):
            return
        busy = bool(getattr(self, "_posts_worker", None)
                    and self._posts_worker.isRunning())
        completed = self._get_completed_photos() if hasattr(self, "photos") else []
        idx = getattr(self, "_current_result_index", -1)
        photo = completed[idx] if 0 <= idx < len(completed) else None
        has_posts = bool(photo and (photo.metadata.posts or {}))
        targets = self._selected_post_targets()
        self.write_posts_btn.setText("Rewrite posts" if has_posts else "Write posts")
        self.write_posts_btn.setEnabled(bool(photo and targets and not busy))
        self.write_posts_btn.setToolTip(
            "Write the posts ticked in Settings → Outputs for this photo."
            if targets else
            "Tick the posts you want in Settings → Outputs first."
        )

    def _selected_post_targets(self):
        return [pid for pid in POST_TARGET_IDS if self.post_checks[pid].isChecked()]

    def _update_first_person_enabled(self, *_):
        """Voice and batch writing only matter when there's a post to write."""
        any_posts = bool(self._selected_post_targets())
        if hasattr(self, "first_person_check"):
            self.first_person_check.setEnabled(any_posts)
        if hasattr(self, "batch_posts_check"):
            self.batch_posts_check.setEnabled(any_posts)
        self._update_write_posts_btn()

    @staticmethod
    def _field_header(label, button):
        """A field label with a copy button at the right-hand end."""
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(label)
        row.addStretch()
        row.addWidget(button)
        return row

    def _copy_icons(self):
        """Painted (not font-glyph) icons, so they look the same on every OS:
        two overlapping sheets for copy, a tick once copied."""
        if getattr(self, "_icons", None):
            return self._icons
        def paint(draw, colour):
            pm = QPixmap(32, 32)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing)
            p.scale(2, 2)
            pen = QPen(QColor(colour))
            pen.setWidthF(1.3)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            draw(p)
            p.end()
            return QIcon(pm)
        def sheets(p):
            p.drawRoundedRect(QRectF(5.5, 5.5, 8, 8), 1.8, 1.8)
            back = QPainterPath()
            back.moveTo(4.5, 10.5)
            back.lineTo(3.8, 10.5)
            back.quadTo(2.5, 10.5, 2.5, 9.2)
            back.lineTo(2.5, 3.8)
            back.quadTo(2.5, 2.5, 3.8, 2.5)
            back.lineTo(9.2, 2.5)
            back.quadTo(10.5, 2.5, 10.5, 3.8)
            back.lineTo(10.5, 4.5)
            p.drawPath(back)
        def tick(p):
            path = QPainterPath()
            path.moveTo(3.5, 8.5)
            path.lineTo(6.5, 11.5)
            path.lineTo(12.5, 4.5)
            p.drawPath(path)
        self._icons = (paint(sheets, "#8f8d89"), paint(tick, "#7bc9a0"))
        return self._icons

    def _make_copy_button(self, get_text, what):
        """A small copy-to-clipboard button. Shows a tick for a moment after
        copying, so it's clear something happened."""
        copy_icon, done_icon = self._copy_icons()
        btn = QToolButton()
        btn.setIcon(copy_icon)
        btn.setIconSize(QSize(16, 16))
        btn.setFixedSize(26, 22)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setToolTip(f"Copy {what}")
        btn.setObjectName("copyButton")
        def do_copy():
            text = get_text() or ""
            if not text.strip():
                return
            QApplication.clipboard().setText(text)
            btn.setIcon(done_icon)
            QTimer.singleShot(1200, lambda: btn.setIcon(copy_icon))
            if hasattr(self, "status_label"):
                self.status_label.setText(f"Copied {what} to the clipboard")
        btn.clicked.connect(do_copy)
        return btn

    def _set_status_pill(self, text, state):
        """Update the header connection pill. `state` is on / off / wait —
        the stylesheet picks the colour off the property, so re-polish it."""
        self.ollama_status.setText(text)
        self.ollama_status.setProperty("state", state)
        self.ollama_status.style().unpolish(self.ollama_status)
        self.ollama_status.style().polish(self.ollama_status)

    def log(self, msg):
        
        self.log_text.appendPlainText(msg)

    # ── Model management ──

    def _refresh_models(self):
        """Look for the backend's models in the background. An address that
        doesn't answer takes seconds to time out, which froze the window."""
        self._model_check += 1  # results of earlier checks are now out of date
        # OpenAI API has a fixed list, no discovery needed
        if self.backend == "openai_api":
            return
        check = self._model_check
        url = self.ollama_url.text().rstrip("/")
        api_key = self.api_key_edit.text().strip()
        self._set_status_pill("● Looking for models…", "wait")
        self.refresh_btn.setEnabled(False)

        def _worker():
            found = find_models(url, api_key)
            try:
                self._models_found.emit(check, url, found)
            except RuntimeError:
                pass  # the window has closed
        threading.Thread(target=_worker, daemon=True).start()

    def _apply_models(self, check, url, found):
        if check != self._model_check:
            return
        self.refresh_btn.setEnabled(True)
        if self.ollama_url.text().rstrip("/") != url:
            # Edited meanwhile: these aren't that server's models, and the new
            # address may be only half typed, so don't contact it unasked.
            self.model_combo.clear()
            self._set_status_pill("● Address changed: press Refresh", "wait")
            return
        model_names, backend_label, connected_url = found
        if connected_url != url:
            self.ollama_url.setText(connected_url)
            if url and url not in LOCAL_SERVERS:
                # Often just switched off: try it again at the next start
                self._own_url = url
                self.log(f"No models found at {url}, so {connected_url} is used "
                         "for now. Your address is kept for the next start.")

        if model_names:
            # Saved now, as the app may not get to close normally
            self._save_url()
            self._match_backend_menu(backend_label)
            self.settings.sync()
            # Sort: prefer gemma models first, then alphabetical
            model_names = sorted(
                model_names,
                key=lambda n: (0 if "gemma" in n.lower() else 1, n)
            )
            self.model_combo.clear()
            self.model_combo.addItems(model_names)

            # Default to a Gemma 12B if there is one (4, then 3), else the first.
            for wanted in ("gemma4:12b", "gemma-4-12b", "gemma3:12b", "gemma-3-12b"):
                hit = next((i for i, n in enumerate(model_names)
                            if wanted in n.lower()), None)
                if hit is not None:
                    self.model_combo.setCurrentIndex(hit)
                    break

            n = len(model_names)
            self._set_status_pill(
                f"● {backend_label} · {n} model{'s' if n != 1 else ''}", "on")
            self.log(f"Connected to {backend_label} at {connected_url} ({len(model_names)} models)")
        else:
            self._set_status_pill("● Not connected", "off")
            self.log(
                f"Cannot connect at {url}\n"
                "  Ollama default:   http://localhost:11434\n"
                "  LM Studio default: http://localhost:1234"
            )
            self.model_combo.clear()

    def _match_backend_menu(self, label):
        """Select the kind of server that answered: requests are sent in that
        backend's format, so a mismatch makes generation fail."""
        index = 0 if label == "Ollama" else 1
        if self.backend_combo.currentIndex() == index:
            return
        # Without the signal, which would reset the address and look again
        self.backend_combo.blockSignals(True)
        self.backend_combo.setCurrentIndex(index)
        self.backend_combo.blockSignals(False)
        self._save_backend(index)
        message = f"Found {label}, so the backend was changed to match."
        self.log(message)
        self.status_label.setText(message)

    # ── File handling ──

    def _browse_files(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "Select Photos", "",
            "Images (*.jpg *.jpeg *.tif *.tiff *.png *.heic *.heif *.dng *.webp "
            "*.cr2 *.cr3 *.nef *.arw *.orf *.raf *.rw2 *.pef *.srw *.raw)"
        )
        if files:
            self._on_files_dropped(files)

    def _browse_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Folder")
        if folder:
            files = []
            for root, dirs, fnames in os.walk(folder):
                for f in fnames:
                    fp = os.path.join(root, f)
                    if _is_supported_file(fp):
                        files.append(fp)
            if files:
                self._on_files_dropped(files)

    def _on_files_dropped(self, filepaths):
        existing = {p.filepath for p in self.photos}
        new_files = [f for f in filepaths if f not in existing]
        if not new_files:
            return
        self.progress_bar.setVisible(True)
        self.progress_bar.setMaximum(len(new_files))
        self.progress_bar.setValue(0)
        self.status_label.setText(f"Loading {len(new_files)} files...")
        self._file_loader = FileLoaderWorker(new_files)
        self._file_loader.progress.connect(self._on_file_load_progress)
        self._file_loader.finished_loading.connect(self._on_file_load_finished)
        self._file_loader.start()

    def _on_file_load_progress(self, current, total):
        self.progress_bar.setValue(current)

    def _on_file_load_finished(self, items):
        self.progress_bar.setVisible(False)
        self.photos.extend(items)
        self._refresh_photo_table()
        self.log(f"Added {len(items)} photos ({len(self.photos)} total)")

        # Show source folder name
        if items:
            parent_folder = os.path.basename(os.path.dirname(items[0].filepath))
            if parent_folder:
                self.folder_name_label.setText(f"\U0001f4c1 {parent_folder}")

        self.status_label.setText(
            self._DISCARD_STATUS if self._discard_results else "Ready")

        # Detect and apply folder context
        filepaths = [item.filepath for item in items]
        self._detect_and_apply_folder_context(filepaths)

        # Try to restore progress from a previous session
        self._load_progress(filepaths)

        self._match_gpx()

        self._file_loader = None

    _DISCARD_STATUS = "Stopping the previous batch…"

    def _clear_all(self):
        """Empty the list. What was already processed stays on record, so
        the photos come back as done when they are added again."""
        if any(p.status == "done" for p in self.photos):
            self._save_progress()
        # Results arrive by position in the list, so what the running batch
        # still sends must not reach photos added after this. A new list, as
        # the worker holds the old one.
        self.photos = []
        self._posts_photo = None
        if self._posts_worker:
            self._posts_worker.cancel()
        self._set_write_enabled(False)
        self.export_btn.setEnabled(False)
        if self.worker:
            self._discard_results = True
            self.worker.cancel()
            self.stop_btn.setEnabled(False)
            self.progress_bar.setVisible(False)
            self.status_label.setText(self._DISCARD_STATUS)
        self.folder_name_label.setText("")
        # Drop anything we auto-detected for the folder just cleared, so the
        # next batch starts clean instead of inheriting the last one's context.
        self._clear_folder_context()
        self._clear_looked_up_gps()
        self._match_gpx()  # resets the track status to "add photos"
        self._refresh_photo_table()
        self._refresh_results_table()
        self.log("Cleared all photos")

    def _refresh_photo_table(self):
        self.photo_table.setRowCount(len(self.photos))
        for row, photo in enumerate(self.photos):
            # Status dot
            dot = StatusDot(photo.status)
            container = QWidget()
            cl = QHBoxLayout(container)
            cl.setContentsMargins(4, 0, 0, 0)
            cl.addWidget(dot)
            self.photo_table.setCellWidget(row, 0, container)

            # Filename
            item = QTableWidgetItem(photo.filename)
            item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            self.photo_table.setItem(row, 1, item)

            # Status text
            status_item = QTableWidgetItem(photo.status.capitalize())
            status_item.setFlags(status_item.flags() & ~Qt.ItemIsEditable)
            self.photo_table.setItem(row, 2, status_item)
            self._colour_photo_row(row)

            # Title preview
            title_text = photo.metadata.title if photo.metadata else ""
            title_item = QTableWidgetItem(title_text)
            title_item.setFlags(title_item.flags() & ~Qt.ItemIsEditable)
            self.photo_table.setItem(row, 3, title_item)

            self.photo_table.setRowHeight(row, 32)

        total = len(self.photos)
        done = sum(1 for p in self.photos if p.status == "done")
        self.photo_count_label.setText(f"{total} photos loaded, {done} processed")

    def _colour_photo_row(self, row):
        """Status colours for one row, in the current theme."""
        status = self.photos[row].status
        colours = StatusDot.COLOURS[
            "light" if self.current_theme == "light" else "dark"]
        colour = QColor(colours.get(status, colours["pending"]))
        self.photo_table.item(row, 2).setForeground(colour)
        if status == "error":
            self.photo_table.item(row, 1).setForeground(colour)

    def _update_photo_row(self, row):
        """Update a single row in the photo table (avoids full refresh)."""
        if row < 0 or row >= len(self.photos):
            return
        photo = self.photos[row]
        dot = StatusDot(photo.status)
        container = QWidget()
        cl = QHBoxLayout(container)
        cl.setContentsMargins(4, 0, 0, 0)
        cl.addWidget(dot)
        self.photo_table.setCellWidget(row, 0, container)
        item = QTableWidgetItem(photo.filename)
        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
        self.photo_table.setItem(row, 1, item)
        status_item = QTableWidgetItem(photo.status.capitalize())
        status_item.setFlags(status_item.flags() & ~Qt.ItemIsEditable)
        self.photo_table.setItem(row, 2, status_item)
        self._colour_photo_row(row)
        title_text = photo.metadata.title if photo.metadata else ""
        title_item = QTableWidgetItem(title_text)
        title_item.setFlags(title_item.flags() & ~Qt.ItemIsEditable)
        self.photo_table.setItem(row, 3, title_item)
        total = len(self.photos)
        done = sum(1 for p in self.photos if p.status == "done")
        self.photo_count_label.setText(f"{total} photos loaded, {done} processed")

    def _photo_context_menu(self, pos):
        """Right-click menu on the photo list: process one photo, or all of
        them again (e.g. after changing settings)."""
        if not self.photos:
            return
        if self.worker and self.worker.isRunning():
            return  # not while a batch is running
        row = self.photo_table.rowAt(pos.y())
        menu = QMenu(self)
        if 0 <= row < len(self.photos):
            act = menu.addAction(
                "Regenerate this photo" if self.photos[row].status == "done"
                else "Generate for this photo")
            act.triggered.connect(lambda: self._regenerate_photos([row]))
        act_all = menu.addAction("Regenerate all photos")
        act_all.triggered.connect(
            lambda: self._regenerate_photos(range(len(self.photos))))
        menu.exec(self.photo_table.viewport().mapToGlobal(pos))

    def _regenerate_photos(self, indices):
        """Reset the given photos to pending and run generation on them only,
        whatever else in the list is still waiting."""
        if self.worker and self.worker.isRunning():
            return
        count = 0
        for i in indices:
            if 0 <= i < len(self.photos):
                self.photos[i].status = "pending"
                self._update_photo_row(i)
                count += 1
        if count == 0:
            return
        self._refresh_results_table()
        self.log(f"Processing {count} photo{'s' if count != 1 else ''}...")
        self._force_paths = {self.photos[i].filepath for i in indices
                             if 0 <= i < len(self.photos)}
        try:
            self._start_processing()
        finally:
            self._force_paths = None

    def _on_photo_selected(self, row, col, prev_row, prev_col):
        pass  # Could show preview in future

    def _on_photo_double_clicked(self, row, col):
        """Double-click jumps to the photo in the Results tab."""
        if row < 0 or row >= len(self.photos):
            return
        photo = self.photos[row]
        if photo.status != "done" or not photo.metadata:
            return
        completed = self._get_completed_photos()
        try:
            result_idx = completed.index(photo)
        except ValueError:
            return
        self.tabs.setCurrentIndex(self._results_tab_index)
        self.results_table.selectRow(result_idx)

    # ── Folder context detection ──

    def _on_gps_lookup_toggled(self, checked):
        """Show one-time consent dialog when GPS lookup is first enabled."""
        if not checked:
            return
        # If user has already consented, allow silently
        if self.settings.value("gps_consent_given", "false") == "true":
            return
        # Show consent dialog
        reply = QMessageBox.question(
            self, "Location Lookup",
            "This fills the Location field from each photo's own metadata.\n\n"
            "When a photo already has a place name (City/State/Country, e.g.\n"
            "from Lightroom), that is used directly with no network request.\n"
            "Only when there is no such place name does it send the photo's\n"
            "GPS coordinates to OpenStreetMap (nominatim.openstreetmap.org)\n"
            "to look one up — latitude and longitude only, never image data.\n\n"
            "Do you want to enable this?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if reply == QMessageBox.Yes:
            self.settings.setValue("gps_consent_given", "true")
        else:
            # User declined — uncheck without re-triggering this handler
            self.gps_lookup_check.blockSignals(True)
            self.gps_lookup_check.setChecked(False)
            self.gps_lookup_check.blockSignals(False)

    def _set_gps_status(self, text, ok=None):
        self.gps_status_lbl.setText(text)
        self.gps_status_lbl.setStyleSheet("font-size: 11px;")
        set_tone(self.gps_status_lbl, {True: "good", False: "bad"}.get(ok, "muted"))

    def _batch_gps_coords(self):
        """The coordinates in the GPS fields, or None if empty or invalid."""
        try:
            lat = float(self.ctx_gps_lat.text().strip())
            lon = float(self.ctx_gps_lon.text().strip())
        except ValueError:
            return None
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
        return None

    def _on_gps_edited(self, _text):
        self._gps_from_lookup = False
        lat, lon = self.ctx_gps_lat.text().strip(), self.ctx_gps_lon.text().strip()
        if not lat and not lon:
            self._set_gps_status("")
        elif self._batch_gps_coords():
            self._set_gps_status("✓", True)
        elif lat and lon:
            self._set_gps_status("invalid", False)
        else:
            self._set_gps_status("")

    def _on_location_text_edited(self, text):
        self._gps_debounce_timer.stop()
        if not self._gps_from_lookup and (
                self.ctx_gps_lat.text().strip() or self.ctx_gps_lon.text().strip()):
            return  # typed by hand — leave them alone
        if not text.strip():
            self._clear_looked_up_gps()
        elif self.settings.value("place_lookup_consent", "false") == "true":
            self._gps_debounce_timer.start()

    def _clear_looked_up_gps(self):
        if self._gps_from_lookup:
            self.ctx_gps_lat.clear()
            self.ctx_gps_lon.clear()
            self._gps_from_lookup = False
            self._set_gps_status("")

    def _ensure_place_lookup_consent(self):
        if self.settings.value("place_lookup_consent", "false") == "true":
            return True
        reply = QMessageBox.question(
            self, "Look Up Coordinates",
            "This sends the Location text you typed to OpenStreetMap\n"
            "(nominatim.openstreetmap.org) to find its coordinates.\n"
            "Nothing else is sent, and never any image data.\n\n"
            "Once allowed, coordinates are looked up automatically\n"
            "as you type a location.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply != QMessageBox.Yes:
            return False
        self.settings.setValue("place_lookup_consent", "true")
        return True

    def _auto_geocode_location(self):
        place = self.context_fields["ctx_location"].text().strip()
        if place:
            self._run_forward_geocode(place)

    def _lookup_gps_from_location(self):
        """Look up button — always resolves, replacing the coordinates."""
        place = self.context_fields["ctx_location"].text().strip()
        if not place:
            self._set_gps_status("enter a location first", False)
            return
        if not self._ensure_place_lookup_consent():
            return
        self._run_forward_geocode(place)

    def _run_forward_geocode(self, place):
        self._set_gps_status("looking up…")
        self.gps_lookup_btn.setEnabled(False)

        def _worker():
            coords, matched = forward_geocode_with_fallback(place)
            self._geocode_done.emit((coords, matched), place)
        threading.Thread(target=_worker, daemon=True).start()

    def _apply_geocode_result(self, result, place):
        self.gps_lookup_btn.setEnabled(True)
        if place != self.context_fields["ctx_location"].text().strip():
            return  # the location changed while this was in flight
        coords, matched = result
        if coords:
            self.ctx_gps_lat.setText(f"{coords[0]:.6f}")
            self.ctx_gps_lon.setText(f"{coords[1]:.6f}")
            self._gps_from_lookup = True
            if matched.lower() == ", ".join(
                    x.strip() for x in place.split(",") if x.strip()).lower():
                self._set_gps_status("✓ found", True)
            else:
                self._set_gps_status(f"✓ nearest: {matched}", True)
        else:
            self._set_gps_status("not found — try a nearby town", False)

    # ── GPX tracks ──

    def _load_gpx(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Load GPS Track", "", "GPS tracks (*.gpx);;All files (*)")
        if not paths:
            return
        points, failed = [], []
        for path in paths:
            try:
                points.extend(parse_gpx(path))
            except Exception as e:
                failed.append(os.path.basename(path))
                self.log(f"Could not read {os.path.basename(path)}: {e}")
        if not points:
            QMessageBox.warning(
                self, "No Track Points",
                "No timestamped track points were found in the selected "
                "file(s). PhotoScribe needs a recorded track (trkpt with "
                "time), not just waypoints or a planned route.")
            return
        self._gpx_points = sorted(points)
        self._gpx_files = [os.path.basename(x) for x in paths if
                           os.path.basename(x) not in failed]
        first = _datetime.fromtimestamp(self._gpx_points[0][0])
        last = _datetime.fromtimestamp(self._gpx_points[-1][0])
        self.log(f"Loaded GPS track: {len(self._gpx_points):,} points, "
                 f"{first:%d %b %Y %H:%M} to {last:%d %b %Y %H:%M} "
                 f"(this computer's time)")
        self.gpx_clear_btn.setVisible(True)
        self._match_gpx()

    def _clear_gpx(self):
        self._gpx_points, self._gpx_files = [], []
        self._gpx_match_seq += 1  # drop any match still running
        for p in self.photos:
            p.gpx_coords = None
        self.gpx_status_lbl.setText("")
        self.gpx_clear_btn.setVisible(False)
        self.log("Cleared GPS track")

    def _match_gpx(self, *_):
        """Match every loaded photo against the track, off the GUI thread."""
        if not self._gpx_points:
            return
        names = ", ".join(self._gpx_files) or "track"
        if not self.photos:
            self.gpx_status_lbl.setText(f"{names} · add photos to match")
            return
        self._gpx_match_seq += 1
        run_id = self._gpx_match_seq
        points = self._gpx_points
        offset = self.gpx_offset_combo.currentData()
        paths = [p.filepath for p in self.photos]
        self.gpx_status_lbl.setText(f"{names} · matching…")

        def _worker():
            times = read_capture_times(paths)
            result = {}
            for path in paths:
                dto, file_offset = times.get(_path_key(path), ("", ""))
                t = photo_epoch(dto, file_offset, offset)
                result[path] = match_track(points, t) if t is not None else None
            self._gpx_matched.emit(run_id, result)
        threading.Thread(target=_worker, daemon=True).start()

    def _apply_gpx_matches(self, run_id, result):
        if run_id != self._gpx_match_seq:
            return  # superseded by a newer match or a cleared track
        matched = 0
        for p in self.photos:
            if p.filepath in result:
                p.gpx_coords = result[p.filepath]
                matched += p.gpx_coords is not None
        considered = sum(1 for p in self.photos if p.filepath in result)
        names = ", ".join(self._gpx_files) or "track"
        self.gpx_status_lbl.setText(
            f"{names} · matched {matched} of {considered} photos")
        self.log(f"GPS track: matched {matched} of {considered} photos")
        if considered and not matched:
            self.log("  No photo times fall inside the track. If the camera "
                     "clock is set to a different time zone from this "
                     "computer, choose it under Camera clock.")

    def _on_folder_context_toggled(self, state):
        """Handle folder context checkbox toggle."""
        if not state:
            self._clear_folder_context()

    def _clear_folder_context(self):
        """Clear detected folder context, and the fields it filled in."""
        self._detected_folder_context = None
        self.folder_context_label.setText("")
        self.clear_folder_ctx_btn.setVisible(False)
        # Only clear what we auto-filled — anything typed by hand is the
        # user's, and survives.
        for key in self._autofilled_fields:
            self.context_fields[key].clear()
        self._autofilled_fields.clear()

    def _apply_folder_context(self, ctx: FolderContext):
        """Fill Location and Date/Time fields from detected context (only if empty)."""
        if not self.folder_context_check.isChecked():
            return
        self._detected_folder_context = ctx
        # Show detection indicator
        self.folder_context_label.setText(f"Detected: {ctx.raw_folder}")
        self.clear_folder_ctx_btn.setVisible(True)
        # Fill fields only if they are currently empty
        if not self.context_fields["ctx_location"].text().strip():
            self.context_fields["ctx_location"].setText(ctx.location)
            self._autofilled_fields.add("ctx_location")
        if not self.context_fields["ctx_datetime"].text().strip():
            self.context_fields["ctx_datetime"].setText(ctx.date_str)
            self._autofilled_fields.add("ctx_datetime")
        self.log(f"Folder context detected: {ctx.location}, {ctx.date_str} (from '{ctx.raw_folder}')")

    def _detect_and_apply_folder_context(self, filepaths: list):
        """On load, auto-fill the context fields. Each source is gated on its
        OWN checkbox — folder-name detection, the EXIF-date fallback, and the
        location lookup are independent. They must not require 'Use folder
        context' to be enabled (issue #18: the GPS/location lookup silently did
        nothing whenever folder context was off, because this whole method used
        to bail out early)."""
        if self.folder_context_check.isChecked():
            ctx = detect_batch_folder_context(filepaths)
            if ctx:
                self._apply_folder_context(ctx)
                self._apply_folder_presets(ctx.raw_folder)

        # NOTE: neither the location nor the capture date is auto-filled into
        # the shared context fields here. Both are resolved per photo at
        # generation time (see OllamaWorker._build_prompt), so that enabling
        # either option after loading takes effect, Regenerate picks it up, and
        # a folder spanning several places or several hours tags each photo
        # with its own rather than pinning the batch to whichever file happened
        # to be scanned first. Anything typed into those fields still overrides.

    # ── Folder presets ──

    def _add_folder_preset(self):
        """Add an empty row to the folder presets table."""
        row = self.presets_table.rowCount()
        self.presets_table.insertRow(row)
        self.presets_table.setItem(row, 0, QTableWidgetItem(""))
        self.presets_table.setItem(row, 1, QTableWidgetItem(""))
        self.presets_table.setItem(row, 2, QTableWidgetItem(""))
        self.presets_table.setRowHeight(row, 32)

    def _remove_folder_preset(self):
        """Remove the selected row from folder presets table."""
        row = self.presets_table.currentRow()
        if row >= 0:
            self.presets_table.removeRow(row)

    def _get_folder_presets(self) -> list:
        """Get all folder presets as a list of dicts."""
        presets = []
        for row in range(self.presets_table.rowCount()):
            folder_item = self.presets_table.item(row, 0)
            prompt_item = self.presets_table.item(row, 1)
            keywords_item = self.presets_table.item(row, 2)
            presets.append({
                "folder_contains": folder_item.text() if folder_item else "",
                "prompt_preset": prompt_item.text() if prompt_item else "",
                "keywords_file": keywords_item.text() if keywords_item else "",
            })
        return presets

    def _save_folder_presets(self):
        """Save folder presets to settings as JSON."""
        presets = self._get_folder_presets()
        self.settings.setValue("folder_presets", json.dumps(presets))

    def _load_folder_presets(self):
        """Load folder presets from settings."""
        data = self.settings.value("folder_presets", "")
        if not data:
            return
        try:
            presets = json.loads(data)
            self.presets_table.setRowCount(0)
            for preset in presets:
                row = self.presets_table.rowCount()
                self.presets_table.insertRow(row)
                self.presets_table.setItem(row, 0, QTableWidgetItem(preset.get("folder_contains", "")))
                self.presets_table.setItem(row, 1, QTableWidgetItem(preset.get("prompt_preset", "")))
                self.presets_table.setItem(row, 2, QTableWidgetItem(preset.get("keywords_file", "")))
                self.presets_table.setRowHeight(row, 32)
        except (json.JSONDecodeError, TypeError):
            pass

    def _apply_folder_presets(self, folder_name: str):
        """Apply matching folder presets based on folder name."""
        if not folder_name:
            return
        presets = self._get_folder_presets()
        folder_lower = folder_name.lower()
        for preset in presets:
            match_text = preset.get("folder_contains", "").strip().lower()
            if not match_text:
                continue
            if match_text in folder_lower:
                # Apply prompt preset if specified
                prompt_text = preset.get("prompt_preset", "").strip()
                if prompt_text:
                    self.prompt_edit.setText(prompt_text)
                    self.log(f"Folder preset applied prompt for '{match_text}'")
                # Load keywords file if specified
                keywords_file = preset.get("keywords_file", "").strip()
                if keywords_file and os.path.isfile(keywords_file):
                    try:
                        with open(keywords_file, "r", encoding="utf-8") as f:
                            self.keywords_edit.setPlainText(f.read())
                        self.log(f"Folder preset loaded keywords from '{keywords_file}'")
                    except Exception as e:
                        self.log(f"Error loading preset keywords: {e}")
                break  # Apply first matching rule only

    # ── Progress persistence ──

    _PROGRESS_FILENAME = ".photoscribe_progress.json"

    @staticmethod
    def _path_key(filepath):
        """One key per file: dialogs and dropped folders mix / and \\."""
        return os.path.normcase(os.path.normpath(filepath))

    def _read_progress(self, folder):
        """{path key: entry} from a folder's progress file, {} without one."""
        try:
            with open(os.path.join(folder, self._PROGRESS_FILENAME),
                      encoding="utf-8") as f:
                data = json.load(f)
            if data.get("version") != 1:
                return {}
            return {self._path_key(e["filepath"]): e for e in data["photos"]}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    # Lets "Add to existing" recognise its own text after a restart
    _TEXT_HISTORY = ("title_base", "title_written",
                     "caption_base", "caption_written")

    def _save_progress(self, photos=None):
        """Record what was processed in a file in each photo's folder. Kept
        after writing, so the photos aren't processed again next time. With
        photos, records only those, without a line in the log."""
        by_folder = {}
        for photo in self.photos if photos is None else photos:
            by_folder.setdefault(os.path.dirname(photo.filepath), []).append(photo)
        saved = 0
        for folder, group in by_folder.items():
            entries = self._read_progress(folder)  # keeps photos not loaded now
            if not entries and not any(p.status == "done" for p in group):
                continue
            entries.update((self._path_key(p.filepath), self._progress_entry(p))
                           for p in group)
            path = os.path.join(folder, self._PROGRESS_FILENAME)
            try:
                # Replaced in one go: a crash can't leave half a file
                with open(path + ".tmp", "w", encoding="utf-8") as f:
                    json.dump({"version": 1, "photos": list(entries.values())},
                              f, indent=2, ensure_ascii=False)
                os.replace(path + ".tmp", path)
                saved += len(group)
            except OSError as e:
                if photos is None:
                    self.log(f"Warning: could not save progress: {e}")
        if saved and photos is None:
            self.log(f"Progress saved ({saved} photos)")

    def _progress_entry(self, photo):
        entry = {"filepath": photo.filepath, "status": photo.status}
        if photo.metadata:
            entry["metadata"] = {
                "title": photo.metadata.title,
                "caption": photo.metadata.caption,
                "keywords": photo.metadata.keywords,
                "posts": getattr(photo.metadata, "posts", {}) or {},
                **{k: getattr(photo.metadata, k)
                   for k in self._TEXT_HISTORY},
                "skipped_fields": photo.metadata.skipped_fields,
                "new_words": photo.metadata.new_words,
            }
        if photo.error_msg:
            entry["error_msg"] = photo.error_msg
        return entry

    def _load_progress(self, filepaths: list) -> int:
        """Restore progress for loaded files. Returns count of restored photos."""
        saved = {}
        for folder in dict.fromkeys(os.path.dirname(p) for p in filepaths):
            # Up to 1.8.5.7 one file held the subfolders' photos too, so a
            # folder's own file must win over another's
            own = self._read_progress(folder)
            here = self._path_key(folder)
            for key, entry in own.items():
                if os.path.dirname(key) == here or key not in saved:
                    saved[key] = entry
        added = {self._path_key(p) for p in filepaths}
        restored = 0
        for photo in self.photos:
            key = self._path_key(photo.filepath)
            entry = saved.get(key) if key in added else None
            if (photo.status != "done" and entry
                    and entry.get("status") == "done" and "metadata" in entry):
                meta = entry["metadata"]
                photo.metadata = PhotoMetadata(
                    title=meta.get("title", ""),
                    caption=meta.get("caption", ""),
                    keywords=meta.get("keywords", []),
                    posts=dict(meta.get("posts") or {}),
                    skipped_fields=list(meta.get("skipped_fields") or []),
                    new_words=list(meta.get("new_words") or []),
                    **{k: meta.get(k) or "" for k in self._TEXT_HISTORY},
                )
                photo.status = "done"
                restored += 1
        if restored > 0:
            self._refresh_photo_table()
            self._refresh_results_table()
            self._set_write_enabled(True)
            self.export_btn.setEnabled(True)
            self.log(f"Resumed progress: {restored} photos already processed.")
        return restored

    # ── Processing ──

    def _get_context_string(self):
        parts = []
        field_map = {
            "ctx_location": "Location",
            "ctx_event": "Event",
            "ctx_datetime": "Date/Time",
            "ctx_photographer": "Photographer",
            "ctx_notes": "Additional context",
        }
        for key, label in field_map.items():
            val = self.context_fields[key].text().strip()
            if val:
                parts.append(f"{label}: {val}")
        return "; ".join(parts)

    def _get_keywords_list(self):
        text = self.keywords_edit.toPlainText().strip()
        if not text:
            return []
        # Handle both comma-separated and newline-separated
        keywords = []
        for line in text.split("\n"):
            for kw in line.split(","):
                kw = kw.strip()
                if kw:
                    keywords.append(kw)
        return list(dict.fromkeys(keywords))  # Deduplicate, preserve order

    def _start_processing(self):
        if not self.photos:
            self.status_label.setText("No photos loaded")
            return
        if not self.model_combo.currentText():
            self.status_label.setText("No model selected — click Refresh to connect")
            return

        if not (self.generate_title_check.isChecked()
                or self.generate_caption_check.isChecked()
                or self.generate_keywords_check.isChecked()):
            self.status_label.setText(
                "Nothing to generate — tick Title, Caption or Keywords in Settings")
            return

        only = getattr(self, "_force_paths", None)
        pending = [p for p in self.photos if p.status != "done"
                   and (not only or p.filepath in only)]
        if not pending:
            self.status_label.setText(
                "All photos already processed. Right-click one to regenerate it")
            return
        if not self._keyword_tree_ready():
            return

        self.generate_btn.setVisible(False)
        self.stop_btn.setVisible(True)
        self._set_write_enabled(False)
        self.export_btn.setEnabled(False)
        self.progress_bar.setVisible(True)
        self.progress_bar.setMaximum(len(self.photos))
        self.progress_bar.setValue(0)

        # Headroom matters more than it looks: a reasoning model that ignores
        # the "no thinking" flag can spend 1000+ tokens before writing any
        # JSON, and a short ceiling truncates the answer mid-object.
        # Posts are only written during the batch when asked to; otherwise
        # they're written per photo from Results, where they're wanted.
        batch_posts = (self._selected_post_targets()
                       if self.batch_posts_check.isChecked() else [])
        self.worker = OllamaWorker(**self._worker_settings(post_targets=batch_posts))
        self.worker.progress.connect(self._on_progress)
        self.worker.result.connect(self._on_result)
        self.worker.finished_all.connect(self._on_finished)
        self.worker.log_message.connect(self.log)
        self.worker.start()

        self._run_photos = []  # finished in this run
        self._auto_retry_done = False
        self._gen_start = time.monotonic()
        self._gen_total = len(pending)
        self._gen_done = 0
        self.status_label.setText(f"Processing 0/{self._gen_total}...")

    def _stop_processing(self):
        if self.worker:
            self.worker.cancel()
            self.log("Stopping...")
            self.status_label.setText("Stopping...")

    def _on_progress(self, index, status):
        if self._discard_results or index < 0 or index >= len(self.photos):
            return
        self.photos[index].status = status
        self._update_photo_row(index)
        if status == "skipped":
            # Not part of the ETA: nothing was sent to the model
            self._gen_total = max(getattr(self, "_gen_total", 1) - 1, 0)
        self.progress_bar.setValue(
            sum(1 for p in self.photos if p.status in ("done", "error", "skipped"))
        )

    def _on_result(self, index, result):
        if self._discard_results or index < 0 or index >= len(self.photos):
            return
        if isinstance(result, PhotoMetadata):
            if self.dedup_keywords_check.isChecked():
                result.keywords = deduplicate_keywords(result.keywords)
            self.photos[index].metadata = result
            self.photos[index].status = "done"
            self._run_photos.append(self.photos[index])
            self._save_progress([self.photos[index]])  # in case of a crash
            if self.auto_write_check.isChecked():
                self._auto_writing = True
                self._write_queue.append(self.photos[index])
                self._continue_auto_write()
            self._refresh_results_table()  # ready to review straight away
        else:
            self.photos[index].status = "error"
            self.photos[index].error_msg = str(result)

        self._update_photo_row(index)
        self.progress_bar.setValue(
            sum(1 for p in self.photos if p.status in ("done", "error", "skipped"))
        )

        # Live ETA based on average time per processed photo
        self._gen_done = getattr(self, "_gen_done", 0) + 1
        total = getattr(self, "_gen_total", 0)
        start = getattr(self, "_gen_start", None)
        if start and total and self._gen_done < total:
            avg = (time.monotonic() - start) / self._gen_done
            eta = avg * (total - self._gen_done)
            self.status_label.setText(
                f"Processing {self._gen_done}/{total} — ~{format_duration(eta)} left"
            )

    def _on_finished(self):
        self.generate_btn.setVisible(True)
        self.stop_btn.setVisible(False)
        self.stop_btn.setEnabled(True)
        self.progress_bar.setVisible(False)

        if self._discard_results:
            # Any photos listed now came later: nothing to report or auto-write
            self._discard_results = False
            self.worker = None
            self._run_photos = []
            self.status_label.setText("Ready")
            self._continue_auto_write()
            return

        done = sum(1 for p in self.photos if p.status == "done")
        errors = sum(1 for p in self.photos if p.status == "error")
        skipped = sum(1 for p in self.photos if p.status == "skipped")

        # Batch timing (from the worker)
        timing = ""
        if self.worker and getattr(self.worker, "batch_processed", 0):
            total_t = self.worker.batch_total_time
            avg_t = self.worker.batch_avg_time
            timing = (f" in {format_seconds(total_t)}, "
                      f"average {format_seconds(avg_t)} per photo")

        self.status_label.setText(
            f"Finished: {done} processed, "
            + (f"{skipped} skipped, " if skipped else "")
            + f"{errors} errors")
        if timing:
            total_photos = len(self.photos)
            self.photo_count_label.setText(
                f"{total_photos} photos loaded, {done} processed{timing}"
            )

        if done > 0:
            self.export_btn.setEnabled(True)
            self._refresh_results_table()
            self._save_progress()

        self.worker = None

        if self._run_photos and self.auto_write_check.isChecked():
            self._auto_writing = True  # may have been ticked during the run
        self._continue_auto_write()

    # ── Writing while generating ──
    # Each finished photo is queued, and one MetadataWriteWorker at a time
    # empties the queue while OllamaWorker goes on with the next photo.

    def _reset_auto_write(self):
        self._write_queue = []          # photos waiting to be written
        self._auto_writing = False      # a summary is due when all is done
        self._auto_retry_done = False
        self._auto_written = {}         # path -> what was written to it
        self._auto_without_edits = set()

    @staticmethod
    def _written_text(photo):
        m = photo.metadata
        return (m.title, m.caption, tuple(m.keywords))

    def _continue_auto_write(self):
        """Start the next write if one is due. Called when a photo is ready,
        when a write ends and when generation ends."""
        if getattr(self, "_write_worker", None) is not None:
            return  # called again when it ends
        if self._write_queue:
            photos = list({p.filepath: p for p in self._write_queue}.values())
            self._write_queue = []
            if self._write_metadata(auto=True, photos=photos):
                return
        if self.worker is not None:
            return  # still generating
        if self._auto_writing:
            # Once more for photos edited since, and for failed writes: a
            # sidecar can be in use while the photo beside it is read.
            left = [p for p in self._run_photos
                    if p.status == "done" and p.metadata
                    and self._auto_written.get(p.filepath) != self._written_text(p)]
            if left and not self._auto_retry_done and self.auto_write_check.isChecked():
                self._auto_retry_done = True
                if self._write_metadata(auto=True, photos=left):
                    return
            written, failed = len(self._auto_written), len(
                [p for p in left if p.filepath not in self._auto_written])
            without_edits = self._auto_without_edits
            self._reset_auto_write()
            self._enable_write_btn()
            if self._run_photos and (written or failed):
                self._show_write_summary(written, failed, len(without_edits))
            return
        self._enable_write_btn()

    def _set_write_enabled(self, enabled):
        self.write_btn.setEnabled(enabled)
        self.preview_btn.setEnabled(enabled and self._preview_worker is None)

    def _enable_write_btn(self):
        self._set_write_enabled(bool(self._get_completed_photos()))

    # ── Results ──

    def _refresh_results_table(self):
        """Bring the list up to date, adding and removing only the rows that
        changed. Called after every photo, so it mustn't disturb the photo
        on screen, the scroll position or an edit in progress."""
        completed = self._get_completed_photos()
        table, rows = self.results_table, self._results_rows
        scroll = table.verticalScrollBar().value()
        table.blockSignals(True)
        keep = {id(p) for p in completed}
        for row in range(len(rows) - 1, -1, -1):
            if id(rows[row]) not in keep:
                table.removeRow(row)
                del rows[row]
        for row, photo in enumerate(completed):
            if row >= len(rows) or rows[row] is not photo:
                rows.insert(row, photo)
                self._insert_result_row(row, photo)
        del rows[len(completed):]
        table.setRowCount(len(completed))

        # Stay on the same photo. If it's being regenerated, show a neighbour
        # until it's back.
        wanted = next((r for r, p in enumerate(completed)
                       if p is self._results_photo), None)
        if not completed:
            self._current_result_index = -1
            self._clear_detail()
        else:
            if wanted is None:
                wanted = min(max(self._current_result_index, 0), len(completed) - 1)
                if self._results_photo is None:
                    self._results_photo = completed[wanted]
            self._current_result_index = wanted
            if table.currentRow() != wanted:
                table.selectRow(wanted)
            if completed[wanted].metadata is not self._detail_metadata:
                self._load_detail(completed[wanted])
        table.blockSignals(False)
        table.verticalScrollBar().setValue(scroll)
        self._update_results_pos_label()

    def _insert_result_row(self, row, photo):
        self.results_table.insertRow(row)
        # Status dot (green = done)
        container = QWidget()
        cl = QHBoxLayout(container)
        cl.setContentsMargins(4, 0, 0, 0)
        cl.addWidget(StatusDot("done"))
        self.results_table.setCellWidget(row, 0, container)
        # Filename
        item = QTableWidgetItem(photo.filename)
        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
        self.results_table.setItem(row, 1, item)
        self.results_table.setRowHeight(row, 30)

    def _clear_detail(self):
        """Empty the detail panel, when there is no result to show."""
        self._updating_detail = True
        self._results_photo = self._detail_metadata = None
        self.detail_folder.setText("")
        self.detail_filename.setText("Select a photo to view metadata")
        self.detail_preview.setText("No preview")
        self.detail_title.clear()
        self.detail_caption.clear()
        self.detail_keywords.clear()
        self.kw_count_label.setText("")
        for box, edit, _, _ in self.post_boxes.values():
            edit.clear()
            box.setVisible(False)
        self.posts_row_widget.setVisible(False)
        self._updating_detail = False

    def _get_completed_photos(self):
        return [p for p in self.photos if p.status == "done" and p.metadata]

    def _on_result_selected(self, row, col, prev_row, prev_col):
        completed = self._get_completed_photos()
        if row < 0 or row >= len(completed):
            return
        self._current_result_index = row
        self._results_photo = completed[row]
        self._load_detail(completed[row])
        self._update_results_pos_label()

    def _load_detail(self, photo):
        """Load a photo's metadata into the detail panel."""
        self._updating_detail = True
        self._detail_metadata = photo.metadata
        # Show folder path
        self.detail_folder.setText(os.path.dirname(photo.filepath))
        self.detail_filename.setText(photo.filename)
        # Load preview
        self._load_preview(photo.filepath)
        self.detail_title.setText(photo.metadata.title)
        self.detail_caption.setText(photo.metadata.caption)
        self.detail_keywords.setText(", ".join(photo.metadata.keywords))
        # Mark fields whose existing value was kept (skip-if-present was on)
        for name, label in (("title", self.detail_title_label),
                            ("caption", self.detail_caption_label)):
            base = " ".join(getattr(photo.metadata, name + "_base").split())
            note = ""
            if getattr(photo.metadata, name + "_kept"):
                note = " · KEPT (already on file)"
            elif base and self._text_mode(name) == "add":
                shown = base if len(base) <= 30 else base[:30] + "…"
                note = f" · GOES AFTER “{shown}”"
            label.setText(name.upper() + note)
            set_tone(label, "good" if note else "muted")
        kw_count = len(photo.metadata.keywords)
        self.kw_count_label.setText(f"{kw_count} keyword{'s' if kw_count != 1 else ''}")
        posts = getattr(photo.metadata, "posts", None) or {}
        for pid, (box, edit, _, _) in self.post_boxes.items():
            text = posts.get(pid, "")
            edit.setPlainText(text)
            box.setVisible(bool(text))
            self._update_post_count(pid)
        # The header row carries the Write posts button, so it shows for any
        # photo on screen, whether or not it has posts yet.
        self.posts_row_widget.setVisible(True)
        self._update_write_posts_btn()
        self._updating_detail = False

    def _load_preview(self, filepath: str):
        """Load photo preview with caching."""
        if not hasattr(self, "_preview_cache"):
            self._preview_cache = {}
        if filepath in self._preview_cache:
            self.detail_preview.setPixmap(self._preview_cache[filepath])
            return
        try:
            # The same picture the model gets
            img = load_photo_image(filepath, self._image_size())
            max_w, max_h = 720, 380
            ratio = min(max_w / img.width, max_h / img.height)
            if ratio < 1:
                new_size = (int(img.width * ratio), int(img.height * ratio))
                img = img.resize(new_size, Image.LANCZOS)
            data = img.tobytes("raw", "RGB")
            qimg = QImage(data, img.width, img.height, img.width * 3, QImage.Format_RGB888)
            pixmap = QPixmap.fromImage(qimg)
            # Cache (limit 50 entries)
            if len(self._preview_cache) >= 50:
                oldest = next(iter(self._preview_cache))
                del self._preview_cache[oldest]
            self._preview_cache[filepath] = pixmap
            self.detail_preview.setPixmap(pixmap)
        except Exception:
            self.detail_preview.setText("Preview unavailable")

    def _on_detail_edited(self):
        """Sync edits from detail panel back to the photo data."""
        if self._updating_detail:
            return
        completed = self._get_completed_photos()
        if self._current_result_index < 0 or self._current_result_index >= len(completed):
            return
        photo = self._results_photo = completed[self._current_result_index]
        photo.metadata.title = self.detail_title.text()
        photo.metadata.caption = self.detail_caption.toPlainText()
        kws_text = self.detail_keywords.toPlainText()
        photo.metadata.keywords = [k.strip() for k in kws_text.split(",") if k.strip()]
        kw_count = len(photo.metadata.keywords)
        self.kw_count_label.setText(f"{kw_count} keyword{'s' if kw_count != 1 else ''}")

    def _edit_selected_keywords(self):
        rows = sorted({i.row() for i in self.results_table.selectedIndexes()})
        photos = [self._results_rows[r] for r in rows if r < len(self._results_rows)]
        if not photos:
            self.status_label.setText("Select photos in Results first")
            return
        counts, spelling = {}, {}
        for photo in photos:
            for key, word in {k.lower(): k for k in photo.metadata.keywords}.items():
                spelling.setdefault(key, word)
                counts[key] = counts.get(key, 0) + 1
        dialog = EditKeywordsDialog(
            len(photos),
            [(spelling[k], counts[k]) for k in sorted(counts, key=lambda k: (-counts[k], k))],
            self.append_keywords_check.isChecked(), self)
        if dialog.exec():
            self._change_keywords(photos, dialog.added, dialog.removed)

    def _change_keywords(self, photos, added, removed):
        """Add keywords to photos and remove others (given in lower case)."""
        unknown = []
        if self._keyword_tree and added:
            added, unmatched = self._keyword_tree.apply(added)
            unknown = [word for word, _ in unmatched]
        changed = []
        for photo in photos:
            if photo.metadata is None:  # being generated again
                continue
            kept = [k for k in photo.metadata.keywords if k.lower() not in removed]
            have = {k.lower() for k in kept}
            new = kept + [k for k in added if k.lower() not in have]
            if new != photo.metadata.keywords:
                photo.metadata.keywords = new
                changed.append(photo)
                if photo.metadata is self._detail_metadata:
                    self._load_detail(photo)
        self._save_progress(changed)
        text = (f"Changed the keywords of {len(changed)} photo"
                f"{'s' if len(changed) != 1 else ''}")
        if unknown and self._strict_keywords():
            text += (f". Not in your Lightroom keywords, so won't be written: "
                     f"{', '.join(unknown)}")
        self.log(text)
        self.status_label.setText(text)

    def _on_post_edited(self):
        """Sync edits in the post boxes back to the photo, and recount."""
        for pid in self.post_boxes:
            self._update_post_count(pid)
        if self._updating_detail:
            return
        completed = self._get_completed_photos()
        if self._current_result_index < 0 or self._current_result_index >= len(completed):
            return
        photo = self._results_photo = completed[self._current_result_index]
        for pid, (box, edit, _, _) in self.post_boxes.items():
            # isHidden, not isVisible: the latter is False whenever the Results
            # tab isn't the one on screen, which would silently drop edits.
            if not box.isHidden():
                photo.metadata.posts[pid] = edit.toPlainText()

    def _update_post_count(self, pid):
        """Character count under a post, red once it's over the platform limit."""
        _, edit, count, _ = self.post_boxes[pid]
        n = len(edit.toPlainText())
        limit = POST_TARGET_LIMITS.get(pid)
        if limit:
            count.setText(f"{n} / {limit}")
            tone = "bad" if n > limit else "hint"
        else:
            count.setText(f"{n} characters")
            tone = "hint"
        set_tone(count, tone)

    def _results_prev(self):
        completed = self._get_completed_photos()
        if not completed:
            return
        new_idx = max(0, self._current_result_index - 1)
        self.results_table.selectRow(new_idx)

    def _results_next(self):
        completed = self._get_completed_photos()
        if not completed:
            return
        new_idx = min(len(completed) - 1, self._current_result_index + 1)
        self.results_table.selectRow(new_idx)

    def _update_results_pos_label(self):
        completed = self._get_completed_photos()
        total = len(completed)
        pos = self._current_result_index + 1 if self._current_result_index >= 0 else 0
        self.results_pos_label.setText(f"{pos} / {total}")

    # ── Write metadata ──

    def _translate_keywords(self, photos):
        """Work out what to write for each keyword from the Lightroom keyword
        list. Done here as well as when generating, so keywords typed in
        Results, imported from CSV or generated earlier are covered too.
        Returns the words that strict mode leaves out."""
        tree, strict = self._keyword_tree, self._strict_keywords()
        left_out = {}
        for p in photos:
            words = MetadataWriter._norm_keywords(p.metadata.keywords)
            p.metadata.keyword_pairs = (
                tree.pairs(words, strict) if tree and words else None)
            if tree and strict:
                for word, _ in tree.apply(words, strict)[1]:
                    left_out.setdefault(word.lower(), word)
        return left_out

    def _preview_write(self):
        """Check Changes: read the files, then show what a write would do."""
        if self._write_worker is not None:
            self.status_label.setText("Wait for the current write to finish")
            return
        if not MetadataWriter.check_exiftool():
            self._show_exiftool_missing_dialog()
            return
        photos = self._get_completed_photos()
        if not photos or not self._keyword_tree_ready():
            return
        self._translate_keywords(photos)
        worker = self._preview_worker = WritePreviewWorker(
            [(p.filepath, p.metadata) for p in photos],
            use_sidecar=self.sidecar_check.isChecked(),
            adobe_naming=self.sidecar_naming_combo.currentIndex() == 0,
            append_keywords=self.append_keywords_check.isChecked(),
            title_mode=self._text_mode("title"),
            caption_mode=self._text_mode("caption"))
        worker.ready.connect(self._show_preview)
        worker.finished.connect(self._on_preview_stopped)
        self.preview_btn.setEnabled(False)
        self.status_label.setText(f"Reading {len(photos)} files…")
        worker.start()

    def _on_preview_stopped(self):
        if self._preview_worker is not None:
            self._preview_worker.wait()  # it reports just before it ends
        self._preview_worker = None
        self.preview_btn.setEnabled(self.write_btn.isEnabled())

    def _show_preview(self, results):
        self.status_label.setText("Ready")
        dialog = WritePreviewDialog(results, self)
        if dialog.exec():
            self._write_metadata(confirmed=True, photos=[
                p for p in self._get_completed_photos()
                if p.filepath in results and p.filepath not in dialog.skipped])

    def _write_metadata(self, auto=False, photos=None, confirmed=False):
        """Start writing. Returns True if a write was started."""
        if getattr(self, "_write_worker", None) is not None:
            self.status_label.setText("Wait for the current write to finish")
            return False
        if not MetadataWriter.check_exiftool():
            if auto:
                self.log("ExifTool wasn't found, so nothing was written")
            else:
                self._show_exiftool_missing_dialog()
            return False

        completed = [p for p in (self.photos if photos is None else photos)
                     if p.status == "done" and p.metadata]
        if not completed:
            return False
        if not self._keyword_tree_ready():
            return False

        left_out = self._translate_keywords(completed)
        strict_note = ""
        if left_out:
            names = sorted(left_out.values(), key=str.lower)
            self.log("Not in your Lightroom keywords, so not written: "
                     + ", ".join(names))
            strict_note = (
                f"\nNot in your Lightroom keywords, so not written: "
                + ", ".join(names[:10])
                + (f" and {len(names) - 10} more (see Log)"
                   if len(names) > 10 else "") + ".")

        use_sidecar = self.sidecar_check.isChecked()
        adobe_naming = self.sidecar_naming_combo.currentIndex() == 0
        raw_count = sum(
            1 for p in completed
            if Path(p.filepath).suffix.lower() in RAW_EXTENSIONS
        )
        sidecar_note = ""
        if use_sidecar and raw_count:
            sidecar_note = f"\nRAW files ({raw_count}): metadata written to XMP sidecar."

        from_track = sum(1 for p in completed if p.gpx_coords)
        batch_gps = self._batch_gps_coords()
        gps_note = ""
        if from_track or batch_gps:
            parts = []
            if from_track:
                parts.append(f"{from_track} from the GPS track")
            if batch_gps and len(completed) > from_track:
                parts.append(f"{len(completed) - from_track} from the GPS field")
            gps_note = ("\nGPS: " + ", ".join(parts)
                        + " (photos that already have GPS keep it).")

        if not auto and not confirmed:
            reply = QMessageBox.question(
                self, "Write Metadata",
                f"Write metadata to {len(completed)} file(s)?\n\n"
                f"{'Backup files will be created.' if self.backup_check.isChecked() else 'WARNING: No backup will be created!'}\n"
                f"{'Keywords will be appended to existing.' if self.append_keywords_check.isChecked() else 'Keywords will replace existing.'}\n"
                f"Existing titles: {self.text_mode_combos['title'].currentText().lower()}.\n"
                f"Existing captions: {self.text_mode_combos['caption'].currentText().lower()}."
                f"{sidecar_note}{gps_note}{strict_note}",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes
            )
            if reply != QMessageBox.Yes:
                return False

        # Prepare items list
        items = [(p.filepath, p.metadata) for p in completed]

        # Show progress, unless it is showing the generation
        if self.worker is None:
            self.progress_bar.setVisible(True)
            self.progress_bar.setMaximum(len(items))
            self.progress_bar.setValue(0)
            self.status_label.setText("Writing metadata...")
        self._set_write_enabled(False)

        # Per-photo coordinates: a track match first, then the GPS fields.
        # Photos that already carry GPS keep theirs (checked at write time).
        batch_coords = self._batch_gps_coords()
        gps_by_file = {}
        for p in completed:
            coords = p.gpx_coords or batch_coords
            if coords:
                gps_by_file[p.filepath] = coords

        self._write_worker = MetadataWriteWorker(
            items=items,
            backup=self.backup_check.isChecked(),
            append_keywords=self.append_keywords_check.isChecked(),
            title_mode=self._text_mode("title"),
            caption_mode=self._text_mode("caption"),
            use_sidecar=use_sidecar,
            adobe_naming=adobe_naming,
            gps_by_file=gps_by_file,
        )
        self._write_worker.auto = auto
        self._write_worker.photos = completed
        self._write_worker.texts = {
            p.filepath: self._written_text(p) for p in completed}
        self._write_worker.progress.connect(self._on_write_progress)
        self._write_worker.file_done.connect(self._on_write_file_done)
        self._write_worker.finished_writing.connect(self._on_write_finished)
        self._write_worker.finished.connect(self._on_write_worker_stopped)
        self._write_worker.started_at = time.monotonic()
        self._write_worker.start()
        return True

    def _on_write_progress(self, current, total):
        if self.worker is None:
            self.progress_bar.setValue(current)

    def _on_write_file_done(self, filename, success, error_msg):
        if success:
            # On success the third value carries any ExifTool warnings.
            note = f" (note: {error_msg})" if error_msg else ""
            self.log(f"Wrote metadata: {filename}{note}")
        else:
            self.log(f"Error writing {filename}: {error_msg}")

    def _on_write_finished(self, success_count, error_count):
        worker = getattr(self, "_write_worker", None)
        # Includes what was written, which "Add to existing" needs next time.
        # The photos may have been cleared from the list since.
        self._save_progress(getattr(worker, "photos", None))
        if getattr(worker, "started_at", None):
            took = format_seconds(time.monotonic() - worker.started_at)
            count = success_count + error_count
            self.log(f"Writing {count} file{'s' if count != 1 else ''} took {took}")
        if getattr(worker, "auto", False):
            for path in worker.written:
                self._auto_written[path] = worker.texts[path]
            self._auto_without_edits.update(worker.without_edits)
            return  # one summary, when everything is written
        if self.worker is None:
            self.progress_bar.setVisible(False)
            self._enable_write_btn()
        self._show_write_summary(success_count, error_count,
                                 len(getattr(worker, "without_edits", ())))

    def _on_write_worker_stopped(self):
        """The thread has ended, so it can be let go and the next one started."""
        self._write_worker.wait()
        self._write_worker = None
        if self.worker is None:
            self.progress_bar.setVisible(False)
        self._continue_auto_write()

    def _show_write_summary(self, success_count, error_count, without_edits):
        self.status_label.setText(f"Written: {success_count} OK, {error_count} errors")
        warning = ""
        if without_edits:
            warning = (
                f"{without_edits} RAW file(s) have no Lightroom edits in their XMP "
                "sidecar. If you edited them in Lightroom, don't use Read "
                "Metadata from File yet: it can reset those edits. First "
                "choose Metadata → Save Metadata to File in Lightroom, then "
                "write again here.")
            self.log(warning)
        QMessageBox.information(
            self, "Complete",
            f"Metadata written to {success_count} file(s).\n"
            f"Errors: {error_count}" + (f"\n\n{warning}" if warning else "")
        )

    # ── Export ──

    def _export_csv(self):
        completed = [p for p in self.photos if p.status == "done" and p.metadata]
        if not completed:
            QMessageBox.information(self, "Export", "No processed photos to export.")
            return

        # Default filename from source folder
        default_name = "photo_metadata.csv"
        if self.photos:
            parent_folder = os.path.basename(os.path.dirname(self.photos[0].filepath))
            if parent_folder:
                default_name = f"{parent_folder}.csv"

        path, _ = QFileDialog.getSaveFileName(
            self, "Export CSV", default_name, "CSV Files (*.csv)"
        )
        if not path:
            return

        import csv
        # A column per platform that any exported photo actually has a post for.
        post_cols = [pid for pid in POST_TARGET_IDS
                     if any((getattr(p.metadata, "posts", None) or {}).get(pid)
                            for p in completed)]
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["Filename", "Filepath", "Title", "Caption", "Keywords"]
                            + [f"Post: {POST_TARGET_LABELS[pid]}" for pid in post_cols])
            for photo in completed:
                posts = getattr(photo.metadata, "posts", None) or {}
                writer.writerow([
                    photo.filename,
                    photo.filepath,
                    photo.metadata.title,
                    photo.metadata.caption,
                    "; ".join(photo.metadata.keywords),
                ] + [posts.get(pid, "") for pid in post_cols])
        self.log(f"Exported CSV: {path}")
        self.status_label.setText(f"CSV exported to {path}")

    def _import_csv(self):
        """Import metadata from a previously exported CSV file."""
        import csv

        if not self.photos:
            QMessageBox.information(
                self, "Import CSV",
                "Load photos first, then import a CSV to apply metadata to them."
            )
            return

        path, _ = QFileDialog.getOpenFileName(
            self, "Import CSV", "", "CSV Files (*.csv);;All Files (*)"
        )
        if not path:
            return

        # Read the CSV
        try:
            with open(path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                csv_rows = list(reader)
        except Exception as e:
            QMessageBox.critical(self, "Import Error", f"Failed to read CSV:\n{e}")
            return

        if not csv_rows:
            QMessageBox.information(self, "Import CSV", "CSV file is empty.")
            return

        # Build lookup of loaded photos by filepath and filename
        by_filepath = {p.filepath: p for p in self.photos}
        by_filename = {}
        for p in self.photos:
            if p.filename not in by_filename:
                by_filename[p.filename] = p

        matched = 0
        unmatched = []

        for row in csv_rows:
            filepath = row.get("Filepath", "").strip()
            filename = row.get("Filename", "").strip()
            title = row.get("Title", "").strip()
            caption = row.get("Caption", "").strip()
            keywords_str = row.get("Keywords", "").strip()

            # Parse keywords (semicolon or comma separated)
            if ";" in keywords_str:
                keywords = [k.strip() for k in keywords_str.split(";") if k.strip()]
            else:
                keywords = [k.strip() for k in keywords_str.split(",") if k.strip()]

            # Match: try filepath first, then filename
            photo = None
            if filepath and filepath in by_filepath:
                photo = by_filepath[filepath]
            elif filename and filename in by_filename:
                photo = by_filename[filename]

            if photo:
                posts = {}
                for pid in POST_TARGET_IDS:
                    val = (row.get(f"Post: {POST_TARGET_LABELS[pid]}") or "").strip()
                    if val:
                        posts[pid] = val
                photo.metadata = PhotoMetadata(
                    title=title,
                    caption=caption,
                    keywords=keywords,
                    posts=posts,
                    skipped_fields=list(
                        getattr(photo.metadata, "skipped_fields", [])),
                    **{k: getattr(photo.metadata, k, "")
                       for k in self._TEXT_HISTORY},
                )
                photo.status = "done"
                matched += 1
            else:
                unmatched.append(filename or filepath or "(unknown)")

        # Refresh UI
        self._refresh_photo_table()
        if matched > 0:
            self._refresh_results_table()
            self._set_write_enabled(True)
            self.export_btn.setEnabled(True)

        # Show summary
        msg = f"Imported metadata for {matched} of {len(csv_rows)} rows."
        if unmatched:
            msg += f"\n\n{len(unmatched)} rows could not be matched to loaded photos:\n"
            for name in unmatched[:20]:
                msg += f"  \u2022 {name}\n"
            if len(unmatched) > 20:
                msg += f"  ... and {len(unmatched) - 20} more\n"
            msg += "\nThese rows were skipped. Only matched photos will be written."

        QMessageBox.information(self, "Import CSV", msg)
        self.log(f"CSV imported: {matched} matched, {len(unmatched)} unmatched")
        self.status_label.setText(f"CSV imported: {matched} matched, {len(unmatched)} unmatched")

    # ── Keywords loading ──

    # ── Lightroom keyword list ──

    def _import_keyword_tree(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Import Lightroom Keywords", "",
            "Keyword Lists (*.txt *.csv);;All Files (*)")
        if path:
            self._set_keyword_tree(path)

    def _set_keyword_tree(self, path):
        self._keyword_tree = None
        self._keyword_tree_mtime = None
        self._keyword_tree_path = path
        self._refresh_keyword_tree()

    def _refresh_keyword_tree(self):
        """Load the list, or load it again if the file has changed. A list
        that was loaded stays in use if its file goes away."""
        path = self._keyword_tree_path
        if path:
            try:
                mtime = os.path.getmtime(path)
                if self._keyword_tree is None or mtime != self._keyword_tree_mtime:
                    self._keyword_tree = KeywordTree.load(path)
                    self._keyword_tree.set_choices(self._keyword_choices)
                    self._keyword_tree_mtime = mtime
                    self.log(f"Loaded {len(self._keyword_tree)} Lightroom "
                             f"keywords from {path}")
            except (OSError, ValueError) as e:
                self.log(f"Could not read the Lightroom keyword list: {e}")
        self._update_keyword_tree_ui()

    def _update_keyword_tree_ui(self):
        path = self._keyword_tree_path
        if self._keyword_tree:
            text = f"{len(self._keyword_tree)} keywords from {os.path.basename(path)}"
        elif path:
            text = f"Can't read {os.path.basename(path)}. See the Log."
        else:
            text = "No list imported"
        self.keyword_tree_label.setText(text)
        self.keyword_tree_label.setToolTip(path)
        self.remove_tree_btn.setEnabled(bool(path))
        self.new_keywords_btn.setEnabled(self._keyword_tree is not None)
        self.strict_keywords_check.setEnabled(bool(path))

    def _new_keywords(self):
        """[(word, number of photos)] of the words on processed photos that
        the Lightroom keyword list doesn't have or has several keywords for,
        most used first."""
        counts, spelling = {}, {}
        for photo in self._get_completed_photos():
            words = {w.lower(): w for w in
                     [*photo.metadata.keywords, *photo.metadata.new_words]}
            for key, word in words.items():
                spelling.setdefault(key, word)
                counts[key] = counts.get(key, 0) + 1
        found = []
        for key, count in counts.items():
            if (key not in self._ignored_keywords
                    and not self._keyword_tree.match(key).keyword):
                found.append((spelling[key], count))
        return sorted(found, key=lambda item: (-item[1], item[0].lower()))

    def _review_new_keywords(self):
        if self.worker is not None or getattr(self, "_write_worker", None) is not None:
            self.status_label.setText(
                "Wait for the photos to finish before reviewing keywords")
            return
        self._refresh_keyword_tree()
        if not self._keyword_tree:
            return
        words = self._new_keywords()
        if not words:
            QMessageBox.information(
                self, "Review New Keywords",
                "The processed photos have no words that are missing from your "
                "Lightroom keyword list.")
            return
        dialog = NewKeywordsDialog(
            self._keyword_tree, words, self, self._make_suggester)
        if not dialog.exec():
            return
        if dialog.ignored:
            self._save_keyword_choices(ignored=sorted(
                {*self._ignored_keywords, *map(str.lower, dialog.ignored)}))
        if not dialog.additions and not dialog.choices:
            return
        try:
            import_path, photos = self._add_new_keywords(
                dialog.additions, dialog.choices)
        except (OSError, ValueError) as e:
            self.log(f"Could not add to the keyword list: {e}")
            QMessageBox.warning(self, "Review New Keywords",
                                f"Nothing was added to your keyword list.\n\n{e}")
            return
        parts = []
        if dialog.choices:
            count = len(dialog.choices)
            parts.append(f"Saved which keyword to use for {count} "
                         f"word{'s' if count != 1 else ''}.")
        if dialog.additions:
            count = len(dialog.additions)
            parts.append(
                f"Added {count} word{'s' if count != 1 else ''} to your keyword list."
                "\n\nTo add them to Lightroom's keyword list, choose Metadata → "
                f"Import Keywords there and pick:\n{import_path}\n\nDo this "
                "before you export your keywords from Lightroom again.")
        text = "\n\n".join(parts)
        if not photos:
            QMessageBox.information(self, "Review New Keywords", text)
        elif QMessageBox.question(
                self, "Review New Keywords",
                f"{text}\n\n{len(photos)} processed photo"
                f"{'s' if len(photos) != 1 else ''} now ha"
                f"{'ve' if len(photos) != 1 else 's'} these keywords in Results. "
                "Write to the files now? Afterwards, select the photos in "
                "Lightroom and choose Metadata → Read Metadata from File. If "
                "you have edited them there, choose Save Metadata to File "
                "before writing.") == QMessageBox.Yes:
            self._write_metadata(photos=photos)

    def _make_suggester(self, words):
        """Asks the connected model to group words. Raises ValueError, with a
        message for the user, if it can't now."""
        settings = self._worker_settings([], photos=[])
        if not settings["model"]:
            raise ValueError("No model selected. Connect to one in Settings.")
        if self._suggester is not None and self._suggester.isRunning():
            raise ValueError("The AI is still busy with the last question. "
                             "Try again in a moment.")
        self._suggester = GroupSuggester(
            OllamaWorker(**settings).ask, self._keyword_tree, words)
        self._suggester.failed.connect(
            lambda e: self.log(f"Suggesting keyword groups failed: {e}"))
        return self._suggester

    def _save_keyword_choices(self, choices=None, ignored=None):
        if choices is not None:
            self._keyword_choices = choices
            if self._keyword_tree:
                self._keyword_tree.set_choices(choices)
        if ignored is not None:
            self._ignored_keywords = ignored
        self.settings.setValue("keyword_choices", json.dumps(
            {"choices": self._keyword_choices, "ignored": self._ignored_keywords}))

    def _edit_saved_choices(self):
        dialog = SavedChoicesDialog(
            self._keyword_choices, self._ignored_keywords, self)
        if dialog.exec():
            self._save_keyword_choices(dialog.choices, dialog.ignored)

    def _add_new_keywords(self, additions, choices=None):
        """Save [(the AI's word, Addition)] to the keyword list and {word:
        path} as the keywords to use for those words, and give the keywords to
        the photos the words came from. Returns the file to import into
        Lightroom (None without additions) and those photos."""
        import_path = None
        if additions:
            import_path = save_additions(
                self._keyword_tree_path, [a for _, a in additions])
            self.log(f"Added {len(additions)} words to {self._keyword_tree_path}. "
                     f"To import into Lightroom: {import_path}")
        if choices:
            self._save_keyword_choices({
                **self._keyword_choices,
                **{word.lower(): path for word, path in choices.items()}})
        self._keyword_tree_mtime = None  # read it again
        self._refresh_keyword_tree()
        tree = self._keyword_tree
        added = {word.lower(): a.word for word, a in additions}
        added.update((word.lower(), word) for word in choices or {})
        changed = []
        for photo in self._get_completed_photos():
            meta = photo.metadata
            mine = [w for w in meta.new_words if w.lower() in added]
            if not mine and not any(k.lower() in added for k in meta.keywords):
                continue
            meta.keywords = tree.apply(
                [added.get(w.lower(), w) for w in [*meta.keywords, *mine]])[0]
            meta.new_words = [w for w in meta.new_words if w not in mine]
            changed.append(photo)
            if meta is self._detail_metadata:
                self._load_detail(photo)
        self._save_progress(changed)
        return import_path, changed

    def _strict_keywords(self):
        return bool(self._keyword_tree_path
                    and self.strict_keywords_check.isChecked())

    def _keyword_tree_ready(self):
        """Refresh the list. False if strict is on but there's no list to be
        strict about: carrying on would write unchecked keywords."""
        self._refresh_keyword_tree()
        if self._strict_keywords() and not self._keyword_tree:
            msg = ("Can't read the Lightroom keyword list. Import it again, or "
                   "turn off Strict in the Keywords tab.")
            self.log(msg)
            self.status_label.setText(msg)
            return False
        return True

    def _load_keywords(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Load Keywords", "",
            "Text Files (*.txt *.csv);;All Files (*)"
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
            self.keywords_edit.setPlainText(text)
            self.log(f"Loaded keywords from {path}")
        except Exception as e:
            self.log(f"Error loading keywords: {e}")

    # ── Prompt presets ──

    _BUILTIN_PRESETS = {
        "Default": (
            "Analyse this photograph and generate metadata for it.\n\n"
            "Title: A concise, descriptive title (5-10 words).\n"
            "Caption: A detailed description of the scene, subjects, "
            "lighting, mood, and composition (1-3 sentences).\n"
            "Keywords: 10-20 relevant keywords for search and cataloguing, "
            "covering subject matter, location type, mood, colours, "
            "photographic style, and season where apparent."
        ),
        "Landscape": (
            "Analyse this landscape photograph.\n\n"
            "Title: A concise, evocative title (5-10 words).\n"
            "Caption: Describe the scene, terrain, weather, light quality, "
            "and mood (1-3 sentences).\n"
            "Keywords: 15-20 keywords covering landscape type, geological "
            "features, vegetation, sky conditions, season, time of day, "
            "colours, and photographic style."
        ),
        "Portrait": (
            "Analyse this portrait photograph.\n\n"
            "Title: A concise title describing the subject (5-10 words).\n"
            "Caption: Describe the subject, their expression, pose, clothing, "
            "the lighting style (e.g. natural light, studio), and the background (1-3 sentences).\n"
            "Keywords: 15-20 keywords covering portrait style (e.g. headshot, environmental), "
            "subject's description, mood, lighting, colour palette, and composition."
        ),
        "Studio Portrait": (
            "Analyse this studio portrait photograph.\n\n"
            "Title: A concise title describing the subject (5-10 words).\n"
            "Caption: Describe the subject, their expression, pose, and clothing. Detail the studio lighting setup "
            "(e.g., Rembrandt, butterfly, high-key, low-key) and the backdrop (e.g., seamless paper, textured, plain) "
            "(1-3 sentences).\n"
            "Keywords: 15-20 keywords covering studio portrait, headshot, fashion, beauty, lighting style, "
            "backdrop color, mood, and composition."
        ),
        "Lifestyle": (
            "Analyse this lifestyle photograph.\n\n"
            "Title: An authentic title for this candid moment (5-10 words).\n"
            "Caption: Describe the people, their activity, the environment, and the overall candid feeling of the scene "
            "(1-3 sentences).\n"
            "Keywords: 15-20 keywords covering lifestyle, candid, authentic, everyday life, the specific activity, "
            "emotion, and setting."
        ),
        "Fashion": (
            "Analyse this fashion photograph.\n\n"
            "Title: A stylish title highlighting the clothing and look (5-10 words).\n"
            "Caption: Describe the model, the clothing, designer (if known), the setting, and the overall mood and style "
            "(e.g., street style, editorial) (1-3 sentences).\n"
            "Keywords: 15-20 keywords covering fashion, style, clothing, designer, model, editorial, street style, "
            "trend, and accessories."
        ),
        "Boudoir": (
            "Analyse this boudoir photograph.\n\n"
            "Title: An intimate and personal title for the portrait (5-10 words).\n"
            "Caption: Describe the subject, their mood (e.g., sensual, confident), the lighting (e.g., soft, dramatic), "
            "the setting, and pose (1-3 sentences).\n"
            "Keywords: 15-20 keywords covering boudoir, intimate, sensual, portrait, lingerie, beauty, empowerment, "
            "and mood."
        ),
        "Event": (
            "Analyse this event photograph.\n\n"
            "Title: A descriptive title capturing the moment (5-10 words).\n"
            "Caption: Describe the action, participants, setting, and "
            "atmosphere (1-3 sentences).\n"
            "Keywords: 15-20 keywords covering the event type, activities, "
            "people, setting, mood, and photographic style."
        ),
        "Product": (
            "Analyse this product photograph.\n\n"
            "Title: A clear, descriptive title (5-10 words).\n"
            "Caption: Describe the product, its features, styling, "
            "and presentation (1-3 sentences).\n"
            "Keywords: 15-20 keywords covering product type, features, "
            "materials, colours, style, and use case."
        ),
        "Sports": (
            "Analyse this sports photograph.\n\n"
            "Title: A dynamic title capturing the peak action (5-10 words).\n"
            "Caption: Describe the key players, the action taking place, the sport, "
            "and the intensity of the moment (1-3 sentences).\n"
            "Keywords: 15-20 keywords covering the sport, team names, player names, "
            "action (e.g. scoring, defending), equipment, venue, and emotion."
        ),
        "Wedding": (
            "Analyse this wedding photograph.\n\n"
            "Title: A romantic or descriptive title for the moment (5-10 words).\n"
            "Caption: Describe the people (e.g. bride, groom, guests), their actions, emotions, "
            "the setting (e.g. church, reception), and key details (e.g. dress, rings, flowers) (1-3 sentences).\n"
            "Keywords: 15-20 keywords covering wedding, ceremony, reception, bride, groom, "
            "love, celebration, and specific elements like wedding dress, rings, bouquet."
        ),
    }

    def _init_prompt_presets(self):
        """Initialise the prompt preset combo box with built-in and saved presets."""
        self._prompt_presets = dict(self._BUILTIN_PRESETS)

        # Load user-saved presets from settings
        raw = self.settings.value("prompt_presets", "{}")
        try:
            user_presets = json.loads(raw) if raw else {}
        except (json.JSONDecodeError, TypeError):
            user_presets = {}
        self._prompt_presets.update(user_presets)
        self._user_preset_names = set(user_presets.keys())

        self._refresh_preset_combo()

    def _refresh_preset_combo(self):
        """Refresh the preset combo box contents."""
        self.prompt_preset_combo.blockSignals(True)
        current = self.prompt_preset_combo.currentText()
        self.prompt_preset_combo.clear()

        # Built-in presets first
        for name in self._BUILTIN_PRESETS:
            self.prompt_preset_combo.addItem(name)

        # User presets after a separator
        if self._user_preset_names:
            self.prompt_preset_combo.insertSeparator(self.prompt_preset_combo.count())
            for name in sorted(self._user_preset_names):
                self.prompt_preset_combo.addItem(name)

        # Restore selection
        idx = self.prompt_preset_combo.findText(current)
        if idx >= 0:
            self.prompt_preset_combo.setCurrentIndex(idx)
        self.prompt_preset_combo.blockSignals(False)

    def _on_prompt_preset_selected(self, name: str):
        """Handle preset selection change — auto-load into editor."""
        if name and name in self._prompt_presets:
            self.prompt_edit.setText(self._prompt_presets[name])

    def _save_prompt_preset(self):
        """Save the current prompt as a new named preset."""
        from PySide6.QtWidgets import QInputDialog
        name, ok = QInputDialog.getText(
            self, "Save Preset", "Preset name:",
        )
        if not ok or not name.strip():
            return
        name = name.strip()

        # Prevent overwriting built-in presets via Save As
        if name in self._BUILTIN_PRESETS:
            QMessageBox.warning(
                self, "Cannot Save",
                f"'{name}' is a built-in preset. Use 'Update' to modify it,\n"
                f"or choose a different name."
            )
            return

        self._prompt_presets[name] = self.prompt_edit.toPlainText()
        self._user_preset_names.add(name)
        self._save_user_presets()
        self._refresh_preset_combo()
        self.prompt_preset_combo.setCurrentText(name)
        self.log(f"Saved preset: {name}")

    def _overwrite_prompt_preset(self):
        """Overwrite the currently selected preset with the current prompt text."""
        name = self.prompt_preset_combo.currentText()
        if not name:
            return

        reply = QMessageBox.question(
            self, "Update Preset",
            f"Overwrite preset '{name}' with the current prompt?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return

        self._prompt_presets[name] = self.prompt_edit.toPlainText()

        # If it's a built-in preset being modified, save it as a user override
        if name in self._BUILTIN_PRESETS:
            self._user_preset_names.add(name)

        self._save_user_presets()
        self.log(f"Updated preset: {name}")

    def _delete_prompt_preset(self):
        """Delete the currently selected preset."""
        name = self.prompt_preset_combo.currentText()
        if not name:
            return

        if name in self._BUILTIN_PRESETS and name not in self._user_preset_names:
            QMessageBox.information(
                self, "Cannot Delete",
                f"'{name}' is a built-in preset and cannot be deleted."
            )
            return

        reply = QMessageBox.question(
            self, "Delete Preset",
            f"Delete preset '{name}'?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return

        self._user_preset_names.discard(name)
        # Restore built-in version if it was overridden
        if name in self._BUILTIN_PRESETS:
            self._prompt_presets[name] = self._BUILTIN_PRESETS[name]
        else:
            self._prompt_presets.pop(name, None)

        self._save_user_presets()
        self._refresh_preset_combo()
        self.log(f"Deleted preset: {name}")

    def _save_user_presets(self):
        """Persist user presets to QSettings."""
        user_presets = {
            name: self._prompt_presets[name]
            for name in self._user_preset_names
            if name in self._prompt_presets
        }
        self.settings.setValue("prompt_presets", json.dumps(user_presets))

    def _reset_prompt(self):
        """Reset prompt to default."""
        self.prompt_edit.setText(self._BUILTIN_PRESETS["Default"])
        self.prompt_preset_combo.setCurrentText("Default")

    # ── Model recommendation ──

    def _detect_hardware(self) -> dict:
        """Detect GPU VRAM and system RAM. Cross-platform."""
        info = {"gpu_name": None, "vram_mb": None, "ram_mb": 0, "platform": "cpu_only"}

        # System RAM
        try:
            if sys.platform == "win32":
                # Try PowerShell first (wmic is deprecated/removed on Win11 24H2+)
                result = _run(
                    ["powershell", "-NoProfile", "-Command",
                     "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory"],
                    capture_output=True, text=True, timeout=10
                )
                if result.returncode == 0 and result.stdout.strip().isdigit():
                    info["ram_mb"] = int(result.stdout.strip()) // (1024 * 1024)
                else:
                    # Fallback to wmic for older Windows versions
                    result = _run(
                        ["wmic", "computersystem", "get", "TotalPhysicalMemory", "/value"],
                        capture_output=True, text=True, timeout=10
                    )
                    for line in result.stdout.strip().split("\n"):
                        if "TotalPhysicalMemory=" in line:
                            info["ram_mb"] = int(line.split("=")[1].strip()) // (1024 * 1024)
            elif sys.platform == "darwin":
                result = _run(
                    ["sysctl", "-n", "hw.memsize"],
                    capture_output=True, text=True, timeout=5
                )
                info["ram_mb"] = int(result.stdout.strip()) // (1024 * 1024)
            else:
                with open("/proc/meminfo") as f:
                    for line in f:
                        if line.startswith("MemTotal:"):
                            info["ram_mb"] = int(line.split()[1]) // 1024
                            break
        except Exception:
            info["ram_mb"] = None # Ensure it's explicitly None on failure

        # NVIDIA GPU
        try:
            result = _run(
                ["nvidia-smi", "--query-gpu=name,memory.total",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=10
            )
            if result.returncode == 0 and result.stdout.strip():
                best_name, best_vram = None, 0
                for line in result.stdout.strip().split("\n"):
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) >= 2:
                        try:
                            vram = int(parts[1])
                            if vram > best_vram:
                                best_vram = vram
                                best_name = parts[0]
                        except ValueError:
                            pass
                if best_name:
                    info["gpu_name"] = best_name
                    info["vram_mb"] = best_vram
                    info["platform"] = "nvidia"
                    return info
        except Exception:
            info["vram_mb"] = None # Ensure it's explicitly None on failure

        # Apple Silicon (shared memory)
        if sys.platform == "darwin":
            try:
                result = _run(
                    ["sysctl", "-n", "machdep.cpu.brand_string"],
                    capture_output=True, text=True, timeout=5
                )
                if "Apple" in result.stdout:
                    info["platform"] = "apple_silicon"
                    info["gpu_name"] = "Apple Silicon (unified memory)"
                    info["vram_mb"] = int((info["ram_mb"] or 0) * 0.7) # Use 70% of RAM as effective VRAM
            except Exception:
                info["vram_mb"] = None # Ensure it's explicitly None on failure

        # AMD / Intel / other GPUs — only when no NVIDIA or Apple GPU was found.
        # Cosmetic for the recommender: it shows the user their actual GPU
        # instead of "None detected", and uses VRAM where we can read it.
        if not info["gpu_name"]:
            try:
                name, vram = None, 0
                if sys.platform == "win32":
                    r = _run(["powershell", "-NoProfile", "-Command",
                              "Get-CimInstance Win32_VideoController | "
                              "Select-Object Name,AdapterRAM | ConvertTo-Json -Compress"],
                             capture_output=True, text=True, timeout=10)
                    if r.returncode == 0 and r.stdout.strip():
                        data = json.loads(r.stdout)
                        if isinstance(data, dict):
                            data = [data]
                        for gpu in data:
                            gname = (gpu.get("Name") or "").strip()
                            try:
                                gram_mb = int(gpu.get("AdapterRAM") or 0) // (1024 * 1024)
                            except (ValueError, TypeError):
                                gram_mb = 0
                            if gname and gram_mb >= vram:
                                name, vram = gname, gram_mb
                        # AdapterRAM is a 32-bit field capped at ~4095 MB, so it
                        # under-reports larger cards — treat that as unknown and
                        # let the recommender fall back to system RAM.
                        if vram >= 4095:
                            vram = 0
                elif sys.platform == "darwin":
                    r = _run(["system_profiler", "SPDisplaysDataType"],
                             capture_output=True, text=True, timeout=15)
                    if r.returncode == 0:
                        for line in r.stdout.split("\n"):
                            s = line.strip()
                            m = re.match(r"Chipset Model:\s*(.+)", s)
                            if m:
                                name = m.group(1).strip()
                            m = re.match(r"VRAM.*?:\s*(\d+)\s*(MB|GB)", s)
                            if m:
                                v = int(m.group(1))
                                vram = v * 1024 if m.group(2) == "GB" else v
                else:
                    r = _run(["lspci"], capture_output=True, text=True, timeout=10)
                    if r.returncode == 0:
                        for line in r.stdout.split("\n"):
                            if ("VGA compatible controller" in line
                                    or "3D controller" in line
                                    or "Display controller" in line):
                                name = line.split(":", 2)[-1].strip()
                                break
                    import glob
                    for p in glob.glob("/sys/class/drm/card*/device/mem_info_vram_total"):
                        try:
                            with open(p) as f:
                                vram = max(vram, int(f.read().strip()) // (1024 * 1024))
                        except Exception:
                            pass
                if name:
                    info["gpu_name"] = name
                    low = name.lower()
                    info["platform"] = (
                        "amd" if any(k in low for k in ("amd", "radeon", "ati"))
                        else "intel" if "intel" in low
                        else "gpu"
                    )
                    if vram > 0:
                        info["vram_mb"] = vram
            except Exception:
                info["vram_mb"] = None # Ensure it's explicitly None on failure

        return info

    # Gemma 4 lineup, sizes as listed in Ollama's library (QAT builds, which
    # hold up best at 4-bit). Every Gemma 4 model reads images, and every one
    # is a reasoning model — handled by switching reasoning off per request.
    _GEMMA4 = {
        "e2b": {"model": "gemma4:e2b-it-qat", "lm_studio": "gemma-4-e2b",
                "desc": "Gemma 4 E2B", "size": "~4.3GB download"},
        "e4b": {"model": "gemma4:e4b-it-qat", "lm_studio": "gemma-4-e4b",
                "desc": "Gemma 4 E4B", "size": "~6.1GB download"},
        "12b": {"model": "gemma4:12b-it-qat", "lm_studio": "gemma-4-12b",
                "desc": "Gemma 4 12B", "size": "~7.2GB download"},
        "26b": {"model": "gemma4:26b-a4b-it-qat", "lm_studio": "gemma-4-26b-a4b",
                "desc": "Gemma 4 26B-A4B", "size": "~16GB download"},
    }

    def _show_remote_model_suggestions(self):
        """Show a dialog with general model suggestions for a remote server."""
        msg = QMessageBox(self)
        msg.setWindowTitle("Model Suggestions")
        msg.setIcon(QMessageBox.Information)
        msg.setText("Recommended models for your remote Ollama server:")

        # Create a detailed layout for the message box
        grid = QGridLayout()
        grid.setSpacing(10)
        for i, rec in enumerate(reversed(self._GEMMA4.values())):
            pull_cmd = f"ollama pull {rec['model']}"
            label = QLabel(f"<b>{rec['desc']}</b><br><small>{rec['size']}</small>")
            grid.addWidget(label, i, 0)

            pull_btn = QPushButton(f"Pull {rec['model']}")
            pull_btn.clicked.connect(lambda _, cmd=pull_cmd: self._pull_model(cmd))
            grid.addWidget(pull_btn, i, 1)

            copy_btn = QPushButton("Copy Command")
            copy_btn.clicked.connect(lambda _, cmd=pull_cmd: QApplication.clipboard().setText(cmd))
            grid.addWidget(copy_btn, i, 2)

        # The standard QMessageBox doesn't support custom layouts well, so we
        # create a dummy widget to hold our layout and set it on the box.
        dummy_widget = QWidget()
        dummy_widget.setLayout(grid)
        msg.layout().addWidget(dummy_widget, 1, 1, 1, msg.layout().columnCount())
        msg.addButton("Close", QMessageBox.RejectRole)
        msg.exec()

    def _get_model_recommendation(self, info: dict) -> dict:
        """Recommend a model that fits with room to spare.

        The old rule counted 70% of a Mac's memory as usable, which ignored
        everything else running (Lightroom, a browser). A model that only just
        fits gets read back from disk as it generates: on a 32GB M2 Max a 27B
        and a 26B-A4B both ran at 3-6 tokens a second, against 14-19 for one
        that fitted. So size by total memory with generous headroom."""
        ram_gb = (info.get("ram_mb") or 0) / 1024
        vram_gb = (info.get("vram_mb") or 0) / 1024
        platform = info.get("platform") or ""

        if platform == "apple_silicon":
            # Unified memory is shared with the OS and every open app.
            if ram_gb >= 46:
                key, why = "26b", ("A mixture-of-experts model: 26B of knowledge, "
                                   "but only about 4B used per word, so it runs "
                                   "much faster than its size suggests.")
            elif ram_gb >= 23:
                key, why = "12b", ("Good captions, and small enough to stay in "
                                   "memory alongside Lightroom and a browser.")
            elif ram_gb >= 14:
                key, why = "e4b", "Fits comfortably alongside your other apps."
            else:
                key, why = "e2b", "The smallest option; leaves room for the system."
        elif vram_gb > 0:
            # A discrete card holds the model on its own, but needs a couple of
            # GB spare for the image and working memory.
            if vram_gb >= 20:
                key, why = "26b", ("Fits in your graphics memory with room to spare, "
                                   "and only about 4B of it is used per word.")
            elif vram_gb >= 10:
                key, why = "12b", "Fits in your graphics memory with room to spare."
            elif vram_gb >= 7.5:
                # E4B is 6.1GB, so a 6GB card can't hold it with any room.
                key, why = "e4b", "Fits in your graphics memory."
            else:
                key, why = "e2b", "The smallest option, for limited graphics memory."
        else:
            # No usable GPU: it runs on the processor, where size costs most.
            key = "e4b" if ram_gb >= 16 else "e2b"
            why = ("Running on the processor is slow at any size, so a small "
                   "model keeps it bearable.")
        rec = dict(self._GEMMA4[key])
        rec["why"] = why
        rec["pull"] = f"ollama pull {rec['model']}"
        return rec

    def _recommend_model(self):
        """Detect hardware and show recommendation."""
        self.log("Detecting hardware...")
        is_local = "localhost" in self.ollama_url.text() or "127.0.0.1" in self.ollama_url.text()
        if not is_local:
            self._show_remote_model_suggestions()
            return

        info = self._detect_hardware()

        hw_lines = []
        if info["gpu_name"]:
            hw_lines.append(f"GPU: {info['gpu_name']}")
        # On Apple Silicon "VRAM" is only an estimate carved out of shared
        # memory, and the recommendation no longer uses it, so don't show it.
        if info["vram_mb"] and info.get("platform") != "apple_silicon":
            hw_lines.append(f"VRAM: {info['vram_mb'] / 1024:.1f} GB")
        if info["ram_mb"]:
            hw_lines.append(f"System RAM: {float(info['ram_mb']) / 1024:.1f} GB")
        if not info["gpu_name"]:
            hw_lines.append("GPU: None detected (will use system RAM)")
        hw_summary = "\n".join(hw_lines)
        self.log(f"Hardware: " + "; ".join(hw_lines))

        rec = self._get_model_recommendation(info)

        msg = QMessageBox(self)
        msg.setWindowTitle("Model Recommendation")
        msg.setIcon(QMessageBox.Information)
        msg.setText(f"Detected Hardware:\n{hw_summary}")

        if self.backend == "openai":
            # LM Studio user
            # MLX is Apple Silicon's native format in LM Studio; elsewhere a
            # 4-bit GGUF build (QAT where offered) is the right choice.
            build = ("Choose an MLX build, the native format for Apple Silicon "
                     "(QAT or 4-bit)."
                     if info.get("platform") == "apple_silicon" else
                     "Choose a QAT or Q4_K_M build.")
            msg.setInformativeText(
                f"Recommended: {rec['desc']}\n{rec['size']}\n{rec['why']}\n\n"
                f"In LM Studio, go to the Discover tab and search for:\n"
                f"  {rec['lm_studio']}\n\n{build}"
            )
            msg.addButton("OK", QMessageBox.AcceptRole)
        else:
            # Ollama user
            msg.setInformativeText(
                f"Recommended: {rec['desc']}\n{rec['size']}\n{rec['why']}\n\n"
                f"Command: {rec['pull']}\n\n"
                f"Click 'Pull Model' to download now, or 'Copy Command' to run manually."
            )
            pull_btn = msg.addButton("Pull Model", QMessageBox.AcceptRole)
            copy_btn = msg.addButton("Copy Command", QMessageBox.ActionRole)
            msg.addButton("Close", QMessageBox.RejectRole)

        msg.exec()

        if self.backend == "ollama":
            if msg.clickedButton() == pull_btn:
                self._pull_model(rec["pull"])
            elif msg.clickedButton() == copy_btn:
                QApplication.clipboard().setText(rec["pull"])
                self.status_label.setText("Pull command copied to clipboard")

    def _pull_model(self, command: str):
        """Pull model via Ollama with progress."""
        model_name = command.replace("ollama pull ", "").strip()
        self.log(f"Pulling model: {model_name}...")

        self.model_download_widget.setVisible(True)
        self.model_download_close_btn.setVisible(False)
        self.model_download_progress.setVisible(True)
        self.model_download_label.setText(f"Downloading {model_name}...")
        self.model_download_label.setStyleSheet(
            "font-size: 14px; font-weight: 600; border: none;"
        )
        set_tone(self.model_download_label, "accent")
        self.model_download_progress.setValue(0)

        class PullThread(QThread):
            progress_update = Signal(float, float) # completed, total
            finished = Signal(str)

            def run(self_thread):
                url = self.ollama_url.text().rstrip("/")
                api_key = self.api_key_edit.text().strip()
                headers = {"Content-Type": "application/json"}
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"

                try:
                    resp = requests.post(
                        f"{url}/api/pull",
                        headers=headers,
                        json={"model": model_name, "stream": True},
                        stream=True,
                        timeout=(10, 600) # 10s connect, 10m read
                    )
                    resp.raise_for_status()

                    for line in resp.iter_lines():
                        if not line:
                            continue
                        try:
                            data = json.loads(line)
                            if "total" in data and "completed" in data:
                                self_thread.progress_update.emit(
                                    float(data["completed"]),
                                    float(data["total"])
                                )
                            if data.get("status") == "success":
                                self_thread.finished.emit(f"Model {model_name} downloaded successfully!")
                                return
                        except json.JSONDecodeError:
                            continue # Ignore non-json lines
                    self_thread.finished.emit(f"Download finished for {model_name}.")
                except requests.exceptions.RequestException as e:
                    self_thread.finished.emit(f"Connection error: {e}")
                except Exception as e:
                    self_thread.finished.emit(f"Error: {e}")

        self._pull_thread = PullThread()
        self._pull_thread.progress_update.connect(self._on_pull_progress)
        self._pull_thread.finished.connect(self._on_pull_finished)
        self._pull_thread.start()

    def _on_pull_progress(self, completed: float, total: float):
        C_INT_MAX = 2**31 - 1
        if total > 0:
            percent = int((completed / total) * 100)
            if total > C_INT_MAX:
                # Scale values to fit within a large integer range to prevent overflow
                # QProgressBar is limited to 32-bit signed integers.
                scaled_max = 1_000_000
                scaled_completed = int((completed / total) * scaled_max)
                self.model_download_progress.setMaximum(scaled_max)
                self.model_download_progress.setValue(scaled_completed)
            else:
                self.model_download_progress.setMaximum(int(total))
                self.model_download_progress.setValue(int(completed))
            self.model_download_label.setText(f"Downloading... {percent}%")

    def _on_pull_finished(self, message: str):
        self.log(message)
        self.model_download_close_btn.setVisible(True)
        self.model_download_progress.setVisible(False)

        if "successfully" in message or "finished" in message:
            self.model_download_label.setText(message)
            self.model_download_label.setStyleSheet(
                "font-size: 14px; font-weight: 600; border: none;"
            )
            set_tone(self.model_download_label, "good")
            QTimer.singleShot(1000, self._refresh_models)
        else:
            self.model_download_label.setText(message)
            self.model_download_label.setStyleSheet(
                "font-size: 14px; font-weight: 600; border: none;"
            )
            set_tone(self.model_download_label, "bad")

        # Clean up thread reference safely
        QTimer.singleShot(2000, lambda: setattr(self, '_pull_thread', None))


# ─────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────

def main():
    app = QApplication(sys.argv)
    app.setApplicationName("PhotoScribe")
    # Matches photoscribe.desktop (written by install.sh), so Linux docks
    # show the PhotoScribe icon for the window rather than a generic one.
    app.setDesktopFileName("photoscribe")
    app.setStyle("Fusion")

    # The theme is set in PhotoScribe's constructor via _load_settings -> _apply_theme.
    # To prevent a flicker of unstyled content, we apply the dark theme here at startup.
    # The palettes and stylesheets are loaded below and attached to the PhotoScribe class.
    app.setPalette(PhotoScribe._dark_palette)
    app.setStyleSheet(PhotoScribe._dark_stylesheet)

    window = PhotoScribe()
    window.show()
    sys.exit(app.exec())


def _get_resource_path(relative_path):
    """Get absolute path to resource, works for dev and for PyInstaller."""
    if hasattr(sys, '_MEIPASS'):
        # PyInstaller creates a temp folder and stores path in _MEIPASS
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), relative_path)

def _load_stylesheet(filename):
    """Load a QSS file from the application directory."""
    try:
        path = _get_resource_path(filename)
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        print(f"Warning: {filename} not found.", file=sys.stderr)
        return ""

PhotoScribe._dark_stylesheet = _load_stylesheet("style.qss")
PhotoScribe._light_stylesheet = _load_stylesheet("style_light.qss")
STYLESHEET = PhotoScribe._dark_stylesheet  # the name upstream (and its tests) use

dark_palette = QPalette()
dark_palette.setColor(QPalette.Window, QColor("#1a1a1e"))
dark_palette.setColor(QPalette.WindowText, QColor("#e0e0e0"))
dark_palette.setColor(QPalette.Base, QColor("#222226"))
dark_palette.setColor(QPalette.AlternateBase, QColor("#1c1c20"))
dark_palette.setColor(QPalette.Text, QColor("#e0e0e0"))
dark_palette.setColor(QPalette.Button, QColor("#2a2a30"))
dark_palette.setColor(QPalette.ButtonText, QColor("#e0e0e0"))
dark_palette.setColor(QPalette.Highlight, QColor("#e8a23a"))
dark_palette.setColor(QPalette.HighlightedText, QColor("#1a1a1e"))
dark_palette.setColor(QPalette.ToolTipBase, QColor("#2a2a30"))
dark_palette.setColor(QPalette.ToolTipText, QColor("#e0e0e0"))

light_palette = QPalette()
light_palette.setColor(QPalette.Window, QColor("#f0f0f0"))
light_palette.setColor(QPalette.WindowText, QColor("#222222"))
light_palette.setColor(QPalette.Base, QColor("#ffffff"))
light_palette.setColor(QPalette.AlternateBase, QColor("#f7f7f7"))
light_palette.setColor(QPalette.Text, QColor("#222222"))
light_palette.setColor(QPalette.Button, QColor("#e1e1e1"))
light_palette.setColor(QPalette.ButtonText, QColor("#222222"))
light_palette.setColor(QPalette.Highlight, QColor("#0078d7"))
light_palette.setColor(QPalette.HighlightedText, QColor("#ffffff"))
light_palette.setColor(QPalette.ToolTipBase, QColor("#ffffff"))
light_palette.setColor(QPalette.ToolTipText, QColor("#222222"))

PhotoScribe._dark_palette = dark_palette
PhotoScribe._light_palette = light_palette

def _apply_theme(self):
    """Apply the current theme (light or dark) to the application."""
    app = QApplication.instance()
    light = self.current_theme == "light"
    stylesheet = self._light_stylesheet if light else self._dark_stylesheet
    # Setting an app-wide stylesheet restyles every widget, so only do it when
    # it changes (main() has already applied the dark one).
    if app.styleSheet() != stylesheet:
        app.setPalette(self._light_palette if light else self._dark_palette)
        app.setStyleSheet(stylesheet)
    if light:
        self._set_button_icon(self.toggle_theme_btn, "Dark Theme", "weather-clear-night", "🌙")
    else:
        self._set_button_icon(self.toggle_theme_btn, "Light Theme", "weather-clear", "☀️")

# Monkey-patch the method into the class
PhotoScribe._apply_theme = _apply_theme


if __name__ == "__main__":
    main()
