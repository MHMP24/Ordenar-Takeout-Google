"""Extracción de fecha real e índice de sidecars para Google Takeout.

Versión actual registrada en version.py — Creado por Claude.
"""

from __future__ import annotations

import io
import json
import os
import re
import struct
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from pathlib import Path
from typing import BinaryIO, Callable, Optional

from PIL import Image

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:
    pass

# Época Mac (1904-01-01 00:00:00 UTC) respecto a época Unix (1970-01-01 00:00:00 UTC)
MAC_EPOCH_OFFSET = 2082844800
QT_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
MIN_VALID_YEAR = 1980

EXIF_TAG_DATETIME_ORIGINAL = 0x9003  # 36867
EXIF_TAG_DATETIME_DIGITIZED = 0x9004  # 36868
EXIF_TAG_DATETIME = 0x0132  # 306
EXIF_IFD_POINTER = 0x8769
GPS_IFD_POINTER = 0x8825
GPS_TAG_VERSION = 0x0000
GPS_TAG_LAT_REF = 0x0001
GPS_TAG_LAT = 0x0002
GPS_TAG_LON_REF = 0x0003
GPS_TAG_LON = 0x0004
GPS_TAG_ALT_REF = 0x0005
GPS_TAG_ALT = 0x0006

TIFF_MAGICS = {42, 0x4F52, 0x5352, 0x0055}  # TIFF, Olympus ORF (RO/RS), Panasonic RW2

RAW_TIFF_EXTENSIONS = {
    ".dng", ".cr2", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".pef", ".orf", ".rw2", ".srw",
}
RAW_ISOBMFF_EXTENSIONS = {".cr3"}
RAW_RAF_EXTENSIONS = {".raf"}

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".webp", ".jxl",
    ".tif", ".tiff", ".bmp", ".gif", ".heic", ".heif", ".avif",
} | RAW_TIFF_EXTENSIONS | RAW_ISOBMFF_EXTENSIONS | RAW_RAF_EXTENSIONS

VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".3gpp", ".avi", ".mkv", ".mts", ".m2ts",
    ".webm", ".wmv", ".mpg", ".mpeg", ".mod", ".vob", ".ogv", ".flv", ".asf", ".mp",
}
VIDEO_PARSE_EXTENSIONS = {".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".3gpp", ".mp"}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

SOURCE_LABELS: dict[str, str] = {
    "exif": "EXIF original/digitalización",
    "exif_mod": "EXIF DateTime (modificación)",
    "video_apple": "Metadata de video (Apple, hora local)",
    "video_meta": "Metadata de video (mvhd, UTC a hora local)",
    "takeout_json": "JSON de Google (photoTakenTime)",
    "takeout_json_approx": "JSON de Google (emparejado por nombre aproximado)",
    "filename": "Nombre del archivo (patrón de fecha)",
    "edited_original": "Fecha de la foto original (versión editada)",
    "fs_mtime": "Fecha de modificación en disco",
    "other": "Otros archivos (sin fecha)",
    "none": "Sin fecha confiable",
}

TILDE_RE = re.compile(r"~\d+$")
SIDECAR_SUFFIX = ".supplemental-metadata"
EDITED_RE = re.compile(
    r"-(edited|editado|editada|modifi[eé]|bearbeitet|modificato|bewerkt)$", re.IGNORECASE
)
DUP_RE = re.compile(r"^(.*)\((\d+)\)$")
TAKEOUT_ROOT_RE = re.compile(r"^takeout(?:\s*\(\d+\)|\s+\d+|-\d{8}t\d{6}z.*)?$", re.IGNORECASE)
LONG_NAME_THRESHOLD = 35

EXIF_DATE_RE = re.compile(r"(\d{4})[:\-/](\d{2})[:\-/](\d{2})[ T](\d{2}):(\d{2}):(\d{2})")
ISO_BYTES_RE = re.compile(rb"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})")
TIFF_HEADER_RE = re.compile(rb"II\*\x00|MM\x00\*")
APPLE_CREATION_KEY = b"com.apple.quicktime.creationdate"

MAX_MOOV_BYTES = 128 * 1024 * 1024
BMFF_HEAD_BYTES = 4 * 1024 * 1024
BMFF_TAIL_BYTES = 2 * 1024 * 1024
TIFF_BLOB_MAX_BYTES = 1024 * 1024

# Patrones comunes de fechas en nombres de archivo (cámaras, Android, Pixel, WhatsApp, capturas)
FILENAME_DATE_PATTERNS = [
    # V2.18: WhatsApp de escritorio/web: "WhatsApp Image 2021-03-05 at 14.22.10.jpeg"
    re.compile(
        r"(?<!\d)(19\d{2}|20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])"
        r"\s+(?:at|a las|às|à|um)\s+([01]\d|2[0-3])[.:]([0-5]\d)[.:]([0-5]\d)(?!\d)",
        re.IGNORECASE,
    ),
    # V2.18: se aceptan milisegundos pegados a los segundos (Pixel: PXL_20230102_153022123)
    re.compile(
        r"(?<!\d)(19\d{2}|20\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
        r"[-_T .]?([01]\d|2[0-3])[-_.]?([0-5]\d)[-_.]?([0-5]\d)(?:\d{3})?(?!\d)"
    ),
    re.compile(
        r"(?<!\d)(19\d{2}|20\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])(?!\d)"
    ),
]


@dataclass(frozen=True)
class DateResult:
    dt: Optional[datetime]
    source: str
    strong: bool = True
    note: str = ""


@dataclass
class Sidecar:
    sidecar_id: str
    display_path: str
    container_parent: str
    filename: str
    rel_parent_parts: tuple[str, ...]
    title: str
    taken_ts: Optional[int]
    lat: Optional[float] = None
    lon: Optional[float] = None
    alt: Optional[float] = None  # V2.18: altitud de geoData (metros), para escribirla en el EXIF


def media_ext(name: str) -> str:
    """Normaliza la extensión quitando sufijos tipo .jpg~2."""
    return TILDE_RE.sub("", os.path.splitext(name)[1].lower())


def norm_text(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def is_valid_media_datetime(dt: datetime) -> bool:
    """Valida que la fecha no sea un valor corrupto (ej. 1970-01-01, 0000 o futuro lejano)."""
    if dt.year < MIN_VALID_YEAR:
        return False
    return dt <= datetime.now() + timedelta(days=2)


# ---------------------------------------------------------------------------
# Zonas horarias (V2.12)
# El JSON de Google y el átomo mvhd de los videos guardan la hora en UTC. Para saber el
# día real hay que pasarla a la hora local DEL LUGAR donde se sacó la foto, no la de la PC.
# Prioridad: zona por coordenadas del JSON (geoData) > zona nombrada (--zona-horaria,
# respeta horarios de verano históricos) > offset fijo (--utc-offset) > zona de la PC.
# Requiere "pip install timezonefinder tzdata" (tzdata hace falta en Windows); si no
# están instalados, se usa la conversión anterior sin romper nada.
# ---------------------------------------------------------------------------
_TZ_FINDER: object = None
_TZ_FINDER_FAILED = False


def get_zone(name: Optional[str]) -> Optional[tzinfo]:
    """ZoneInfo por nombre IANA (ej. 'America/Argentina/Buenos_Aires') o None si no existe."""
    if not name:
        return None
    return _zone_cached(name)


@lru_cache(maxsize=512)
def _zone_cached(name: str) -> Optional[tzinfo]:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return None


def geo_timezone_available() -> bool:
    """True si se puede convertir coordenadas a zona horaria (timezonefinder + tzdata)."""
    return _get_tz_finder() is not None and get_zone("America/Argentina/Buenos_Aires") is not None


def _get_tz_finder() -> object:
    global _TZ_FINDER, _TZ_FINDER_FAILED
    if _TZ_FINDER is None and not _TZ_FINDER_FAILED:
        try:
            from timezonefinder import TimezoneFinder

            _TZ_FINDER = TimezoneFinder()
        except Exception:
            _TZ_FINDER_FAILED = True
    return _TZ_FINDER


def zone_name_for_coords(lat: Optional[float], lon: Optional[float]) -> Optional[str]:
    if lat is None or lon is None:
        return None
    # ~1 km de precisión alcanza y permite cachear miles de fotos del mismo lugar
    return _zone_name_cached(round(lat, 2), round(lon, 2))


@lru_cache(maxsize=4096)
def _zone_name_cached(lat: float, lon: float) -> Optional[str]:
    finder = _get_tz_finder()
    if finder is None:
        return None
    try:
        return finder.timezone_at(lat=lat, lng=lon)  # type: ignore[attr-defined]
    except Exception:
        return None


def utc_to_local(
    dt_utc: datetime,
    utc_offset_hours: Optional[float] = None,
    tz: Optional[tzinfo] = None,
) -> datetime:
    if tz is not None:
        return dt_utc.astimezone(tz).replace(tzinfo=None)
    if utc_offset_hours is not None:
        return (dt_utc + timedelta(hours=utc_offset_hours)).replace(tzinfo=None)
    return dt_utc.astimezone().replace(tzinfo=None)


def unix_to_local(
    value: object,
    utc_offset_hours: Optional[float] = None,
    tz: Optional[tzinfo] = None,
) -> Optional[datetime]:
    try:
        stamp = int(float(str(value)))
        if stamp <= 0:
            return None
        local = utc_to_local(datetime.fromtimestamp(stamp, tz=timezone.utc), utc_offset_hours, tz)
    except (TypeError, ValueError, OSError, OverflowError):
        return None
    return local if is_valid_media_datetime(local) else None


def _parse_exif_datetime_raw(value: object) -> tuple[Optional[datetime], bool]:
    """Devuelve (datetime_valido, vio_texto_no_vacio_invalido)."""
    if value is None:
        return None, False
    if isinstance(value, bytes):
        value = value.split(b"\x00", 1)[0].decode("ascii", errors="ignore")
    text = str(value).strip().rstrip("\x00")
    if not text:
        return None, False
    if text.startswith("0000"):
        return None, True
    match = EXIF_DATE_RE.search(text)
    if match:
        try:
            dt = datetime(*(int(part) for part in match.groups()))
            if is_valid_media_datetime(dt):
                return dt, False
        except ValueError:
            pass
    return None, True


def _parse_exif_datetime(value: object) -> Optional[datetime]:
    dt, _ = _parse_exif_datetime_raw(value)
    return dt


def _parse_tiff_ifd_stream(
    stream: BinaryIO,
    tiff_start: int,
) -> tuple[Optional[DateResult], Optional[DateResult], bool]:
    """Lee fechas EXIF (strong vs weak) directamente desde un bloque TIFF/RAW."""
    saw_invalid = False
    try:
        stream.seek(tiff_start)
        header = stream.read(8)
        if len(header) < 8:
            return None, None, False
        endian_marker = header[:2]
        if endian_marker == b"II":
            endian = "<"
        elif endian_marker == b"MM":
            endian = ">"
        else:
            return None, None, False

        magic, ifd0_offset = struct.unpack_from(endian + "HI", header, 2)
        if magic not in TIFF_MAGICS:
            return None, None, False

        def read_ifd_dates(offset: int) -> tuple[dict[int, datetime], Optional[int], bool]:
            dates: dict[int, datetime] = {}
            sub_ifd_offset: Optional[int] = None
            bad = False
            stream.seek(tiff_start + offset)
            cnt_raw = stream.read(2)
            if len(cnt_raw) < 2:
                return dates, None, False
            count = min(struct.unpack(endian + "H", cnt_raw)[0], 2000)
            raw_entries = stream.read(count * 12)
            for i in range(0, len(raw_entries) - 11, 12):
                tag, typ, cnt, val_or_off = struct.unpack_from(endian + "HHII", raw_entries, i)
                if tag == EXIF_IFD_POINTER and cnt == 1:
                    if typ == 4 and val_or_off > 0:
                        sub_ifd_offset = val_or_off
                    elif typ == 3:
                        short_ptr = struct.unpack_from(endian + "H", raw_entries, i + 8)[0]
                        if short_ptr > 0:
                            sub_ifd_offset = short_ptr
                elif tag in (EXIF_TAG_DATETIME_ORIGINAL, EXIF_TAG_DATETIME_DIGITIZED, EXIF_TAG_DATETIME):
                    if typ == 2 and 0 < cnt <= 64:
                        if cnt <= 4:
                            raw_str = raw_entries[i + 8 : i + 8 + cnt]
                        else:
                            stream.seek(tiff_start + val_or_off)
                            raw_str = stream.read(cnt)
                        parsed, was_bad = _parse_exif_datetime_raw(raw_str)
                        if parsed:
                            dates[tag] = parsed
                        elif was_bad:
                            bad = True
            return dates, sub_ifd_offset, bad

        ifd0_dates, sub_offset, bad0 = read_ifd_dates(ifd0_offset)
        saw_invalid = saw_invalid or bad0
        sub_dates: dict[int, datetime] = {}
        if sub_offset is not None:
            sub_dates, _, bad1 = read_ifd_dates(sub_offset)
            saw_invalid = saw_invalid or bad1

        strong_res: Optional[DateResult] = None
        for d_map in (sub_dates, ifd0_dates):
            for tag in (EXIF_TAG_DATETIME_ORIGINAL, EXIF_TAG_DATETIME_DIGITIZED):
                if tag in d_map:
                    strong_res = DateResult(d_map[tag], "exif", strong=True)
                    break
            if strong_res:
                break

        weak_res: Optional[DateResult] = None
        for d_map in (ifd0_dates, sub_dates):
            if EXIF_TAG_DATETIME in d_map:
                weak_res = DateResult(d_map[EXIF_TAG_DATETIME], "exif_mod", strong=False)
                break

        return strong_res, weak_res, saw_invalid
    except Exception:
        return None, None, saw_invalid


def _sniff_magic(head: bytes) -> str:
    if head.startswith(b"\xff\xd8"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"FUJIFILMCCD-RAW"):
        return "raf"
    if head[:4] in (b"II*\x00", b"MM\x00*", b"IIRO", b"IIRS", b"II\x55\x00"):
        return "tiff"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "bmff"
    return "unknown"


def _jpeg_tiff_blob(stream: BinaryIO) -> Optional[bytes]:
    if stream.read(2) != b"\xff\xd8":
        return None
    for _ in range(300):
        byte = stream.read(1)
        if not byte:
            return None
        if byte != b"\xff":
            continue
        marker = stream.read(1)
        while marker == b"\xff":
            marker = stream.read(1)
        if not marker:
            return None
        code = marker[0]
        if code in (0xD9, 0xDA):
            return None
        if code in (0x00, 0x01) or 0xD0 <= code <= 0xD8:
            continue
        raw_size = stream.read(2)
        if len(raw_size) != 2:
            return None
        size = int.from_bytes(raw_size, "big") - 2
        if size < 0:
            return None
        if code == 0xE1:
            content = stream.read(size)
            if content.startswith(b"Exif\x00\x00"):
                return content[6:]
        else:
            stream.seek(size, os.SEEK_CUR)
    return None


def _png_tiff_blob(stream: BinaryIO) -> Optional[bytes]:
    if stream.read(8) != b"\x89PNG\r\n\x1a\n":
        return None
    for _ in range(1000):
        header = stream.read(8)
        if len(header) < 8:
            return None
        length = int.from_bytes(header[:4], "big")
        kind = header[4:8]
        if kind == b"eXIf":
            return stream.read(length)
        if kind == b"IEND":
            return None
        stream.seek(length + 4, os.SEEK_CUR)
    return None


def _webp_tiff_blob(stream: BinaryIO) -> Optional[bytes]:
    head = stream.read(12)
    if head[:4] != b"RIFF" or head[8:12] != b"WEBP":
        return None
    for _ in range(500):
        header = stream.read(8)
        if len(header) < 8:
            return None
        kind = header[:4]
        length = int.from_bytes(header[4:8], "little")
        if kind == b"EXIF":
            data = stream.read(length)
            return data[6:] if data.startswith(b"Exif\x00\x00") else data
        stream.seek(length + (length & 1), os.SEEK_CUR)
    return None


def _scan_exif_in_jpeg_head(
    stream: BinaryIO,
    start_offset: int = 0,
) -> tuple[Optional[DateResult], Optional[DateResult], bool]:
    try:
        stream.seek(start_offset)
        head = stream.read(512 * 1024)
        idx = head.find(b"Exif\x00\x00")
        if idx == -1:
            return None, None, False
        return _parse_tiff_ifd_stream(io.BytesIO(head[idx + 6 :]), 0)
    except Exception:
        return None, None, False


def _extract_raf_exif(stream: BinaryIO) -> tuple[Optional[DateResult], Optional[DateResult], bool]:
    try:
        stream.seek(0)
        header = stream.read(92)
        if len(header) < 92 or not header.startswith(b"FUJIFILMCCD-RAW"):
            return None, None, False
        jpeg_offset = struct.unpack(">I", header[84:88])[0]
        if jpeg_offset > 0:
            stream.seek(jpeg_offset)
            blob = _jpeg_tiff_blob(stream)
            if blob:
                return _parse_tiff_ifd_stream(io.BytesIO(blob), 0)
            return _scan_exif_in_jpeg_head(stream, start_offset=jpeg_offset)
    except Exception:
        pass
    return None, None, False


def _extract_cr3_exif(stream: BinaryIO) -> tuple[Optional[DateResult], Optional[DateResult], bool]:
    try:
        stream.seek(0, os.SEEK_END)
        file_size = stream.tell()
        return _scan_cr3_boxes(stream, 0, file_size)
    except Exception:
        return None, None, False


def _scan_cr3_boxes(
    stream: BinaryIO,
    start: int,
    end: int,
) -> tuple[Optional[DateResult], Optional[DateResult], bool]:
    best_weak: Optional[DateResult] = None
    saw_invalid = False
    pos = start
    while pos + 8 <= end:
        stream.seek(pos)
        header = stream.read(8)
        if len(header) < 8:
            break
        size, box_type = struct.unpack(">I4s", header)
        header_len = 8
        if size == 1:
            ext = stream.read(8)
            if len(ext) < 8:
                break
            size = struct.unpack(">Q", ext)[0]
            header_len = 16
        elif size == 0:
            size = end - pos
        if size < header_len or pos + size > end:
            break

        if box_type == b"moov":
            s_res, w_res, bad = _scan_cr3_boxes(stream, pos + header_len, pos + size)
            saw_invalid = saw_invalid or bad
            if s_res:
                return s_res, w_res or best_weak, saw_invalid
            if w_res and best_weak is None:
                best_weak = w_res
        elif box_type == b"uuid" and pos + header_len + 16 <= pos + size:
            s_res, w_res, bad = _scan_cr3_boxes(stream, pos + header_len + 16, pos + size)
            saw_invalid = saw_invalid or bad
            if s_res:
                return s_res, w_res or best_weak, saw_invalid
            if w_res and best_weak is None:
                best_weak = w_res
        elif box_type in (b"CMT2", b"CMT1"):
            s_res, w_res, bad = _parse_tiff_ifd_stream(stream, pos + header_len)
            saw_invalid = saw_invalid or bad
            if s_res:
                return s_res, w_res or best_weak, saw_invalid
            if w_res and best_weak is None:
                best_weak = w_res
        pos += size
    return None, best_weak, saw_invalid


def _scan_bmff_tiff_fallback(
    stream: BinaryIO,
) -> tuple[Optional[DateResult], Optional[DateResult], bool]:
    """Respaldo heurístico para BMFF (HEIC/AVIF/CR3) buscando cabeceras TIFF al inicio/fin."""
    best_weak: Optional[DateResult] = None
    saw_invalid = False
    try:
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        regions = [(0, min(size, BMFF_HEAD_BYTES))]
        if size > BMFF_HEAD_BYTES:
            regions.append((max(BMFF_HEAD_BYTES, size - BMFF_TAIL_BYTES), size))
        found = 0
        for start, end in regions:
            stream.seek(start)
            data = stream.read(end - start)
            for match in TIFF_HEADER_RE.finditer(data):
                blob = data[match.start() : match.start() + TIFF_BLOB_MAX_BYTES]
                s_res, w_res, bad = _parse_tiff_ifd_stream(io.BytesIO(blob), 0)
                saw_invalid = saw_invalid or bad
                if s_res:
                    return s_res, w_res or best_weak, saw_invalid
                if w_res and best_weak is None:
                    best_weak = w_res
                found += 1
                if found >= 8:
                    return None, best_weak, saw_invalid
    except Exception:
        pass
    return None, best_weak, saw_invalid


def _pillow_exif_dates(stream: BinaryIO) -> tuple[Optional[DateResult], Optional[DateResult], bool]:
    saw_invalid = False
    strong_res: Optional[DateResult] = None
    weak_res: Optional[DateResult] = None
    try:
        stream.seek(0)
        with Image.open(stream) as img:
            exif = img.getexif()
            if exif:
                exif_ifd = exif.get_ifd(EXIF_IFD_POINTER)
                for container in (exif_ifd, exif):
                    for tag in (EXIF_TAG_DATETIME_ORIGINAL, EXIF_TAG_DATETIME_DIGITIZED):
                        if tag in container:
                            dt, bad = _parse_exif_datetime_raw(container[tag])
                            if dt:
                                strong_res = DateResult(dt, "exif", strong=True)
                                break
                            saw_invalid = saw_invalid or bad
                    if strong_res:
                        break
                if EXIF_TAG_DATETIME in exif:
                    dt, bad = _parse_exif_datetime_raw(exif[EXIF_TAG_DATETIME])
                    if dt:
                        weak_res = DateResult(dt, "exif_mod", strong=False)
                    else:
                        saw_invalid = saw_invalid or bad
    except Exception:
        pass
    return strong_res, weak_res, saw_invalid


def extract_photo_date_from_stream(
    stream: BinaryIO,
    ext: str = "",
) -> tuple[Optional[DateResult], Optional[DateResult], bool]:
    """Lee fechas de foto (strong, weak, vio_fecha_invalida) detectando formato por cabecera."""
    ext_low = ext.lower()
    best_weak: Optional[DateResult] = None
    saw_invalid = False

    def merge(res: tuple[Optional[DateResult], Optional[DateResult], bool]) -> Optional[DateResult]:
        nonlocal best_weak, saw_invalid
        s_res, w_res, bad = res
        saw_invalid = saw_invalid or bad
        if w_res and best_weak is None:
            best_weak = w_res
        return s_res

    try:
        stream.seek(0)
        head = stream.read(16)
        kind = _sniff_magic(head)
        stream.seek(0)
    except Exception:
        kind = "unknown"

    if kind == "tiff":
        s_res = merge(_parse_tiff_ifd_stream(stream, 0))
        if s_res:
            return s_res, best_weak, saw_invalid
    elif kind == "raf":
        s_res = merge(_extract_raf_exif(stream))
        if s_res:
            return s_res, best_weak, saw_invalid
    elif kind in ("jpeg", "png", "webp"):
        blob: Optional[bytes] = None
        try:
            if kind == "jpeg":
                blob = _jpeg_tiff_blob(stream)
            elif kind == "png":
                blob = _png_tiff_blob(stream)
            else:
                blob = _webp_tiff_blob(stream)
        except Exception:
            blob = None
        if blob:
            s_res = merge(_parse_tiff_ifd_stream(io.BytesIO(blob), 0))
            if s_res:
                return s_res, best_weak, saw_invalid
        s_res = merge(_pillow_exif_dates(stream))
        if s_res:
            return s_res, best_weak, saw_invalid
        if kind == "jpeg":
            s_res = merge(_scan_exif_in_jpeg_head(stream, 0))
            if s_res:
                return s_res, best_weak, saw_invalid
    elif kind == "bmff":
        is_cr3 = ext_low in RAW_ISOBMFF_EXTENSIONS or head[8:12] == b"crx "
        if is_cr3:
            s_res = merge(_extract_cr3_exif(stream))
            if s_res:
                return s_res, best_weak, saw_invalid
        s_res = merge(_pillow_exif_dates(stream))
        if s_res:
            return s_res, best_weak, saw_invalid
        s_res = merge(_scan_bmff_tiff_fallback(stream))
        if s_res:
            return s_res, best_weak, saw_invalid
        if is_cr3:
            vid = extract_video_date_from_stream(stream)
            if vid and best_weak is None:
                best_weak = DateResult(vid.dt, "exif_mod", strong=False)
    else:
        if ext_low in RAW_TIFF_EXTENSIONS:
            s_res = merge(_parse_tiff_ifd_stream(stream, 0))
            if s_res:
                return s_res, best_weak, saw_invalid
        elif ext_low in RAW_RAF_EXTENSIONS:
            s_res = merge(_extract_raf_exif(stream))
            if s_res:
                return s_res, best_weak, saw_invalid
        s_res = merge(_pillow_exif_dates(stream))
        if s_res:
            return s_res, best_weak, saw_invalid
        s_res = merge(_scan_exif_in_jpeg_head(stream, 0))
        if s_res:
            return s_res, best_weak, saw_invalid

    return None, best_weak, saw_invalid


# ---------------------------------------------------------------------------
# Escribir fecha en COPIAS sin fecha interna (V2.13)
# Solo JPEG (detectado por cabecera), sin recomprimir la imagen: se inserta o completa el
# segmento APP1/Exif. Nunca se llama sobre originales, solo sobre el .part de la copia.
# ---------------------------------------------------------------------------
EXIF_WRITABLE_SOURCES = {"takeout_json", "takeout_json_approx", "filename", "edited_original"}


def _jpeg_segments_end(data: bytes) -> list[tuple[int, int, int]]:
    """Segmentos (marker, inicio, fin) entre SOI y SOS de un JPEG."""
    segs: list[tuple[int, int, int]] = []
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            break
        marker = data[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        if marker in (0xD9, 0xDA):  # EOI / SOS: empieza la imagen
            break
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        if length < 2 or pos + 2 + length > len(data):
            break
        segs.append((marker, pos, pos + 2 + length))
        pos += 2 + length
    return segs


def _to_dms(value: float) -> tuple[float, float, float]:
    """Grados decimales (valor absoluto) a grados, minutos y segundos para el EXIF GPS."""
    value = abs(value)
    deg = int(value)
    minutes_full = (value - deg) * 60
    minutes = int(minutes_full)
    seconds = round((minutes_full - minutes) * 60, 4)
    if seconds >= 60:
        seconds -= 60
        minutes += 1
    if minutes >= 60:
        minutes -= 60
        deg += 1
    return float(deg), float(minutes), float(seconds)


def _from_dms(dms: object, ref: object) -> Optional[float]:
    try:
        deg, minutes, seconds = (float(x) for x in dms)  # type: ignore[union-attr]
    except Exception:
        return None
    value = deg + minutes / 60 + seconds / 3600
    if isinstance(ref, bytes):
        ref = ref.decode("ascii", errors="ignore")
    if str(ref).strip().upper() in ("S", "W"):
        value = -value
    return value


def read_jpeg_gps(data: bytes) -> tuple[Optional[float], Optional[float]]:
    """(latitud, longitud) del EXIF de un JPEG, o (None, None) si no tiene."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            gps = img.getexif().get_ifd(GPS_IFD_POINTER)
    except Exception:
        return None, None
    if not gps or GPS_TAG_LAT not in gps or GPS_TAG_LON not in gps:
        return None, None
    lat = _from_dms(gps.get(GPS_TAG_LAT), gps.get(GPS_TAG_LAT_REF, "N"))
    lon = _from_dms(gps.get(GPS_TAG_LON), gps.get(GPS_TAG_LON_REF, "E"))
    if lat is None or lon is None:
        return None, None
    return lat, lon


def embed_missing_metadata(
    path: Path,
    dt: Optional[datetime] = None,
    gps: Optional[tuple[float, float, Optional[float]]] = None,
) -> tuple[bool, bool, str]:
    """Completa en un JPEG la fecha y/o la ubicación que le falten (V2.13 / V2.18).

    - Fecha: DateTimeOriginal/CreateDate, solo si el archivo no tiene ninguna fecha interna.
    - GPS: latitud, longitud (y altitud si hay), solo si no tiene coordenadas propias.
      Nunca escribe la hora GPS (GPSDateStamp/GPSTimeStamp).

    Devuelve (fecha_escrita, gps_escrito, detalle). Lo que ya tenía el archivo no se toca,
    no se recomprime la imagen y, si algo no se puede verificar, el archivo queda como estaba.
    """
    with open(path, "rb") as fh:
        original = fh.read()
    if not original.startswith(b"\xff\xd8"):
        return False, False, "formato no soportado para escribir metadatos (solo JPEG)"

    reasons: list[str] = []
    want_date = dt is not None
    if want_date:
        strong, weak, _ = extract_photo_date_from_stream(io.BytesIO(original), ext=".jpg")
        if strong or weak:
            want_date = False
            reasons.append("ya tenía fecha interna")
    want_gps = gps is not None
    if want_gps:
        if read_jpeg_gps(original)[0] is not None:
            want_gps = False
            reasons.append("ya tenía GPS propio")
    if not want_date and not want_gps:
        return False, False, "; ".join(reasons) or "nada para escribir"

    segs = _jpeg_segments_end(original)
    old_exif = next(
        ((start, end) for marker, start, end in segs if marker == 0xE1 and original[start + 4 : start + 10] == b"Exif\x00\x00"),
        None,
    )
    exif = Image.Exif()
    if old_exif:
        try:
            exif.load(original[old_exif[0] + 4 : old_exif[1]])
        except Exception:
            return False, False, "EXIF existente ilegible: no se tocó"

    stamp = ""
    if want_date:
        assert dt is not None
        stamp = dt.strftime("%Y:%m:%d %H:%M:%S")
        exif_ifd = exif.get_ifd(EXIF_IFD_POINTER)
        exif_ifd[EXIF_TAG_DATETIME_ORIGINAL] = stamp
        exif_ifd[EXIF_TAG_DATETIME_DIGITIZED] = stamp
    if want_gps:
        assert gps is not None
        lat, lon, alt = gps
        gps_ifd = exif.get_ifd(GPS_IFD_POINTER)
        gps_ifd[GPS_TAG_VERSION] = b"\x02\x02\x00\x00"
        gps_ifd[GPS_TAG_LAT_REF] = "N" if lat >= 0 else "S"
        gps_ifd[GPS_TAG_LAT] = _to_dms(lat)
        gps_ifd[GPS_TAG_LON_REF] = "E" if lon >= 0 else "W"
        gps_ifd[GPS_TAG_LON] = _to_dms(lon)
        if alt is not None:
            gps_ifd[GPS_TAG_ALT_REF] = b"\x00" if alt >= 0 else b"\x01"
            gps_ifd[GPS_TAG_ALT] = round(abs(alt), 2)
    try:
        payload = exif.tobytes()
    except Exception:
        return False, False, "no se pudo armar el EXIF"
    if not payload.startswith(b"Exif\x00\x00"):
        payload = b"Exif\x00\x00" + payload
    if len(payload) + 2 > 0xFFFF:
        return False, False, "EXIF demasiado grande"
    segment = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload

    if old_exif:
        new_data = original[: old_exif[0]] + segment + original[old_exif[1] :]
    else:
        insert_at = 2
        if segs and segs[0][0] == 0xE0:  # después del APP0 (JFIF) si lo hay
            insert_at = segs[0][2]
        new_data = original[:insert_at] + segment + original[insert_at:]

    # Verificar releyendo lo escrito antes de reemplazar el archivo
    if want_date:
        assert dt is not None
        check, _, _ = extract_photo_date_from_stream(io.BytesIO(new_data), ext=".jpg")
        if not check or check.dt != dt.replace(microsecond=0):
            return False, False, "no se pudo verificar la fecha escrita: no se tocó"
    if want_gps:
        assert gps is not None
        got_lat, got_lon = read_jpeg_gps(new_data)
        if got_lat is None or got_lon is None or abs(got_lat - gps[0]) > 1e-4 or abs(got_lon - gps[1]) > 1e-4:
            return False, False, "no se pudo verificar la ubicación escrita: no se tocó"
    try:
        with open(path, "wb") as fh:
            fh.write(new_data)
    except BaseException:
        with open(path, "wb") as fh:
            fh.write(original)
        raise

    done: list[str] = []
    if want_date:
        done.append(f"fecha {stamp} escrita en el EXIF de la copia")
    if want_gps:
        assert gps is not None
        done.append(f"ubicación {gps[0]:.5f}, {gps[1]:.5f} del JSON escrita en el EXIF de la copia")
    return want_date, want_gps, "; ".join(done + reasons)


def embed_capture_date_if_missing(path: Path, dt: datetime) -> tuple[bool, str]:
    """Escribe DateTimeOriginal/CreateDate en un JPEG que no tiene fecha interna (V2.13).

    Devuelve (escrito, motivo). Si algo sale mal deja el archivo exactamente como estaba.
    """
    wrote, _, why = embed_missing_metadata(path, dt=dt)
    return wrote, why


def extract_exif_from_image_stream(stream: BinaryIO, ext: str = "") -> Optional[datetime]:
    """Wrapper compatible: devuelve la mejor fecha EXIF (strong o weak)."""
    strong, weak, _ = extract_photo_date_from_stream(stream, ext=ext)
    if strong:
        return strong.dt
    return weak.dt if weak else None


def _moov_date(
    data: bytes,
    utc_offset_hours: Optional[float] = None,
    tz: Optional[tzinfo] = None,
) -> Optional[DateResult]:
    # iPhone / Apple QuickTime: guarda hora local de captura como texto ISO.
    index = data.find(APPLE_CREATION_KEY)
    if index >= 0:
        match = ISO_BYTES_RE.search(data, index + len(APPLE_CREATION_KEY), index + 4096)
        if match:
            try:
                dt = datetime(*(int(part) for part in match.groups()))
                if is_valid_media_datetime(dt):
                    return DateResult(dt, "video_apple", strong=True)
            except ValueError:
                pass

    # Genérico: átomo mvhd en UTC (segundos desde 1904-01-01).
    pos = 0
    while pos + 8 <= len(data):
        box_size = int.from_bytes(data[pos : pos + 4], "big")
        box_type = data[pos + 4 : pos + 8]
        header = 8
        if box_size == 1:
            if pos + 16 > len(data):
                break
            box_size = int.from_bytes(data[pos + 8 : pos + 16], "big")
            header = 16
        elif box_size == 0:
            box_size = len(data) - pos
        if box_size < header or pos + box_size > len(data):
            break

        if box_type == b"mvhd":
            base = pos + header
            if base >= len(data):
                break
            version = data[base]
            if version == 0 and base + 8 <= len(data):
                mac_seconds = int.from_bytes(data[base + 4 : base + 8], "big")
            elif version == 1 and base + 12 <= len(data):
                mac_seconds = int.from_bytes(data[base + 4 : base + 12], "big")
            else:
                return None

            if mac_seconds > MAC_EPOCH_OFFSET:
                try:
                    local = utc_to_local(QT_EPOCH + timedelta(seconds=mac_seconds), utc_offset_hours, tz)
                    if is_valid_media_datetime(local):
                        return DateResult(local, "video_meta", strong=False)
                except (OverflowError, OSError, ValueError):
                    return None
            return None
        pos += box_size
    return None


def extract_video_date_from_stream(
    stream: BinaryIO,
    utc_offset_hours: Optional[float] = None,
    tz: Optional[tzinfo] = None,
) -> Optional[DateResult]:
    """Recorre las cajas de nivel superior de MP4/MOV/3GP hasta 'moov' sin leer 'mdat'."""
    try:
        stream.seek(0, os.SEEK_END)
        file_size = stream.tell()
        pos = 0
        for _ in range(10000):
            if pos + 8 > file_size:
                return None
            stream.seek(pos)
            header = stream.read(8)
            if len(header) < 8:
                return None
            box_size = int.from_bytes(header[:4], "big")
            box_type = header[4:8]
            header_len = 8
            if box_size == 1:
                extra = stream.read(8)
                if len(extra) < 8:
                    return None
                box_size = int.from_bytes(extra, "big")
                header_len = 16
            elif box_size == 0:
                box_size = file_size - pos
            if box_size < header_len or pos + box_size > file_size:
                return None
            if box_type == b"moov":
                payload = box_size - header_len
                if payload > MAX_MOOV_BYTES:
                    return None
                return _moov_date(stream.read(payload), utc_offset_hours, tz)
            pos += box_size
    except (OSError, ValueError, OverflowError):
        return None
    return None


def extract_mp4_creation_date(stream: BinaryIO) -> Optional[datetime]:
    """Wrapper compatible: devuelve la fecha detectada de un video ISO-BMFF."""
    res = extract_video_date_from_stream(stream)
    return res.dt if res else None


def parse_takeout_json_bytes(json_bytes: bytes) -> Optional[tuple[str, Optional[int]]]:
    """Lee title y photoTakenTime.timestamp de un JSON de Google Takeout (ignora creationTime)."""
    meta = parse_takeout_json_meta(json_bytes)
    return (meta[0], meta[1]) if meta else None


def _geo_from_json(data: dict) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """(latitud, longitud, altitud) de geoData (o geoDataExif).

    Google usa 0.0/0.0 cuando no hay ubicación. La altitud 0.0 se toma como "sin dato".
    """
    for key in ("geoData", "geoDataExif"):
        geo = data.get(key)
        if not isinstance(geo, dict):
            continue
        try:
            lat = float(geo.get("latitude", 0.0))
            lon = float(geo.get("longitude", 0.0))
        except (TypeError, ValueError):
            continue
        if (lat, lon) == (0.0, 0.0) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        alt: Optional[float]
        try:
            alt = float(geo.get("altitude", 0.0) or 0.0)
        except (TypeError, ValueError):
            alt = 0.0
        if alt == 0.0 or not (-1000 <= alt <= 20000):
            alt = None
        return lat, lon, alt
    return None, None, None


def parse_takeout_json_meta(
    json_bytes: bytes,
) -> Optional[tuple[str, Optional[int], Optional[float], Optional[float], Optional[float]]]:
    """(title, photoTakenTime.timestamp, latitud, longitud, altitud) de un JSON de Google Takeout."""
    try:
        data = json.loads(json_bytes.decode("utf-8-sig", errors="ignore"))
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("photoTakenTime"), dict):
        return None
    title = data["title"] if isinstance(data.get("title"), str) else ""
    taken_raw = data["photoTakenTime"].get("timestamp")
    taken_ts: Optional[int]
    try:
        taken_ts = int(str(taken_raw))
    except (TypeError, ValueError):
        taken_ts = None
    lat, lon, alt = _geo_from_json(data)
    return title, taken_ts, lat, lon, alt


def extract_date_from_takeout_json(
    json_bytes: bytes,
    utc_offset_hours: Optional[float] = None,
) -> Optional[datetime]:
    """Lee únicamente photoTakenTime de un JSON de Google Takeout."""
    parsed = parse_takeout_json_bytes(json_bytes)
    if not parsed or parsed[1] is None:
        return None
    return unix_to_local(parsed[1], utc_offset_hours)


def takeout_tail(parts: tuple[str, ...]) -> tuple[str, ...]:
    """Recorta hasta la última carpeta tipo 'Takeout', 'Takeout 2', 'takeout-2026...'."""
    last = -1
    for idx, part in enumerate(parts):
        if TAKEOUT_ROOT_RE.match(part):
            last = idx
    return parts[last + 1 :] if last >= 0 else parts


def logical_folder(rel_parent_parts: tuple[str, ...]) -> str:
    return "/".join(norm_text(part) for part in takeout_tail(rel_parent_parts))


def parse_sidecar_name(filename: str) -> Optional[tuple[str, int]]:
    """'IMG_1.jpg.supplemental-metadata(1).json' -> ('IMG_1.jpg', 1)."""
    if not filename.lower().endswith(".json"):
        return None
    base = filename[:-5]
    number = 0
    match = re.search(r"\((\d+)\)$", base)
    if match:
        number = int(match.group(1))
        base = base[: match.start()]
    low = base.lower()
    for length in range(len(SIDECAR_SUFFIX), 0, -1):
        if low.endswith(SIDECAR_SUFFIX[:length]):
            base = base[:-length]
            break
    return base, number


def candidate_keys(name: str) -> tuple[list[tuple[str, int]], str, int]:
    """Posibles (nombre, numero) del JSON de un archivo, de más a menos exacto."""
    stem, ext = os.path.splitext(name)
    keys: list[tuple[str, int]] = [(name, 0)]
    number = 0
    base_stem = stem

    match = DUP_RE.match(stem)
    if match:
        base_stem, number = match.group(1), int(match.group(2))
        keys.append((base_stem + ext, number))

    original = EDITED_RE.sub("", base_stem)
    if original != base_stem:
        keys.append((original + ext, number))
        if number:
            keys.append((original + ext, 0))
        base_stem = original
    elif not number:
        # Caso '-edited(1)' invertido
        original_plain = EDITED_RE.sub("", stem)
        if original_plain != stem:
            keys.append((original_plain + ext, 0))
            base_stem = original_plain

    return keys, base_stem, number


def edited_original_name(filename: str) -> Optional[str]:
    """V2.15: 'IMG_1-edited.jpg' -> 'IMG_1.jpg'; 'IMG_1-edited(1).jpg' -> 'IMG_1(1).jpg'.

    Devuelve None si el nombre no es el de una versión editada por Google Fotos.
    """
    stem, ext = os.path.splitext(filename)
    original = EDITED_RE.sub("", stem)
    if original != stem and original:
        return original + ext
    match = DUP_RE.match(stem)
    if match:
        base, number = match.group(1), match.group(2)
        original = EDITED_RE.sub("", base)
        if original != base and original:
            return f"{original}({number}){ext}"
    return None


class SidecarIndex:
    """Índice global de metadatos JSON entre carpetas y partes de Google Takeout."""

    def __init__(self) -> None:
        self.by_name: dict[tuple[str, str, int], list[Sidecar]] = defaultdict(list)
        self.by_stem: dict[tuple[str, str, int], list[Sidecar]] = defaultdict(list)
        self.long_names: dict[str, list[tuple[str, Sidecar]]] = defaultdict(list)
        self.all: list[Sidecar] = []
        self.used: set[str] = set()

    def add(self, sidecar: Sidecar) -> None:
        parsed = parse_sidecar_name(sidecar.filename)
        if not parsed:
            return
        base, number = parsed
        folder = logical_folder(sidecar.rel_parent_parts)
        self.all.append(sidecar)
        self.by_name[(folder, norm_text(base), number)].append(sidecar)
        self.by_stem[(folder, norm_text(os.path.splitext(base)[0]), number)].append(sidecar)
        if len(base) >= LONG_NAME_THRESHOLD:
            self.long_names[folder].append((norm_text(base), sidecar))

    def _choose(self, options: Optional[list[Sidecar]], container_parent: str) -> Optional[Sidecar]:
        if not options:
            return None
        chosen = next((s for s in options if s.container_parent == container_parent), options[0])
        self.used.add(chosen.sidecar_id)
        return chosen

    def find(
        self,
        filename: str,
        rel_parent_parts: tuple[str, ...],
        container_parent: str = "",
    ) -> tuple[Optional[Sidecar], str]:
        """Devuelve (Sidecar o None, 'exacto' | 'aproximado' | '')."""
        folder = logical_folder(rel_parent_parts)
        keys, base_stem, number = candidate_keys(filename)

        for key_name, key_number in keys:
            hit = self._choose(self.by_name.get((folder, norm_text(key_name), key_number)), container_parent)
            if hit:
                return hit, "exacto"

        hit = self._choose(self.by_stem.get((folder, norm_text(base_stem), number)), container_parent)
        if hit:
            return hit, "aproximado"

        if len(filename) >= LONG_NAME_THRESHOLD:
            lowname = norm_text(filename)
            lowstem = norm_text(base_stem)
            matches: list[Sidecar] = []
            for base, sidecar in self.long_names.get(folder, ()):
                if lowname.startswith(base):
                    matches.append(sidecar)
                elif len(lowstem) >= 30 and sidecar.title and norm_text(sidecar.title).startswith(lowstem):
                    matches.append(sidecar)
            if len(matches) == 1:
                self.used.add(matches[0].sidecar_id)
                return matches[0], "aproximado"

        return None, ""

    def unused_media_sidecars(self) -> list[Sidecar]:
        orphans: list[Sidecar] = []
        for sidecar in self.all:
            if sidecar.sidecar_id in self.used:
                continue
            if sidecar.title and media_ext(sidecar.title) not in MEDIA_EXTENSIONS:
                continue
            orphans.append(sidecar)
        return orphans


def find_matching_takeout_json_name(filename: str, sibling_names: set[str]) -> Optional[str]:
    """Emparejamiento local simple dentro de una misma carpeta."""
    idx = SidecarIndex()
    for sib in sorted(sibling_names):
        if sib.lower().endswith(".json"):
            idx.add(
                Sidecar(
                    sidecar_id=sib,
                    display_path=sib,
                    container_parent="",
                    filename=sib,
                    rel_parent_parts=(),
                    title="",
                    taken_ts=None,
                )
            )
    hit, _ = idx.find(filename, (), "")
    return hit.filename if hit else None


def extract_date_from_filename(filename: str) -> Optional[datetime]:
    """Extrae fecha (y hora si está presente) codificada en el nombre del archivo."""
    for pattern in FILENAME_DATE_PATTERNS:
        m = pattern.search(filename)
        if not m:
            continue
        groups = [int(g) for g in m.groups()]
        try:
            if len(groups) == 6:
                dt = datetime(groups[0], groups[1], groups[2], groups[3], groups[4], groups[5])
            else:
                dt = datetime(groups[0], groups[1], groups[2])
            if is_valid_media_datetime(dt):
                return dt
        except ValueError:
            continue
    return None


def resolve_file_date(
    filename: str,
    kind: str,
    open_stream: Callable[[], BinaryIO],
    sidecar: Optional[Sidecar] = None,
    sidecar_how: str = "",
    fs_timestamp: Optional[float] = None,
    prefer_json_over_exif: bool = False,
    use_filename_date: bool = True,
    use_fs_fallback: bool = False,
    utc_offset_hours: Optional[float] = None,
    time_zone: Optional[str] = None,
    use_geo_timezone: bool = True,
) -> DateResult:
    """Resuelve la fecha de captura siguiendo la jerarquía de confiabilidad."""
    if kind == "otro":
        return DateResult(None, "other", strong=False)

    notes: list[str] = []
    geo_note = ""
    # Zona para convertir las fechas que vienen en UTC (JSON y mvhd); ver bloque "Zonas horarias".
    base_tz = get_zone(time_zone)
    geo_zone = (
        zone_name_for_coords(sidecar.lat, sidecar.lon) if (use_geo_timezone and sidecar is not None) else None
    )
    geo_tz = get_zone(geo_zone)
    eff_tz = geo_tz or base_tz

    from_json: Optional[DateResult] = None
    if sidecar is not None and sidecar.taken_ts is not None:
        local = unix_to_local(sidecar.taken_ts, utc_offset_hours, eff_tz)
        if local:
            src_code = "takeout_json" if sidecar_how != "aproximado" else "takeout_json_approx"
            from_json = DateResult(local, src_code, strong=True)
            if geo_tz is not None:
                without_geo = unix_to_local(sidecar.taken_ts, utc_offset_hours, base_tz)
                if without_geo and without_geo.date() != local.date():
                    geo_note = (
                        f"hora local del lugar ({geo_zone}): {local:%Y-%m-%d %H:%M}; "
                        f"con la zona de la PC hubiera sido {without_geo:%Y-%m-%d %H:%M}"
                    )
        else:
            notes.append("JSON con fecha inválida (ignorada)")

    ext = media_ext(filename)
    candidates: list[DateResult] = []

    if kind == "foto":
        with open_stream() as stream:
            emb_strong, emb_weak, saw_invalid = extract_photo_date_from_stream(stream, ext=ext)
        if saw_invalid and not emb_strong:
            notes.append("EXIF con fecha inválida (ignorada)")
        if emb_strong and from_json and emb_strong.dt and from_json.dt:
            if abs(emb_strong.dt - from_json.dt) > timedelta(days=2):
                used_label = "JSON" if prefer_json_over_exif else "EXIF"
                notes.append(
                    f"EXIF ({emb_strong.dt:%Y-%m-%d}) y JSON ({from_json.dt:%Y-%m-%d}) difieren; se usó {used_label}"
                )
        if prefer_json_over_exif:
            if from_json:
                candidates.append(from_json)
            if emb_strong:
                candidates.append(emb_strong)
        else:
            if emb_strong:
                candidates.append(emb_strong)
            if from_json:
                candidates.append(from_json)
        if emb_weak:
            candidates.append(emb_weak)

    elif kind == "video":
        vid_res: Optional[DateResult] = None
        if ext in VIDEO_PARSE_EXTENSIONS:
            with open_stream() as stream:
                vid_res = extract_video_date_from_stream(stream, utc_offset_hours=utc_offset_hours, tz=eff_tz)
        vid_strong = vid_res if (vid_res and vid_res.strong) else None
        vid_weak = vid_res if (vid_res and not vid_res.strong) else None
        if vid_strong and from_json and vid_strong.dt and from_json.dt:
            if abs(vid_strong.dt - from_json.dt) > timedelta(days=2):
                used_label = "JSON" if prefer_json_over_exif else "Apple QuickTime"
                notes.append(
                    f"Video ({vid_strong.dt:%Y-%m-%d}) y JSON ({from_json.dt:%Y-%m-%d}) difieren; se usó {used_label}"
                )
        if prefer_json_over_exif:
            if from_json:
                candidates.append(from_json)
            if vid_strong:
                candidates.append(vid_strong)
        else:
            if vid_strong:
                candidates.append(vid_strong)
            if from_json:
                candidates.append(from_json)
        if vid_weak:
            candidates.append(vid_weak)

    if use_filename_date:
        by_name = extract_date_from_filename(filename)
        if by_name:
            candidates.append(DateResult(by_name, "filename", strong=False))

    if candidates:
        chosen = candidates[0]
        if geo_note and chosen.source.startswith("takeout_json"):
            notes.append(geo_note)
        note_str = "; ".join(notes)
        return DateResult(chosen.dt, chosen.source, strong=chosen.strong, note=note_str)

    if use_fs_fallback and fs_timestamp is not None:
        try:
            dt = datetime.fromtimestamp(fs_timestamp)
            if is_valid_media_datetime(dt):
                return DateResult(dt, "fs_mtime", strong=False, note="; ".join(notes))
        except (OSError, OverflowError, ValueError):
            pass

    return DateResult(None, "none", strong=False, note="; ".join(notes))


def detect_file_date(
    filename: str,
    open_stream: Callable[[], BinaryIO],
    json_bytes: Optional[bytes] = None,
    fs_timestamp: Optional[float] = None,
    prefer_json_over_exif: bool = False,
    use_filename_date: bool = True,
    use_fs_fallback: bool = False,
    utc_offset_hours: Optional[float] = None,
    time_zone: Optional[str] = None,
    use_geo_timezone: bool = True,
) -> DateResult:
    """Wrapper compatible para detección individual cuando se pasa json_bytes directamente."""
    ext = media_ext(filename)
    if ext in IMAGE_EXTENSIONS:
        kind = "foto"
    elif ext in VIDEO_EXTENSIONS:
        kind = "video"
    else:
        kind = "otro"

    sidecar: Optional[Sidecar] = None
    if json_bytes:
        parsed = parse_takeout_json_meta(json_bytes)
        if parsed:
            sidecar = Sidecar(
                sidecar_id=f"{filename}.json",
                display_path=f"{filename}.json",
                container_parent="",
                filename=f"{filename}.json",
                rel_parent_parts=(),
                title=parsed[0],
                taken_ts=parsed[1],
                lat=parsed[2],
                lon=parsed[3],
                alt=parsed[4],
            )

    return resolve_file_date(
        filename=filename,
        kind=kind,
        open_stream=open_stream,
        sidecar=sidecar,
        sidecar_how="exacto",
        fs_timestamp=fs_timestamp,
        prefer_json_over_exif=prefer_json_over_exif,
        use_filename_date=use_filename_date,
        use_fs_fallback=use_fs_fallback,
        utc_offset_hours=utc_offset_hours,
        time_zone=time_zone,
        use_geo_timezone=use_geo_timezone,
    )
