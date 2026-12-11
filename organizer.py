"""Motor recursivo, reanudable y seguro para organizar Google Takeout por fecha.

Versión actual registrada en version.py — Creado por Claude.
"""

from __future__ import annotations

import argparse
import csv
import errno
import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import time
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Callable, Optional

if __name__ == "__main__" and not {"-h", "--help", "--version"} & set(sys.argv[1:]):
    # V2.20: en consola también se instala solo lo que falte, antes de importar metadata (Pillow).
    import deps

    if not deps.ensure_dependencies(gui=False):
        raise SystemExit(1)

from metadata import (
    IMAGE_EXTENSIONS,
    SOURCE_LABELS,
    VIDEO_EXTENSIONS,
    DateResult,
    Sidecar,
    SidecarIndex,
    edited_original_name,
    logical_folder,
    media_ext,
    norm_text,
    EXIF_WRITABLE_SOURCES,
    embed_missing_metadata,
    geo_timezone_available,
    get_zone,
    parse_takeout_json_meta,
    resolve_file_date,
    takeout_tail,
)
from version import APP_SIGNATURE, APP_VERSION

ARCHIVE_EXTENSIONS = {".zip", ".tar", ".tgz", ".gz"}

FOLDER_FORMATS: dict[str, str] = {
    "AAAA / AAAA-MM-DD (ej: 2023/2023-05-14)": "%Y/%Y-%m-%d",
    "AAAA-MM-DD (ej: 2023-05-14)": "%Y-%m-%d",
    "AAAA / MM (ej: 2023/05)": "%Y/%m",
    "AAAA / AAAA-MM (ej: 2023/2023-05)": "%Y/%Y-%m",
    "AAAA (ej: 2023)": "%Y",
}

COPY_CHUNK_SIZE = 1024 * 1024  # 1 MB
MAX_SIDECAR_BYTES = 2 * 1024 * 1024
MIN_FREE_BYTES = 64 * 1024 * 1024
MAX_CONSECUTIVE_ERRORS = 25

SIN_FECHA_DIR = "_SIN_FECHA"
OTROS_DIR = "_OTROS"
TMP_DIR = "_tmp_copias"
STATE_FILE = "_estado_takeout.jsonl"

JUNK_NAMES = {".ds_store", "thumbs.db", "desktop.ini", ".picasa.ini"}
JUNK_DIRS = {"__macosx"}

CSV_FIELDS = (
    "accion",
    "origen",
    "destino",
    "fecha",
    "fuente_fecha",
    "tamano_bytes",
    "sha256",
    "detalle",
)


# V2.22: conciliación origen ↔ resultado. Cada archivo del origen (los sueltos y cada archivo
# DENTRO de un .zip/.tar/.tgz) termina en UNA sola de estas categorías, en este orden.
RECON_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("copiado_media", "Fotos/videos copiados"),
    ("copiado_otro", "Otros archivos copiados (_OTROS)"),
    ("ya_copiado", "Ya copiados en corridas anteriores"),
    ("duplicado", "Duplicados exactos omitidos"),
    ("json_usado", "JSON de Google usados (fecha/ubicación)"),
    ("json_sin_media", "JSON de Google sin foto/video asociado"),
    ("json_otro", "Otros JSON (álbumes, metadatos sin fecha)"),
    ("ignorado", "Ignorados (ver detalle por extensión)"),
    ("error", "Errores"),
    ("sin_procesar", "Sin procesar (la corrida se cortó antes)"),
)
RECON_LABELS = dict(RECON_CATEGORIES)
RECON_PENDING = "pendiente"


@dataclass
class Reconciliation:
    """V2.22: cuadre del origen contra lo que hizo la app, archivo por archivo."""

    # Nivel 1, lo mismo que muestra Propiedades de Windows sobre la carpeta origen
    physical_files: int = 0
    physical_bytes: int = 0
    containers: int = 0  # .zip/.tar/.tgz encontrados (Windows los cuenta como 1 archivo cada uno)
    containers_bytes: int = 0
    containers_unreadable: int = 0
    container_members: int = 0  # archivos dentro de los comprimidos que se pudieron leer
    container_members_bytes: int = 0
    unreadable_folders: int = 0
    # Nivel 2: entradas analizadas = sueltos + contenido de comprimidos (+ comprimidos ilegibles)
    expected_entries: int = 0
    expected_bytes: int = 0
    by_category: dict[str, list[int]] = field(default_factory=dict)  # clave -> [archivos, bytes]
    no_date_files: int = 0
    no_date_bytes: int = 0
    ignored_by_ext: dict[str, list[object]] = field(default_factory=dict)  # ext -> [n, bytes, Counter]
    unclassified: list[tuple[str, int]] = field(default_factory=list)
    csv_path: Optional[Path] = None

    @property
    def total_files(self) -> int:
        return sum(v[0] for v in self.by_category.values()) + len(self.unclassified)

    @property
    def total_bytes(self) -> int:
        return sum(v[1] for v in self.by_category.values()) + sum(sz for _, sz in self.unclassified)

    @property
    def diff_files(self) -> int:
        return self.expected_entries - sum(v[0] for v in self.by_category.values())

    @property
    def diff_bytes(self) -> int:
        return self.expected_bytes - sum(v[1] for v in self.by_category.values())

    @property
    def balanced(self) -> bool:
        return self.diff_files == 0 and self.diff_bytes == 0 and not self.unclassified

    def count(self, key: str) -> int:
        return self.by_category.get(key, [0, 0])[0]

    def size(self, key: str) -> int:
        return self.by_category.get(key, [0, 0])[1]


class AbortRun(Exception):
    """Corta la corrida de forma ordenada (disco lleno, cancelación o desconexión)."""


class ResumeOptionsChanged(ValueError):
    """V2.15: se quiso reanudar sobre un destino con otras opciones y no se confirmó el cambio."""

    def __init__(self, changes: list[str]) -> None:
        self.changes = changes
        super().__init__(
            "El destino ya tiene una copia empezada con otras opciones:\n- "
            + "\n- ".join(changes)
            + "\nNo se tocó nada. Confirmá el cambio para seguir."
        )


# V2.15: opciones que cambian dónde o cómo queda cada copia. Se guardan en el estado del
# destino para avisar si se reanuda con otras. Las de simulación y verificación no cuentan.
RESUME_OPTION_LABELS: dict[str, str] = {
    "folder_format": "Formato de carpetas",
    "skip_takeout_json": "Omitir los .json de Google",
    "scan_archives": "Abrir archivos comprimidos internos",
    "prefer_json_over_exif": "Preferir la fecha del JSON sobre el EXIF",
    "use_filename_date": "Usar la fecha del nombre del archivo",
    "use_fs_fallback": "Usar la fecha de modificación en disco si falta otra",
    "skip_duplicates": "Omitir duplicados exactos",
    "apply_detected_mtime": "Ajustar las fechas de la copia a la de captura",
    "include_other_files": "Copiar también otros archivos",
    "utc_offset_hours": "Diferencia horaria fija (UTC)",
    "time_zone": "Zona horaria",
    "use_geo_timezone": "Hora local según la ubicación",
    "write_missing_exif_date": "Escribir la fecha en el EXIF de las copias",
    "write_missing_exif_gps": "Escribir la ubicación del JSON en el EXIF de las copias",
    "unknown_folder_name": "Carpeta para archivos sin fecha",
    "other_folder_name": "Carpeta para otros archivos",
}


def resume_options_of(config: "OrganizerConfig") -> dict[str, object]:
    return {name: getattr(config, name) for name in RESUME_OPTION_LABELS}


def _fmt_option_value(value: object) -> str:
    if value is True:
        return "sí"
    if value is False:
        return "no"
    if value is None or value == "":
        return "(sin definir)"
    return str(value)


def _read_saved_options(dest: Path) -> Optional[dict[str, object]]:
    """Últimas opciones guardadas en el estado del destino, o None si no hay."""
    long_state = _win_long_path(dest / STATE_FILE)
    if not long_state.is_file():
        return None
    saved: Optional[dict[str, object]] = None
    try:
        with open(long_state, "r", encoding="utf-8") as handle:
            for line in handle:
                if '"opciones"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if isinstance(rec, dict) and isinstance(rec.get("opciones"), dict):
                    saved = rec["opciones"]
    except OSError:
        return None
    return saved


def check_resume_options(config: "OrganizerConfig") -> list[str]:
    """V2.15: compara las opciones actuales con las guardadas en el destino.

    Devuelve una línea legible por cada opción que cambió (lista vacía si no hay copia
    previa, si el estado es de una versión que no guardaba opciones o si nada cambió).
    Solo lee: no crea ni modifica nada.
    """
    saved = _read_saved_options(config.dest_path.expanduser().resolve())
    if not saved:
        return []
    changes: list[str] = []
    for name, value in resume_options_of(config).items():
        if name not in saved:
            continue
        before = saved[name]
        if isinstance(value, float) or isinstance(before, float):
            try:
                if before is not None and value is not None and float(before) == float(value):
                    continue
            except (TypeError, ValueError):
                pass
        if before == value:
            continue
        changes.append(
            f"{RESUME_OPTION_LABELS[name]}: antes {_fmt_option_value(before)}, ahora {_fmt_option_value(value)}"
        )
    return changes


# V2.21: archivo de estado visible en la raíz del destino. Empieza con "!" para que el
# Explorador de Windows lo muestre primero entre los archivos, y el nombre ya dice cómo quedó
# sin tener que abrirlo. El JSON tiene lo mismo para que lo lea la próxima corrida.
RUN_STATUS_JSON = "_estado_ordenamiento.json"
RUN_STATUS_TXT = {
    "sin_terminar": "!ORDENAMIENTO_SIN_TERMINAR.txt",
    "completo": "!ORDENAMIENTO_COMPLETO.txt",
    "completo_con_errores": "!ORDENAMIENTO_COMPLETO_CON_ERRORES.txt",
}
RUN_STATE_TITLES = {
    "en_curso": "EN CURSO (o cortado de golpe)",
    "cancelado": "SIN TERMINAR: cancelado por el usuario",
    "detenido": "SIN TERMINAR: se detuvo por un problema",
    "completo": "COMPLETO",
    "completo_con_errores": "COMPLETO, CON ERRORES",
}
FINISHED_STATES = ("completo", "completo_con_errores")
RUN_HISTORY_MAX = 30

# V2.21: carpeta donde se mueve un ordenamiento anterior al empezar de cero con otras opciones
ARCHIVE_PREFIX = "_Ordenamiento_anterior_"
ARCHIVE_README = "LEEME - QUE ES ESTA CARPETA.txt"
_NEVER_ARCHIVE = {"system volume information", "$recycle.bin", "recycler", ".trashes", ".spotlight-v100", ".fseventsd"}


def _status_txt_name(state: str) -> str:
    if state in FINISHED_STATES:
        return RUN_STATUS_TXT[state]
    return RUN_STATUS_TXT["sin_terminar"]


def read_run_status(dest: Path) -> Optional[dict[str, object]]:
    """V2.21: estado de la última corrida en este destino (None si no hay o está ilegible)."""
    try:
        with open(_win_long_path(Path(dest) / RUN_STATUS_JSON), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(_win_long_path(tmp), "w", encoding=encoding, newline="\r\n" if os.name == "nt" else None) as f:
        f.write(text)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    os.replace(_win_long_path(tmp), _win_long_path(path))


class ArchiveError(OSError):
    """V2.21: no se pudo mover el ordenamiento anterior. Se intentó dejar todo como estaba."""


def archive_previous_run(
    dest: Path,
    source: Optional[Path] = None,
    changes: Optional[list[str]] = None,
    now: Optional[datetime] = None,
) -> Optional[Path]:
    """V2.21: mueve todo lo que hay en el destino a una subcarpeta "_Ordenamiento_anterior_...".

    Se MUEVE (no se copia): es el mismo disco, así que es instantáneo y no duplica GB.
    No mueve: carpetas de ordenamientos anteriores ya archivados, carpetas del sistema
    (Papelera, System Volume Information) ni la carpeta que contiene el origen si el origen
    está dentro del destino (los originales nunca se tocan).
    Si algo falla a mitad de camino, devuelve a su lugar lo ya movido y lanza ArchiveError,
    así el destino queda como estaba (con su estado) y no se pierde nada.
    Devuelve la carpeta creada, o None si no había nada para mover.
    """
    dest = Path(dest).expanduser().resolve()
    source_res = Path(source).expanduser().resolve() if source else None
    now = now or datetime.now()
    prev = read_run_status(dest)
    finished = bool(prev and prev.get("estado") in FINISHED_STATES)
    tag = "COMPLETO" if finished else "INCOMPLETO"

    names: list[str] = []
    kept_for_source: list[str] = []
    for entry in sorted(os.listdir(_win_long_path(dest))):
        if entry.startswith(ARCHIVE_PREFIX) or entry.lower() in _NEVER_ARCHIVE or entry.startswith("$"):
            continue
        if source_res is not None and (dest / entry == source_res or _is_relative_to(source_res, dest / entry)):
            kept_for_source.append(entry)
            continue
        names.append(entry)
    if not names:
        return None

    base = f"{ARCHIVE_PREFIX}{tag}_{now.strftime('%Y-%m-%d_%H%M')}"
    archive = dest / base
    n = 2
    while _win_long_path(archive).exists():
        archive = dest / f"{base}_{n}"
        n += 1
    _win_long_path(archive).mkdir()

    started = prev.get("inicio") if prev else None
    lines = [
        f"ORDENAMIENTO ANTERIOR {'(TERMINADO)' if finished else '(SIN TERMINAR)'}",
        "=" * 60,
        "",
        "Esta carpeta tiene un ordenamiento viejo de este mismo destino.",
        f"Se movió acá el {now.strftime('%d/%m/%Y a las %H:%M')} porque se empezó un ordenamiento",
        "NUEVO desde cero con opciones distintas, para no mezclar dos formatos de carpetas.",
        "",
    ]
    if finished:
        lines.append("Ese ordenamiento había terminado completo, pero con otras opciones.")
    elif prev:
        lines.append(
            "Ese ordenamiento NO había terminado (quedó "
            + RUN_STATE_TITLES.get(str(prev.get("estado")), str(prev.get("estado"))).lower()
            + "). Puede faltarle una parte de las fotos y videos."
        )
    else:
        lines.append(
            "No se sabe si ese ordenamiento había terminado (es de una versión de la app anterior a"
        )
        lines.append("V2.21, que no lo anotaba). Tomalo como incompleto.")
    if started:
        lines.append(f"Había empezado: {started}")
    if changes:
        lines += ["", "Qué opciones cambiaron:"] + [f"  - {c}" for c in changes]
    lines += [
        "",
        "Tus fotos y videos originales NO se tocaron: esto son copias.",
        "",
        "¿Qué hago con esta carpeta?",
        "  Cuando el ordenamiento nuevo termine y en la carpeta de arriba aparezca",
        f"  '{RUN_STATUS_TXT['completo']}', ya podés borrarla para recuperar espacio.",
        "  Mientras tanto no la muevas ni la uses como origen.",
        "",
        f"Carpetas y archivos movidos acá ({len(names)}):",
    ] + [f"  {name}" for name in names]
    if kept_for_source:
        lines += ["", "No se movió (contiene el origen):"] + [f"  {name}" for name in kept_for_source]
    lines += ["", f"— {APP_SIGNATURE}"]
    try:
        _atomic_write_text(archive / ARCHIVE_README, "\n".join(lines) + "\n")
    except OSError as exc:
        shutil.rmtree(_win_long_path(archive), ignore_errors=True)
        raise ArchiveError(f"No se pudo crear la carpeta del ordenamiento anterior: {exc}") from exc

    moved: list[str] = []
    try:
        for name in names:
            os.replace(_win_long_path(dest / name), _win_long_path(archive / name))
            moved.append(name)
    except OSError as exc:
        failed_name = names[len(moved)]
        stuck: list[str] = []
        for name in reversed(moved):
            try:
                os.replace(_win_long_path(archive / name), _win_long_path(dest / name))
            except OSError:
                stuck.append(name)
        if not stuck:
            shutil.rmtree(_win_long_path(archive), ignore_errors=True)
            detail = "Se dejó todo como estaba; no se movió nada."
        else:
            detail = (
                "No se pudieron devolver a su lugar: " + ", ".join(stuck) + f". Siguen dentro de '{archive.name}'; "
                "movelos a mano a la carpeta destino antes de volver a intentar."
            )
        raise ArchiveError(
            f"No se pudo mover '{failed_name}' a la carpeta del ordenamiento anterior "
            f"({exc.strerror or exc}). ¿Está abierto en otro programa? {detail}",
        ) from exc
    return archive


@dataclass
class OrganizerConfig:
    source_path: Path
    dest_path: Path
    folder_format: str = "%Y/%Y-%m-%d"
    dry_run: bool = False
    fast_dry_run: bool = False
    skip_takeout_json: bool = True
    scan_archives: bool = True
    prefer_json_over_exif: bool = False
    use_filename_date: bool = True
    use_fs_fallback: bool = False
    skip_duplicates: bool = True
    apply_detected_mtime: bool = True
    include_other_files: bool = False
    verify_copy: bool = False
    utc_offset_hours: Optional[float] = None
    time_zone: Optional[str] = None  # nombre IANA, ej. "America/Argentina/Buenos_Aires"
    use_geo_timezone: bool = True  # usar la ubicación del JSON para la hora local del lugar
    # V2.13: escribir la fecha detectada en el EXIF de la COPIA solo si el archivo no tiene fecha interna
    write_missing_exif_date: bool = True
    # V2.18: escribir la ubicación (geoData del JSON) en el EXIF de la COPIA solo si no tiene GPS propio
    write_missing_exif_gps: bool = True
    unknown_folder_name: str = SIN_FECHA_DIR
    other_folder_name: str = OTROS_DIR
    # V2.15: reanudar aunque las opciones difieran de las guardadas en el destino
    allow_changed_options: bool = False
    # V2.21: si las opciones difieren, mover lo que hay en el destino a "_Ordenamiento_anterior_..."
    # y empezar de cero (tiene prioridad sobre allow_changed_options)
    archive_previous: bool = False


@dataclass
class SourceItem:
    rel_id: str
    display_source: str
    filename: str
    rel_parent_parts: tuple[str, ...]
    container_parent: str
    size: int
    mtime_ns: int
    kind: str  # "foto" | "video" | "otro"
    open_stream: Callable[[], BinaryIO]
    open_raw_stream: Callable[[], BinaryIO]
    is_archive_entry: bool = False
    # True para miembros de .tar/.tgz/.tar.gz: volver hacia atrás en un gzip obliga a
    # descomprimir desde el principio, así que se leen una sola vez y en orden.
    sequential_only: bool = False
    # V2.22: clave única en la conciliación (rel_id, salvo nombres repetidos dentro de un comprimido)
    recon_key: str = ""


@dataclass
class PendingItem:
    item: SourceItem
    date_res: DateResult
    target_subdir: Path
    note: str
    scan_order: int = 0


@dataclass
class ProgressUpdate:
    phase: str  # "scanning", "resolving", "processing", "done", "cancelled", "aborted"
    processed: int = 0
    total: int = 0
    copied: int = 0
    duplicates_skipped: int = 0
    already_done: int = 0
    ignored: int = 0
    errors: int = 0
    bytes_copied: int = 0
    current_file: str = ""
    log_line: Optional[str] = None


@dataclass
class OrganizerSummary:
    total_found: int = 0
    copied: int = 0
    duplicates_skipped: int = 0
    already_done: int = 0
    no_date: int = 0
    ignored: int = 0
    ignored_json: int = 0
    ignored_other: int = 0
    errors: int = 0
    orphan_json: int = 0
    discrepancies: int = 0
    exif_dates_written: int = 0
    exif_gps_written: int = 0
    # V2.19: fotos con fecha del JSON y ubicación que usaron la hora de la PC por falta de timezonefinder
    geo_tz_missing: int = 0
    bytes_copied: int = 0
    bytes_duplicate: int = 0
    cancelled: bool = False
    aborted: Optional[str] = None
    date_sources: dict[str, int] = field(default_factory=dict)
    ignored_reasons: dict[str, int] = field(default_factory=dict)
    report_path: Optional[Path] = None
    summary_path: Optional[Path] = None
    duplicates_csv_path: Optional[Path] = None
    duplicates_txt_path: Optional[Path] = None
    summary_lines: list[str] = field(default_factory=list)
    error_details: list[str] = field(default_factory=list)
    # V2.21: cómo quedó la corrida (completo / completo_con_errores / cancelado / detenido) y dónde se anotó
    final_state: str = ""
    status_txt_path: Optional[Path] = None
    archived_previous_path: Optional[Path] = None
    previous_run_cut: Optional[str] = None
    # V2.22: cuadre origen = suma de categorías
    reconciliation: Optional[Reconciliation] = None


@dataclass
class DuplicatePair:
    size: int
    ext: str
    relation: str
    skipped_origin: str
    kept_origin: str
    kept_dest: str
    sha256: str


@dataclass
class DuplicateAuditResult:
    source_csv: Path
    total_duplicates: int
    total_bytes_saved: int
    unique_hashes: int
    same_name_count: int
    different_name_count: int
    by_relation: dict[str, tuple[int, int]]
    by_extension: dict[str, tuple[int, int]]
    by_origin_folder: dict[str, tuple[int, int]]
    top_heaviest: list[DuplicatePair]
    report_lines: list[str]
    detail_txt_path: Optional[Path] = None
    pairs_csv_path: Optional[Path] = None


def _set_creation_time(path: Path, stamp: float) -> bool:
    """V2.14: fija la fecha de CREACIÓN de un archivo en Windows (NTFS). En otros sistemas no hace nada.

    Python solo permite cambiar acceso/modificación (os.utime); para la creación hace falta
    SetFileTime de la API de Windows. Solo se usa sobre las copias, nunca sobre originales.
    """
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.SetFileTime.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
        ]
        kernel32.SetFileTime.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        FILE_WRITE_ATTRIBUTES = 0x0100
        OPEN_EXISTING = 3
        FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
        INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

        handle = kernel32.CreateFileW(
            str(_win_long_path(path)), FILE_WRITE_ATTRIBUTES, 0x7, None,
            OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, None,
        )
        if not handle or handle == INVALID_HANDLE_VALUE:
            return False
        try:
            ticks = int((stamp + 11644473600) * 10_000_000)  # FILETIME: intervalos de 100 ns desde 1601
            ft = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
            return bool(kernel32.SetFileTime(handle, ctypes.byref(ft), None, None))
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _win_long_path(path: Path) -> Path:
    """Agrega prefijo \\\\?\\ en Windows si la ruta se acerca al límite de 260 caracteres."""
    if os.name != "nt":
        return path
    text = str(path)
    if text.startswith("\\\\?\\") or len(text) < 240:
        return path
    if text.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + text.lstrip("\\"))
    return Path("\\\\?\\" + text)


def _show_path(path: object) -> str:
    return str(path).replace("\\\\?\\UNC\\", "\\\\", 1).replace("\\\\?\\", "", 1)


def _diagnose_oserror(display_source: str, exc: OSError) -> str:
    """Enriquece errores de E/S en Windows (p.ej. placeholders de OneDrive en la nube)."""
    notes: list[str] = []
    if os.name == "nt" and "::" not in display_source:
        try:
            st = os.stat(_win_long_path(Path(display_source)))
            attrs = getattr(st, "st_file_attributes", 0)
            cloud_mask = 0x1000 | 0x40000 | 0x400000 | 0x400
            if attrs & cloud_mask:
                notes.append("posible archivo solo en la nube / bloqueado por OneDrive")
            if st.st_size == 0:
                notes.append("archivo vacío (0 bytes)")
        except OSError:
            notes.append("no accesible en disco")
    if len(display_source) >= 240:
        notes.append(f"ruta origen de {len(display_source)} caracteres")
    suffix = f" ({'; '.join(notes)})" if notes else ""
    return f"{exc}{suffix}"


def _fmt_bytes(value: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:,.0f} {unit}" if unit == "B" else f"{value:,.1f} {unit}"
        value /= 1024
    return str(value)


def _fmt_n(value: int) -> str:
    """Número con punto de miles, como lo muestra Windows en español (62.038)."""
    return f"{value:,}".replace(",", ".")


def reconciliation_lines(rec: Reconciliation, dry_run: bool = False, unknown_folder: str = SIN_FECHA_DIR) -> list[str]:
    """V2.22: sección del resumen TXT que cuadra el origen contra el resultado."""
    loose = rec.physical_files - rec.containers
    loose_bytes = rec.physical_bytes - rec.containers_bytes
    lines = [
        "CONCILIACIÓN ORIGEN = RESULTADO (cada archivo del origen en UNA sola categoría)",
        "",
        "1) Lo que muestra Windows en Propiedades de la carpeta origen:",
        f"   {_fmt_n(rec.physical_files)} archivos, {_fmt_bytes(rec.physical_bytes)} ({_fmt_n(rec.physical_bytes)} bytes)",
    ]
    if rec.containers:
        lines += [
            f"   = {_fmt_n(loose)} archivos sueltos ({_fmt_bytes(loose_bytes)})",
            f"   + {_fmt_n(rec.containers)} comprimidos .zip/.tar/.tgz ({_fmt_bytes(rec.containers_bytes)}). Windows cuenta "
            "cada uno como 1 archivo;",
            f"     adentro tienen {_fmt_n(rec.container_members)} archivos ({_fmt_bytes(rec.container_members_bytes)} "
            "descomprimidos) que acá se cuentan uno por uno.",
        ]
        if rec.containers_unreadable:
            lines.append(
                f"     {_fmt_n(rec.containers_unreadable)} comprimidos no se pudieron abrir: cuentan como 1 error cada uno."
            )
    if rec.unreadable_folders:
        lines.append(
            f"   ATENCIÓN: {_fmt_n(rec.unreadable_folders)} carpetas no se pudieron leer; lo que tengan adentro no está contado."
        )
    lines += [
        "",
        f"2) Archivos analizados: {_fmt_n(rec.expected_entries)} ({_fmt_bytes(rec.expected_bytes)}), y en qué terminó cada uno:",
        "",
        f"   {'Categoría':<46}{'Archivos':>10}  {'Tamaño':>11}",
    ]
    copied_label = "Fotos/videos que se copiarían" if dry_run else RECON_LABELS["copiado_media"]
    for key, label in RECON_CATEGORIES:
        n, b = rec.by_category.get(key, [0, 0])
        if key == "copiado_media":
            label = copied_label
        if not n and key not in ("copiado_media", "duplicado", "ignorado", "error"):
            continue
        lines.append(f"   {label:<46}{_fmt_n(n):>10}  {_fmt_bytes(b):>11}")
        if key == "copiado_media" and rec.no_date_files:
            lines.append(
                f"     {'de esas, sin fecha (en ' + unknown_folder + ')':<44}{_fmt_n(rec.no_date_files):>10}  "
                f"{_fmt_bytes(rec.no_date_bytes):>11}   <- ya incluidas arriba"
            )
    if rec.unclassified:
        lines.append(f"   {'SIN CLASIFICAR (falla de la app)':<46}{_fmt_n(len(rec.unclassified)):>10}")
    lines += [
        "   " + "-" * 69,
        f"   {'Suma de categorías':<46}{_fmt_n(rec.total_files):>10}  {_fmt_bytes(rec.total_bytes):>11}"
        f"   ({_fmt_n(rec.total_bytes)} bytes)",
        f"   {'Archivos analizados':<46}{_fmt_n(rec.expected_entries):>10}  {_fmt_bytes(rec.expected_bytes):>11}"
        f"   ({_fmt_n(rec.expected_bytes)} bytes)",
    ]
    if rec.balanced:
        lines.append(f"   {'Diferencia':<46}{'0':>10}  {'0 B':>11}   -> CUADRA")
    else:
        lines.append(
            f"   {'Diferencia':<46}{_fmt_n(rec.diff_files):>10}  {_fmt_n(rec.diff_bytes) + ' B':>11}   -> NO CUADRA"
        )
        if rec.unclassified:
            lines.append("   Archivos sin clasificar (primeros 50; todos en el CSV de conciliación):")
            lines += [f"     * {rel} ({_fmt_n(sz)} bytes)" for rel, sz in rec.unclassified[:50]]
    if rec.ignored_by_ext:
        lines += ["", "Ignorados por extensión (qué son y por qué no se copiaron):"]
        ordered = sorted(rec.ignored_by_ext.items(), key=lambda kv: (-int(kv[1][0]), kv[0]))  # type: ignore[call-overload]
        for ext, (n, b, reasons) in ordered[:40]:
            why = "; ".join(f"{r} ({_fmt_n(c)})" if len(reasons) > 1 else r for r, c in reasons.most_common(3))  # type: ignore[attr-defined]
            lines.append(f"  {_fmt_n(int(n)):>8}  {ext:<16}{_fmt_bytes(int(b)):>11}  {why}")  # type: ignore[call-overload]
        if len(ordered) > 40:
            lines.append(f"  ... y {len(ordered) - 40} extensiones más (ver CSV de conciliación)")
    if rec.csv_path:
        lines += ["", f"Conciliación en CSV: {rec.csv_path.name}"]
    return lines


def reconciliation_short(rec: Reconciliation, dry_run: bool = False) -> str:
    """V2.22: 3-4 líneas para el diálogo final."""
    jsons = rec.count("json_usado") + rec.count("json_sin_media") + rec.count("json_otro")
    copied = rec.count("copiado_media") + rec.count("copiado_otro")
    parts = [
        f"{'se copiarían' if dry_run else 'copiados'} {_fmt_n(copied)}",
        f"duplicados {_fmt_n(rec.count('duplicado'))}",
        f"JSON {_fmt_n(jsons)}",
        f"ignorados {_fmt_n(rec.count('ignorado'))}",
        f"errores {_fmt_n(rec.count('error'))}",
    ]
    if rec.count("ya_copiado"):
        parts.insert(1, f"ya copiados {_fmt_n(rec.count('ya_copiado'))}")
    if rec.count("sin_procesar"):
        parts.append(f"sin procesar {_fmt_n(rec.count('sin_procesar'))}")
    head = f"Conciliación: Windows ve {_fmt_n(rec.physical_files)} archivos en el origen"
    if rec.containers:
        head += (
            f" ({_fmt_n(rec.containers)} son .zip/.tar con {_fmt_n(rec.container_members)} adentro)"
            f"; analizados {_fmt_n(rec.expected_entries)}"
        )
    verdict = "CUADRA (diferencia 0)" if rec.balanced else f"NO CUADRA (diferencia {_fmt_n(rec.diff_files)}; ver resumen)"
    return f"{head}.\n" + " + ".join(parts) + f" = {_fmt_n(rec.total_files)} -> {verdict}"


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _is_tar_archive(path: Path) -> bool:
    lower = path.name.lower()
    return lower.endswith((".tar", ".tgz", ".tar.gz"))


def _is_supported_archive(path: Path) -> bool:
    return path.suffix.lower() == ".zip" or _is_tar_archive(path)


def junk_reason(name: str, size: int, parent_parts: tuple[str, ...]) -> Optional[str]:
    low = name.lower()
    if name.startswith("._"):
        return "archivo de recursos de macOS (._)"
    if low in JUNK_NAMES:
        return f"archivo del sistema ({name})"
    if low.startswith(".trashed-"):
        return "papelera de Android (.trashed-)"
    if any(part.lower() in JUNK_DIRS for part in parent_parts):
        return "carpeta __MACOSX"
    if size == 0:
        return "archivo vacío (0 bytes)"
    return None


def _stream_hash(stream: BinaryIO, checkpoint: Optional[Callable[[], None]] = None) -> str:
    h = hashlib.sha256()
    while True:
        if checkpoint:
            checkpoint()
        chunk = stream.read(COPY_CHUNK_SIZE)
        if not chunk:
            break
        h.update(chunk)
    return h.hexdigest()


def _file_hash(path: Path, checkpoint: Optional[Callable[[], None]] = None) -> str:
    with open(_win_long_path(path), "rb") as f:
        return _stream_hash(f, checkpoint)


def _item_hash(item: SourceItem, checkpoint: Optional[Callable[[], None]] = None) -> str:
    with item.open_raw_stream() as s:
        return _stream_hash(s, checkpoint)


def _make_seekable_copy(raw_stream: BinaryIO, size_hint: int) -> BinaryIO:
    """Devuelve un stream seekable sin cargar archivos gigantes enteros en RAM."""
    if 0 <= size_hint <= 32 * 1024 * 1024:
        return io.BytesIO(raw_stream.read())
    tmp = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
    shutil.copyfileobj(raw_stream, tmp, COPY_CHUNK_SIZE)
    tmp.seek(0)
    return tmp


class ArchivePool:
    """Mantiene abiertos los .zip y .tar/.tgz/.tar.gz durante la ejecución y los cierra en finally."""

    def __init__(self) -> None:
        self._zips: dict[Path, zipfile.ZipFile] = {}
        self._tars: dict[Path, tarfile.TarFile] = {}

    def get_zip(self, path: Path) -> zipfile.ZipFile:
        key = path.resolve()
        if key not in self._zips:
            self._zips[key] = zipfile.ZipFile(_win_long_path(key), "r")
        return self._zips[key]

    def get_tar(self, path: Path) -> tarfile.TarFile:
        key = path.resolve()
        if key not in self._tars:
            self._tars[key] = tarfile.open(_win_long_path(key), "r:*")
        return self._tars[key]

    def close_all(self) -> None:
        for zf in self._zips.values():
            try:
                zf.close()
            except Exception:
                pass
        self._zips.clear()
        for tf in self._tars.values():
            try:
                tf.close()
            except Exception:
                pass
        self._tars.clear()


class ResumeState:
    """Registro append-only en el destino (_estado_takeout.jsonl). Tolera cortes."""

    def __init__(self, dest: Path, dry_run: bool) -> None:
        self.dest = dest
        self.path = dest / STATE_FILE
        self.dry_run = dry_run
        self.done: dict[str, tuple[int, int, str]] = {}
        self.hash_dest: dict[str, str] = {}
        self.dest_hash: dict[str, str] = {}
        self.sizes: set[int] = set()
        self.simulated: set[str] = set()
        self._handle = None
        self._pending = 0
        self._load()
        if not dry_run:
            self._handle = open(_win_long_path(self.path), "a", encoding="utf-8")

    def _load(self) -> None:
        long_state = _win_long_path(self.path)
        if not long_state.is_file():
            return
        try:
            with open(long_state, "r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        rec = json.loads(line)
                        rel = rec["o"]
                        size = int(rec["s"])
                        mtime = int(rec["m"])
                        digest = rec.get("h")
                        dest_rel = rec["d"]
                    except (ValueError, KeyError, TypeError):
                        continue
                    self.done[rel] = (size, mtime, dest_rel)
                    self.sizes.add(size)
                    if digest:
                        self.hash_dest.setdefault(digest, dest_rel)
                        self.dest_hash[norm_text(dest_rel)] = digest
        except OSError:
            pass

    def _exists(self, dest_rel: str) -> bool:
        return dest_rel in self.simulated or _win_long_path(self.dest / dest_rel).exists()

    def is_done(self, rel_id: str, size: int, mtime_ns: int) -> Optional[str]:
        record = self.done.get(rel_id)
        if record and record[0] == size and record[1] == mtime_ns and self._exists(record[2]):
            return record[2]
        return None

    def find_dup(self, digest: str) -> Optional[str]:
        dest_rel = self.hash_dest.get(digest)
        if dest_rel is None:
            return None
        if self._exists(dest_rel):
            return dest_rel
        del self.hash_dest[digest]
        return None

    def register(
        self,
        rel_id: str,
        size: int,
        mtime_ns: int,
        digest: Optional[str],
        dest_rel: str,
        simulated: bool = False,
    ) -> None:
        self.done[rel_id] = (size, mtime_ns, dest_rel)
        self.sizes.add(size)
        if digest:
            self.hash_dest.setdefault(digest, dest_rel)
            self.dest_hash[norm_text(dest_rel)] = digest
        if simulated:
            self.simulated.add(dest_rel)
            return
        if self._handle:
            self._handle.write(
                json.dumps(
                    {"o": rel_id, "s": size, "m": mtime_ns, "h": digest, "d": dest_rel},
                    ensure_ascii=False,
                )
                + "\n"
            )
            # V2.19: cada registro se escribe al disco enseguida. Antes se juntaban hasta 50 y,
            # si la app se cerraba de golpe, esas copias quedaban "huérfanas": la siguiente corrida
            # no las reconocía y, si tenían fecha/GPS escritos, las duplicaba como foto_1.jpg.
            self._handle.flush()
            self._pending += 1
            if self._pending >= 50:
                try:
                    os.fsync(self._handle.fileno())
                except OSError:
                    pass
                self._pending = 0

    def save_options(self, options: dict[str, object]) -> None:
        """V2.15: anota las opciones de esta corrida (la última línea de opciones manda)."""
        if not self._handle:
            return
        self._handle.write(
            json.dumps({"opciones": options, "version": APP_VERSION}, ensure_ascii=False) + "\n"
        )
        self._handle.flush()

    def close(self) -> None:
        if self._handle:
            try:
                self._handle.flush()
                os.fsync(self._handle.fileno())
            except OSError:
                pass
            self._handle.close()
            self._handle = None


class _TakeoutRunner:
    def __init__(
        self,
        config: OrganizerConfig,
        progress_cb: Optional[Callable[[ProgressUpdate], None]],
        cancel_event: Optional[threading.Event],
        pause_event: Optional[threading.Event] = None,
    ) -> None:
        self.config = config
        self.source = config.source_path.expanduser().resolve()
        self.dest = config.dest_path.expanduser().resolve()
        self.progress_cb = progress_cb
        self.cancel_event = cancel_event
        self.pause_event = pause_event
        self._geo_tz_ok: Optional[bool] = None
        self.summary = OrganizerSummary()
        self.index = SidecarIndex()
        self.pool = ArchivePool()
        self.state: Optional[ResumeState] = None
        self.writer: Optional[csv.DictWriter] = None
        self._log_handle = None
        self._rows = 0
        self._tmp_counter = 0
        self._last_copy_note = ""
        # V2.18: ubicación del JSON de cada foto (por rel_id) para escribirla en la copia
        self._gps_by_item: dict[str, tuple[float, float, Optional[float]]] = {}
        self.reserved: set[str] = set()
        self.shared_sizes: set[int] = set()
        self.scan_json_total = 0
        self.scan_json_other = 0
        self.consecutive_errors = 0
        self._option_changes: list[str] = []
        self._started_at = datetime.now()
        self._status_history: list[dict[str, object]] = []
        # V2.22: conciliación. clave -> [categoría, bytes, extensión, motivo, rel_id]
        self.recon = Reconciliation()
        self._ledger: dict[str, list] = {}
        self._json_keys: list[tuple[str, str]] = []
        self._orphans_logged = False

    # ---------- V2.22: conciliación ----------
    def _rc_add(self, rel_id: str, size: int, filename: str) -> str:
        """Anota una entrada del origen (archivo suelto o archivo dentro de un comprimido)."""
        key = rel_id
        n = 1
        while key in self._ledger:  # un .zip puede traer dos veces el mismo nombre
            n += 1
            key = f"{rel_id} #{n}"
        ext = media_ext(filename) or "(sin extensión)"
        self._ledger[key] = [RECON_PENDING, int(size or 0), ext, "", rel_id]
        return key

    def _rc_set(self, key: str, category: str, reason: str = "") -> None:
        entry = self._ledger.get(key)
        if entry is not None:
            entry[0] = category
            if reason:
                entry[3] = reason

    def _rc_plain_file(self, size: int) -> None:
        self.recon.physical_files += 1
        self.recon.physical_bytes += size
        self.recon.expected_entries += 1
        self.recon.expected_bytes += size

    def _rc_container(self, size: int) -> None:
        self.recon.physical_files += 1
        self.recon.physical_bytes += size
        self.recon.containers += 1
        self.recon.containers_bytes += size

    def _rc_member(self, size: int) -> None:
        self.recon.container_members += 1
        self.recon.container_members_bytes += size
        self.recon.expected_entries += 1
        self.recon.expected_bytes += size

    def _rc_unreadable_container(self, rel_id: str, path: Path, detail: str) -> None:
        """Un comprimido que no se pudo abrir cuenta como UNA entrada con error (su contenido no se ve)."""
        try:
            size = _win_long_path(path).stat().st_size
        except OSError:
            size = 0
        self.recon.containers_unreadable += 1
        self.recon.expected_entries += 1
        self.recon.expected_bytes += size
        key = self._rc_add(rel_id, size, path.name)
        self._rc_set(key, "error", detail)

    def emit(self, update: ProgressUpdate) -> None:
        if self.progress_cb:
            self.progress_cb(update)

    def _cancelled(self) -> bool:
        return bool(self.cancel_event and self.cancel_event.is_set())

    def should_stop(self) -> bool:
        """True si hay que cortar. V2.19: si está en pausa, espera acá hasta reanudar o cancelar."""
        if self.pause_event is not None and self.pause_event.is_set() and not self._cancelled():
            self.emit(ProgressUpdate(phase="paused", log_line="En pausa. Nada se copia hasta reanudar."))
            while self.pause_event.is_set() and not self._cancelled():
                if self.cancel_event is not None:
                    self.cancel_event.wait(0.2)
                else:
                    time.sleep(0.2)
            if not self._cancelled():
                self.emit(ProgressUpdate(phase="resumed", log_line="Reanudado."))
        return self._cancelled()

    def checkpoint(self) -> None:
        """V2.19: punto de corte dentro de una copia o un hash largo (videos grandes)."""
        if self.should_stop():
            raise AbortRun("Cancelado por el usuario.")

    def log_csv(
        self,
        action: str,
        origin: str = "",
        dest: str = "",
        date: str = "",
        source: str = "",
        size: object = "",
        digest: str = "",
        detail: str = "",
    ) -> None:
        if not self.writer or not self._log_handle:
            return
        self.writer.writerow(
            {
                "accion": action,
                "origen": origin,
                "destino": dest,
                "fecha": date,
                "fuente_fecha": source,
                "tamano_bytes": size,
                "sha256": digest,
                "detalle": detail,
            }
        )
        self._rows += 1
        if self._rows % 200 == 0:
            self._log_handle.flush()

    def _classify_kind(self, ext: str) -> str:
        if ext in IMAGE_EXTENSIONS:
            return "foto"
        if ext in VIDEO_EXTENSIONS:
            return "video"
        return "otro"

    def _record_junk(self, rel_id: str, size: int, reason: str, key: str = "") -> None:
        if key:
            self._rc_set(key, "ignorado", reason)
        self.summary.ignored += 1
        self.summary.ignored_reasons[reason] = self.summary.ignored_reasons.get(reason, 0) + 1
        self.log_csv("ignorado", origin=rel_id, size=size, detail=reason)

    def _index_json_bytes(
        self,
        sidecar_id: str,
        display_path: str,
        container_parent: str,
        filename: str,
        rel_parent_parts: tuple[str, ...],
        json_bytes: bytes,
    ) -> bool:
        """Indexa sidecar si tiene photoTakenTime; devuelve True si fue indexado como media sidecar."""
        parsed = parse_takeout_json_meta(json_bytes)
        if not parsed:
            self.scan_json_other += 1
            return False
        title, taken_ts, lat, lon, alt = parsed
        self.index.add(
            Sidecar(
                sidecar_id=sidecar_id,
                display_path=display_path,
                container_parent=container_parent,
                filename=filename,
                rel_parent_parts=rel_parent_parts,
                title=title,
                taken_ts=taken_ts,
                lat=lat,
                lon=lon,
                alt=alt,
            )
        )
        return True

    def _scan_directory(self) -> tuple[list[SourceItem], list[SourceItem]]:
        media: list[SourceItem] = []
        others: list[SourceItem] = []
        scanned = 0
        source_clean = Path(_show_path(self.source))

        def on_walk_error(err: OSError) -> None:
            where = _show_path(getattr(err, "filename", "") or "?")
            self.recon.unreadable_folders += 1
            self.summary.errors += 1
            msg = f"No se pudo leer la carpeta {where}: {err}"
            self.summary.error_details.append(msg)
            self.log_csv("error", origin=where, detail=msg)
            self.emit(ProgressUpdate(phase="scanning", errors=self.summary.errors, log_line=f"[ERROR] {msg}"))

        for root, dirs, files in os.walk(_win_long_path(self.source), onerror=on_walk_error):
            if self.should_stop():
                raise AbortRun("Cancelado por el usuario.")
            dirs.sort()
            files.sort()

            root_clean = Path(_show_path(root))
            try:
                rel_parent = root_clean.relative_to(source_clean)
            except ValueError:
                rel_parent = Path()
            rel_parts = rel_parent.parts
            container_parent = str(root_clean)

            for fname in files:
                scanned += 1
                if scanned % 2000 == 0:
                    if self.should_stop():
                        raise AbortRun("Cancelado por el usuario.")
                    self.emit(
                        ProgressUpdate(
                            phase="scanning",
                            processed=scanned,
                            errors=self.summary.errors,
                            current_file=str(root_clean / fname),
                        )
                    )

                fpath = root_clean / fname
                long_fpath = _win_long_path(fpath)
                rel = rel_parent / fname
                rel_str = str(rel)

                if self.config.scan_archives and _is_supported_archive(fpath):
                    try:
                        self._rc_container(long_fpath.stat().st_size)
                    except OSError:
                        self._rc_container(0)
                    self._scan_archive(fpath, rel, rel_parts, media, others)
                    continue

                try:
                    stat = long_fpath.stat()
                except OSError as exc:
                    self._rc_plain_file(0)
                    self._rc_set(self._rc_add(rel_str, 0, fname), "error", "no se pudo leer")
                    self.summary.errors += 1
                    detail = _diagnose_oserror(str(fpath), exc)
                    msg = f"Error con {fpath}: {detail}"
                    self.summary.error_details.append(msg)
                    self.log_csv("error", origin=rel_str, detail=detail)
                    self.emit(ProgressUpdate(phase="scanning", errors=self.summary.errors, log_line=f"[ERROR] {msg}"))
                    continue

                self._rc_plain_file(stat.st_size)
                rkey = self._rc_add(rel_str, stat.st_size, fname)
                reason = junk_reason(fname, stat.st_size, rel_parts)
                if reason:
                    self._record_junk(rel_str, stat.st_size, reason, rkey)
                    continue

                ext = media_ext(fname)
                if ext == ".json":
                    self.scan_json_total += 1
                    if stat.st_size <= MAX_SIDECAR_BYTES:
                        try:
                            raw_bytes = long_fpath.read_bytes()
                            self._index_json_bytes(
                                sidecar_id=rel_str,
                                display_path=str(fpath),
                                container_parent=container_parent,
                                filename=fname,
                                rel_parent_parts=rel_parts,
                                json_bytes=raw_bytes,
                            )
                        except OSError:
                            self.scan_json_other += 1
                    else:
                        self.scan_json_other += 1

                    if self.config.skip_takeout_json:
                        self.summary.ignored_json += 1
                        self._json_keys.append((rkey, rel_str))
                        continue

                kind = self._classify_kind(ext)

                def make_open(p: Path = long_fpath) -> Callable[[], BinaryIO]:
                    return lambda: open(p, "rb")

                item = SourceItem(
                    rel_id=rel_str,
                    display_source=str(fpath),
                    filename=fname,
                    rel_parent_parts=rel_parts,
                    container_parent=container_parent,
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    kind=kind,
                    open_stream=make_open(),
                    open_raw_stream=make_open(),
                    is_archive_entry=False,
                    recon_key=rkey,
                )
                if kind == "otro":
                    others.append(item)
                else:
                    media.append(item)

        return media, others

    def _scan_archive(
        self,
        archive_path: Path,
        rel_archive: Path,
        archive_parent_parts: tuple[str, ...],
        media: list[SourceItem],
        others: list[SourceItem],
    ) -> None:
        if archive_path.suffix.lower() == ".zip":
            self._scan_zip(archive_path, rel_archive, archive_parent_parts, media, others)
        elif _is_tar_archive(archive_path):
            self._scan_tar(archive_path, rel_archive, archive_parent_parts, media, others)

    def _scan_zip(
        self,
        zip_path: Path,
        rel_archive: Path,
        archive_parent_parts: tuple[str, ...],
        media: list[SourceItem],
        others: list[SourceItem],
    ) -> None:
        try:
            zf = self.pool.get_zip(zip_path)
            infos = [info for info in zf.infolist() if not info.is_dir()]
        except Exception as exc:
            self.summary.errors += 1
            msg = f"No se pudo abrir ZIP {zip_path}: {exc}"
            self._rc_unreadable_container(str(rel_archive), zip_path, msg)
            self.summary.error_details.append(msg)
            self.log_csv("error", origin=str(rel_archive), detail=msg)
            self.emit(ProgressUpdate(phase="scanning", errors=self.summary.errors, log_line=f"[ERROR] {msg}"))
            return

        for info in infos:
            if self.should_stop():
                raise AbortRun("Cancelado por el usuario.")
            norm_entry = info.filename.replace("\\", "/").strip("/")
            if not norm_entry:
                continue
            parent_str = os.path.dirname(norm_entry)
            fname = os.path.basename(norm_entry)
            if not fname:
                continue

            internal_parts = tuple(p for p in parent_str.split("/") if p)
            rel_parts = archive_parent_parts + internal_parts
            rel_id = f"{rel_archive}::{norm_entry}"
            display_src = f"{zip_path}::{norm_entry}"
            container_parent = f"{zip_path}::{parent_str}"

            self._rc_member(info.file_size)
            rkey = self._rc_add(rel_id, info.file_size, fname)
            reason = junk_reason(fname, info.file_size, rel_parts)
            if reason:
                self._record_junk(rel_id, info.file_size, reason, rkey)
                continue

            ext = media_ext(fname)
            if ext == ".json":
                self.scan_json_total += 1
                if info.file_size <= MAX_SIDECAR_BYTES:
                    try:
                        raw_bytes = zf.read(info)
                        self._index_json_bytes(
                            sidecar_id=rel_id,
                            display_path=display_src,
                            container_parent=container_parent,
                            filename=fname,
                            rel_parent_parts=rel_parts,
                            json_bytes=raw_bytes,
                        )
                    except Exception:
                        self.scan_json_other += 1
                else:
                    self.scan_json_other += 1

                if self.config.skip_takeout_json:
                    self.summary.ignored_json += 1
                    self._json_keys.append((rkey, rel_id))
                    continue

            kind = self._classify_kind(ext)
            try:
                mtime_ns = int(datetime(*info.date_time).timestamp() * 1e9)
            except (ValueError, OSError, OverflowError):
                mtime_ns = 0

            def open_zip_seekable(zp: Path = zip_path, inf: zipfile.ZipInfo = info) -> BinaryIO:
                z = self.pool.get_zip(zp)
                with z.open(inf, "r") as raw:
                    return _make_seekable_copy(raw, inf.file_size)

            def open_zip_raw(zp: Path = zip_path, inf: zipfile.ZipInfo = info) -> BinaryIO:
                return self.pool.get_zip(zp).open(inf, "r")

            item = SourceItem(
                rel_id=rel_id,
                display_source=display_src,
                filename=fname,
                rel_parent_parts=rel_parts,
                container_parent=container_parent,
                size=info.file_size,
                mtime_ns=mtime_ns,
                kind=kind,
                open_stream=open_zip_seekable,
                open_raw_stream=open_zip_raw,
                is_archive_entry=True,
                recon_key=rkey,
            )
            if kind == "otro":
                others.append(item)
            else:
                media.append(item)

    def _scan_tar(
        self,
        tar_path: Path,
        rel_archive: Path,
        archive_parent_parts: tuple[str, ...],
        media: list[SourceItem],
        others: list[SourceItem],
    ) -> None:
        try:
            tf = self.pool.get_tar(tar_path)
            members = [m for m in tf.getmembers() if m.isfile()]
        except Exception as exc:
            self.summary.errors += 1
            msg = f"No se pudo abrir TAR {tar_path}: {exc}"
            self._rc_unreadable_container(str(rel_archive), tar_path, msg)
            self.summary.error_details.append(msg)
            self.log_csv("error", origin=str(rel_archive), detail=msg)
            self.emit(ProgressUpdate(phase="scanning", errors=self.summary.errors, log_line=f"[ERROR] {msg}"))
            return

        for member in members:
            if self.should_stop():
                raise AbortRun("Cancelado por el usuario.")
            norm_entry = member.name.replace("\\", "/").strip("/")
            if not norm_entry:
                continue
            parent_str = os.path.dirname(norm_entry)
            fname = os.path.basename(norm_entry)
            if not fname:
                continue

            internal_parts = tuple(p for p in parent_str.split("/") if p)
            rel_parts = archive_parent_parts + internal_parts
            rel_id = f"{rel_archive}::{norm_entry}"
            display_src = f"{tar_path}::{norm_entry}"
            container_parent = f"{tar_path}::{parent_str}"

            self._rc_member(member.size)
            rkey = self._rc_add(rel_id, member.size, fname)
            reason = junk_reason(fname, member.size, rel_parts)
            if reason:
                self._record_junk(rel_id, member.size, reason, rkey)
                continue

            ext = media_ext(fname)
            if ext == ".json":
                self.scan_json_total += 1
                if member.size <= MAX_SIDECAR_BYTES:
                    try:
                        extracted = tf.extractfile(member)
                        if extracted is not None:
                            with extracted:
                                self._index_json_bytes(
                                    sidecar_id=rel_id,
                                    display_path=display_src,
                                    container_parent=container_parent,
                                    filename=fname,
                                    rel_parent_parts=rel_parts,
                                    json_bytes=extracted.read(),
                                )
                        else:
                            self.scan_json_other += 1
                    except Exception:
                        self.scan_json_other += 1
                else:
                    self.scan_json_other += 1

                if self.config.skip_takeout_json:
                    self.summary.ignored_json += 1
                    self._json_keys.append((rkey, rel_id))
                    continue

            kind = self._classify_kind(ext)
            mtime_ns = int(member.mtime * 1e9) if member.mtime else 0

            def open_tar_seekable(tp: Path = tar_path, mem: tarfile.TarInfo = member) -> BinaryIO:
                t = self.pool.get_tar(tp)
                raw = t.extractfile(mem)
                if raw is None:
                    return io.BytesIO(b"")
                with raw:
                    return _make_seekable_copy(raw, mem.size)

            def open_tar_raw(tp: Path = tar_path, mem: tarfile.TarInfo = member) -> BinaryIO:
                raw = self.pool.get_tar(tp).extractfile(mem)
                if raw is None:
                    return io.BytesIO(b"")
                return raw

            item = SourceItem(
                rel_id=rel_id,
                display_source=display_src,
                filename=fname,
                rel_parent_parts=rel_parts,
                container_parent=container_parent,
                size=member.size,
                mtime_ns=mtime_ns,
                kind=kind,
                open_stream=open_tar_seekable,
                open_raw_stream=open_tar_raw,
                is_archive_entry=True,
                sequential_only=True,
                recon_key=rkey,
            )
            if kind == "otro":
                others.append(item)
            else:
                media.append(item)

    def _format_subdir(self, item: SourceItem, date_res: DateResult) -> Path:
        if item.kind == "otro":
            ext_folder = media_ext(item.filename).lstrip(".") or "sin_extension"
            return Path(self.config.other_folder_name) / ext_folder
        if date_res.dt is None:
            tail = takeout_tail(item.rel_parent_parts)
            return Path(self.config.unknown_folder_name).joinpath(*tail)
        parts = [date_res.dt.strftime(seg) for seg in self.config.folder_format.split("/") if seg]
        return Path(*parts)

    def _report_space(self, total_bytes: int) -> None:
        try:
            free = shutil.disk_usage(_win_long_path(self.dest)).free
        except OSError:
            return
        msg = (
            f"Espacio máximo a copiar (sin descontar duplicados): {_fmt_bytes(total_bytes)}; "
            f"libre en destino: {_fmt_bytes(free)}."
        )
        self.emit(ProgressUpdate(phase="scanning", log_line=msg))
        if not self.config.dry_run and free < total_bytes:
            self.emit(
                ProgressUpdate(
                    phase="scanning",
                    log_line=(
                        "AVISO: el espacio libre es menor que el total bruto. Si hay suficientes "
                        "duplicados alcanzará; si no, se detendrá sola y se podrá reanudar."
                    ),
                )
            )

    def _copy_verified(
        self,
        item: SourceItem,
        target: Path,
        tmp_dir: Path,
        expected_digest: Optional[str],
        date_res: DateResult,
        prepared_tmp: Optional[Path] = None,
        before_commit: Optional[Callable[[str], None]] = None,
    ) -> str:
        long_target = _win_long_path(target)
        long_tmp: Optional[Path] = None
        exif_written = False
        self._last_copy_note = ""
        gps = self._gps_by_item.get(item.rel_id) if self.config.write_missing_exif_gps else None
        try:
            if prepared_tmp is not None and expected_digest:
                # Ya se leyó una vez desde el .tgz (ver _spool_sequential): se reutiliza ese .part.
                long_tmp = _win_long_path(prepared_tmp)
                written = item.size
                digest = expected_digest
            else:
                long_tmp_dir = _win_long_path(tmp_dir)
                long_tmp_dir.mkdir(parents=True, exist_ok=True)
                self._tmp_counter += 1
                long_tmp = _win_long_path(tmp_dir / f"{self._tmp_counter:09d}.part")
                sha = hashlib.sha256()
                written = 0
                with item.open_raw_stream() as src, open(long_tmp, "wb") as dst:
                    while True:
                        self.checkpoint()
                        chunk = src.read(COPY_CHUNK_SIZE)
                        if not chunk:
                            break
                        sha.update(chunk)
                        dst.write(chunk)
                        written += len(chunk)
                digest = sha.hexdigest()

            if long_tmp.stat().st_size != written:
                raise OSError("el tamaño del archivo copiado no coincide con lo leído")
            if expected_digest and digest != expected_digest:
                raise OSError("el contenido leído difiere del hash calculado previamente (origen inestable)")

            # V2.13 / V2.18: completar la fecha y la ubicación dentro de la copia (nunca en el original)
            # cuando le faltan. El hash que se guarda sigue siendo el del ORIGINAL, así la
            # deduplicación y la reanudación no cambian.
            want_date = (
                self.config.write_missing_exif_date
                and date_res.dt is not None
                and date_res.source in EXIF_WRITABLE_SOURCES
            )
            if item.kind == "foto" and (want_date or gps is not None):
                if self.config.verify_copy and _file_hash(long_tmp, self.checkpoint) != digest:
                    raise OSError("verificación fallida: la copia temporal no coincide con el origen")
                try:
                    wrote_date, wrote_gps, why = embed_missing_metadata(
                        long_tmp, dt=date_res.dt if want_date else None, gps=gps
                    )
                except OSError as exc:
                    wrote_date, wrote_gps, why = False, False, f"no se pudieron escribir metadatos en la copia: {exc}"
                if wrote_date:
                    self.summary.exif_dates_written += 1
                if wrote_gps:
                    self.summary.exif_gps_written += 1
                if wrote_date or wrote_gps:
                    exif_written = True
                    self._last_copy_note = why

            stamped = False
            if self.config.apply_detected_mtime and date_res.dt is not None and date_res.source != "fs_mtime":
                try:
                    stamp = time.mktime(date_res.dt.timetuple())
                    os.utime(long_tmp, (stamp, stamp))
                    stamped = True
                except (OverflowError, OSError, ValueError):
                    pass
            if not stamped:
                if not item.is_archive_entry:
                    try:
                        shutil.copystat(_win_long_path(Path(item.display_source)), long_tmp)
                    except OSError:
                        pass
                elif item.mtime_ns:
                    try:
                        ts = item.mtime_ns / 1e9
                        os.utime(long_tmp, (ts, ts))
                    except (OverflowError, OSError, ValueError):
                        pass

            _win_long_path(target.parent).mkdir(parents=True, exist_ok=True)
            # V2.19: último punto donde se puede cancelar; de acá en adelante la copia se completa.
            self.checkpoint()
            if before_commit is not None:
                # V2.19: se anota en el estado ANTES de que aparezca el archivo final. Si la app se
                # cierra justo después, la próxima corrida lo reconoce; si se cierra antes, el
                # archivo no existe y se vuelve a copiar (el estado siempre mira si existe).
                before_commit(digest)
            os.replace(long_tmp, long_target)
            if stamped:
                # V2.14: creación = captura (misma casilla que la fecha de modificación)
                _set_creation_time(target, stamp)
        except BaseException:
            if long_tmp is not None:
                try:
                    os.remove(long_tmp)
                except OSError:
                    pass
            raise

        if self.config.verify_copy and not exif_written and _file_hash(target) != digest:
            try:
                os.remove(long_target)
            except OSError:
                pass
            raise OSError("verificación fallida: la copia en el destino no coincide con el origen")

        return digest

    def _log_duplicate(self, item: SourceItem, digest: str, kept_dest_rel: str, prefix: str) -> None:
        self._rc_set(item.recon_key, "duplicado")
        self.summary.duplicates_skipped += 1
        self.summary.bytes_duplicate += item.size
        if self.state:
            self.state.register(
                item.rel_id,
                item.size,
                item.mtime_ns,
                digest,
                kept_dest_rel,
                simulated=self.config.dry_run and kept_dest_rel in self.state.simulated,
            )
        action = "se_omitiria_duplicado" if self.config.dry_run else "duplicado"
        self.log_csv(
            action,
            origin=item.rel_id,
            dest=kept_dest_rel,
            size=item.size,
            digest=digest,
            detail=f"{prefix} {kept_dest_rel}",
        )

    def _count_date_source(self, item: SourceItem, date_res: DateResult) -> None:
        # V2.22: solo se llama cuando el archivo quedó copiado (o se copiaría en la simulación)
        self._rc_set(item.recon_key, "copiado_otro" if item.kind == "otro" else "copiado_media")
        if item.kind != "otro" and date_res.dt is None:
            self.recon.no_date_files += 1
            self.recon.no_date_bytes += item.size
        if item.kind == "otro":
            label = SOURCE_LABELS["other"]
        elif date_res.dt is not None:
            label = SOURCE_LABELS.get(date_res.source, date_res.source)
        else:
            self.summary.no_date += 1
            label = f"Sin fecha (va a {self.config.unknown_folder_name})"
        self.summary.date_sources[label] = self.summary.date_sources.get(label, 0) + 1

    def _spool_sequential(self, item: SourceItem, tmp_dir: Path) -> tuple[Path, str]:
        """Lee UNA sola vez un miembro de .tar/.tgz a un .part en el destino y calcula su SHA-256.

        Ese .part sirve después para deduplicar y, si corresponde, se renombra como la copia final.
        Así no se vuelve a pedir el miembro al .tgz (lo que obligaría a gzip a descomprimir
        desde el principio del archivo).
        """
        _win_long_path(tmp_dir).mkdir(parents=True, exist_ok=True)
        self._tmp_counter += 1
        spool = tmp_dir / f"{self._tmp_counter:09d}.part"
        long_spool = _win_long_path(spool)
        sha = hashlib.sha256()
        written = 0
        try:
            with item.open_raw_stream() as src, open(long_spool, "wb") as dst:
                while True:
                    self.checkpoint()
                    chunk = src.read(COPY_CHUNK_SIZE)
                    if not chunk:
                        break
                    sha.update(chunk)
                    dst.write(chunk)
                    written += len(chunk)
            if written != item.size:
                raise OSError("el tamaño leído del comprimido no coincide con el declarado")
        except BaseException:
            try:
                os.remove(long_spool)
            except OSError:
                pass
            raise
        return spool, sha.hexdigest()

    def _process_pending(self, entry: PendingItem, tmp_dir: Path) -> None:
        spool: Optional[Path] = None
        digest: Optional[str] = None
        if entry.item.sequential_only and not self.config.dry_run:
            spool, digest = self._spool_sequential(entry.item, tmp_dir)
        try:
            self._process_pending_body(entry, tmp_dir, spool, digest)
        finally:
            if spool is not None:
                try:
                    os.remove(_win_long_path(spool))  # si ya se usó como copia final, no existe
                except OSError:
                    pass

    def _process_pending_body(
        self,
        entry: PendingItem,
        tmp_dir: Path,
        spool: Optional[Path],
        digest: Optional[str],
    ) -> None:
        assert self.state is not None
        item = entry.item
        date_res = entry.date_res
        cfg = self.config
        skip_hash = cfg.dry_run and cfg.fast_dry_run

        date_text = date_res.dt.strftime("%Y-%m-%d %H:%M:%S") if date_res.dt else ""
        source_text = (
            ""
            if item.kind == "otro"
            else (SOURCE_LABELS.get(date_res.source, date_res.source) if date_res.dt else "sin fecha")
        )

        if cfg.skip_duplicates and not skip_hash and (item.size in self.shared_sizes or item.size in self.state.sizes):
            if digest is None:
                digest = _item_hash(item, self.checkpoint)
            kept = self.state.find_dup(digest)
            if kept:
                self._log_duplicate(item, digest, kept, "duplicado de")
                return

        folder_abs = self.dest / entry.target_subdir
        stem = Path(item.filename).stem
        suffix = Path(item.filename).suffix
        attempt = 0

        while True:
            cand_name = item.filename if attempt == 0 else f"{stem}_{attempt}{suffix}"
            target = folder_abs / cand_name
            target_key = norm_text(str(target))
            long_target = _win_long_path(target)
            on_disk = long_target.exists()

            if not on_disk and target_key not in self.reserved:
                break

            if cfg.skip_duplicates and on_disk and not skip_hash and long_target.stat().st_size == item.size:
                if digest is None:
                    digest = _item_hash(item, self.checkpoint)
                dest_rel_existing = str(target.relative_to(self.dest))
                existing_hash = self.state.dest_hash.get(norm_text(dest_rel_existing)) or _file_hash(
                    target, self.checkpoint
                )
                if existing_hash == digest:
                    self._log_duplicate(item, digest, dest_rel_existing, "ya existía en el destino:")
                    return

            attempt += 1

        dest_rel = str(target.relative_to(self.dest))
        self.reserved.add(target_key)
        detail = entry.note
        if attempt:
            rename_msg = f"mismo nombre con otro contenido: renombrado a {target.name}"
            detail = "; ".join(x for x in (detail, rename_msg) if x)

        if cfg.dry_run:
            self.summary.copied += 1
            self.summary.bytes_copied += item.size
            self._count_date_source(item, date_res)
            if digest:
                self.state.register(item.rel_id, item.size, item.mtime_ns, digest, dest_rel, simulated=True)
            self.log_csv(
                "se_copiaria",
                origin=item.rel_id,
                dest=dest_rel,
                date=date_text,
                source=source_text,
                size=item.size,
                digest=digest or "",
                detail=detail,
            )
            log_line = (
                f"[SIMULADO] ({date_res.source}) -> {dest_rel}"
                if self.summary.copied <= 50 or self.summary.copied % 50 == 0
                else None
            )
            self.emit(
                ProgressUpdate(
                    phase="processing",
                    copied=self.summary.copied,
                    duplicates_skipped=self.summary.duplicates_skipped,
                    already_done=self.summary.already_done,
                    ignored=self.summary.ignored,
                    errors=self.summary.errors,
                    bytes_copied=self.summary.bytes_copied,
                    current_file=item.display_source,
                    log_line=log_line,
                )
            )
            return

        try:
            free = shutil.disk_usage(_win_long_path(self.dest)).free
            if free < item.size + MIN_FREE_BYTES:
                raise AbortRun(
                    f"Queda poco espacio en el destino ({_fmt_bytes(free)}). Liberá espacio y volvé "
                    "a correr: continúa donde quedó."
                )
        except OSError:
            pass

        state = self.state
        digest = self._copy_verified(
            item,
            target,
            tmp_dir,
            digest,
            date_res,
            prepared_tmp=spool,
            before_commit=lambda d: state.register(item.rel_id, item.size, item.mtime_ns, d, dest_rel),
        )
        if self._last_copy_note:
            detail = "; ".join(x for x in (detail, self._last_copy_note) if x)
        self.summary.copied += 1
        self.summary.bytes_copied += item.size
        self._count_date_source(item, date_res)
        self.log_csv(
            "copiado",
            origin=item.rel_id,
            dest=dest_rel,
            date=date_text,
            source=source_text,
            size=item.size,
            digest=digest,
            detail=detail,
        )
        log_line = (
            f"[COPIADO] ({date_res.source}) -> {dest_rel}"
            if self.summary.copied <= 50 or self.summary.copied % 50 == 0
            else None
        )
        self.emit(
            ProgressUpdate(
                phase="processing",
                copied=self.summary.copied,
                duplicates_skipped=self.summary.duplicates_skipped,
                already_done=self.summary.already_done,
                ignored=self.summary.ignored,
                errors=self.summary.errors,
                bytes_copied=self.summary.bytes_copied,
                current_file=item.display_source,
                log_line=log_line,
            )
        )

    def _record_processing_error(self, item: SourceItem, exc: BaseException) -> None:
        self._rc_set(item.recon_key, "error")
        self.summary.errors += 1
        self.consecutive_errors += 1
        detail = _diagnose_oserror(item.display_source, exc) if isinstance(exc, OSError) else str(exc)
        msg = f"Error con {item.display_source}: {detail}"
        self.summary.error_details.append(msg)
        self.log_csv("error", origin=item.rel_id, size=item.size, detail=detail)
        self.emit(
            ProgressUpdate(
                phase="processing",
                copied=self.summary.copied,
                duplicates_skipped=self.summary.duplicates_skipped,
                already_done=self.summary.already_done,
                ignored=self.summary.ignored,
                errors=self.summary.errors,
                bytes_copied=self.summary.bytes_copied,
                current_file=item.display_source,
                log_line=f"[ERROR] {msg}",
            )
        )
        if self.consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
            raise AbortRun(
                f"{MAX_CONSECUTIVE_ERRORS} errores seguidos: probablemente se desconectó el disco o se "
                "cortó el cable. Reconectá y volvé a correr: continúa donde quedó."
            )

    def _classify_jsons(self) -> None:
        """V2.22: cada JSON de Takeout que no se copia queda en una categoría y con su fila en el CSV."""
        used = self.index.used
        orphan_ids = {s.sidecar_id for s in self.index.unused_media_sidecars()}
        for key, rel_id in self._json_keys:
            entry = self._ledger.get(key)
            if entry is None or entry[0] != RECON_PENDING:
                continue
            if rel_id in used:
                entry[0] = "json_usado"
                self.log_csv("json_usado", origin=rel_id, size=entry[1], detail="metadatos usados para fecha/ubicación")
            elif rel_id in orphan_ids:
                entry[0] = "json_sin_media"
                if not self._orphans_logged:
                    self.log_csv("json_sin_archivo", origin=rel_id, size=entry[1], detail="no se encontró su foto/video")
            else:
                entry[0] = "json_otro"
                self.log_csv(
                    "json_otro",
                    origin=rel_id,
                    size=entry[1],
                    detail="no es de una foto/video (álbum, metadatos, sin fecha de toma); no se copia",
                )

    def _build_reconciliation(self) -> Reconciliation:
        rec = self.recon
        cut = self.summary.cancelled or bool(self.summary.aborted)
        rec.by_category = {}
        rec.ignored_by_ext = {}
        rec.unclassified = []
        for cat, size, ext, reason, rel_id in self._ledger.values():
            if cat == RECON_PENDING:
                if not cut:
                    rec.unclassified.append((rel_id, size))
                    continue
                cat = "sin_procesar"
            slot = rec.by_category.setdefault(cat, [0, 0])
            slot[0] += 1
            slot[1] += size
            if cat == "ignorado":
                ign = rec.ignored_by_ext.setdefault(ext, [0, 0, Counter()])
                ign[0] += 1  # type: ignore[operator]
                ign[1] += size  # type: ignore[operator]
                ign[2][reason or "sin motivo"] += 1  # type: ignore[index]
        return rec

    def _write_reconciliation_csv(self, rec: Reconciliation) -> None:
        if not self.summary.report_path:
            return
        path = self.summary.report_path.parent / f"conciliacion_{self.summary.report_path.stem}.csv"
        try:
            with open(_win_long_path(path), "w", newline="", encoding="utf-8-sig") as handle:
                w = csv.writer(handle, delimiter=";")
                w.writerow(["seccion", "concepto", "archivos", "bytes", "detalle"])
                w.writerow(["windows", "Archivos en el origen (Propiedades de Windows)", rec.physical_files, rec.physical_bytes, ""])
                w.writerow(["windows", "  de ellos comprimidos .zip/.tar/.tgz", rec.containers, rec.containers_bytes, ""])
                w.writerow(
                    ["windows", "  archivos dentro de los comprimidos", rec.container_members, rec.container_members_bytes, "descomprimidos"]
                )
                w.writerow(["windows", "  comprimidos que no se pudieron abrir", rec.containers_unreadable, "", ""])
                w.writerow(["windows", "  carpetas que no se pudieron leer", rec.unreadable_folders, "", "su contenido no está contado"])
                w.writerow(["analizados", "Archivos analizados (sueltos + contenido de comprimidos)", rec.expected_entries, rec.expected_bytes, ""])
                for key, label in RECON_CATEGORIES:
                    n, b = rec.by_category.get(key, [0, 0])
                    w.writerow(["categoria", label, n, b, key])
                    if key == "copiado_media":
                        w.writerow(["categoria", "  de esas, sin fecha", rec.no_date_files, rec.no_date_bytes, "ya incluidas arriba"])
                w.writerow(["categoria", "SIN CLASIFICAR", len(rec.unclassified), sum(sz for _, sz in rec.unclassified), ""])
                w.writerow(["total", "Suma de categorías", rec.total_files, rec.total_bytes, ""])
                w.writerow(
                    ["total", "Diferencia (analizados - suma)", rec.diff_files, rec.diff_bytes, "CUADRA" if rec.balanced else "NO CUADRA"]
                )
                for ext, (n, b, reasons) in sorted(rec.ignored_by_ext.items(), key=lambda kv: (-int(kv[1][0]), kv[0])):  # type: ignore[call-overload]
                    for reason, cnt in reasons.most_common():  # type: ignore[attr-defined]
                        w.writerow(["ignorado_por_extension", ext, cnt, "" if len(reasons) > 1 else b, reason])  # type: ignore[arg-type]
                for rel_id, size in rec.unclassified:
                    w.writerow(["sin_clasificar", rel_id, 1, size, ""])
            rec.csv_path = path
        except OSError as exc:
            self.emit(ProgressUpdate(phase="done", log_line=f"[AVISO] No se pudo escribir {path.name}: {exc}"))

    def _log_orphans(self) -> None:
        self._orphans_logged = True
        for sidecar in self.index.unused_media_sidecars():
            self.summary.orphan_json += 1
            self.log_csv(
                "json_sin_archivo",
                origin=sidecar.sidecar_id,
                detail=f"no se encontró el archivo '{sidecar.title}' en esa carpeta lógica",
            )

    def _geo_tz_note(self) -> str:
        return (
            f"{self.summary.geo_tz_missing:,} fotos con fecha del JSON de Google y ubicación usaron la hora "
            "de esta PC en vez de la del lugar (solo cambia el día en fotos de viaje cerca de medianoche). "
            "La app instala timezonefinder y tzdata sola al abrirse con internet "
            "(o a mano: pip install timezonefinder tzdata)."
        )

    def _write_summary(self, seconds: float, dup_audit: Optional[DuplicateAuditResult] = None) -> None:
        s = self.summary
        cfg = self.config
        lines = [
            f"RESUMEN {'DE LA SIMULACIÓN' if cfg.dry_run else 'DE LA COPIA'} — {APP_SIGNATURE}",
            f"Origen : {_show_path(self.source)}",
            f"Destino: {_show_path(self.dest)}",
            f"Duración: {seconds / 60:.1f} min",
            "",
        ]
        if s.aborted:
            lines += [f"*** CORRIDA INCOMPLETA: {s.aborted}", ""]
        elif s.cancelled:
            lines += ["*** PROCESO CANCELADO POR EL USUARIO (se puede reanudar)", ""]
        if s.final_state and not cfg.dry_run:
            lines.append(f"Estado: {RUN_STATE_TITLES.get(s.final_state, s.final_state)}")
            if s.status_txt_path:
                lines.append(f"  (queda anotado en el destino en '{s.status_txt_path.name}')")
            lines.append("")
        if s.archived_previous_path:
            lines += [
                f"El ordenamiento anterior (otras opciones) se movió a '{s.archived_previous_path.name}'.",
                "  Podés borrar esa carpeta cuando confirmes que este quedó COMPLETO.",
                "",
            ]

        lines += [
            f"{'Se copiarían' if cfg.dry_run else 'Copiados'}: {s.copied:,} ({_fmt_bytes(s.bytes_copied)})",
            f"  de los cuales sin fecha (carpeta {cfg.unknown_folder_name}): {s.no_date:,}  (ya incluidos en el número de arriba)",
            f"Duplicados omitidos: {s.duplicates_skipped:,} ({_fmt_bytes(s.bytes_duplicate)} ahorrados)",
            f"Ya copiados en corridas anteriores: {s.already_done:,}",
            f"Ignorados (basura / otros no incluidos): {s.ignored:,}",
            f"JSON de Takeout omitidos al copiar: {s.ignored_json:,}",
            f"Errores: {s.errors:,}",
            f"JSON de Google sin archivo asociado: {s.orphan_json:,}",
            f"Otros JSON no usados (álbumes, etc.): {self.scan_json_other:,}",
            f"Fechas internas vs JSON que difieren: {s.discrepancies:,}",
            f"Copias sin fecha interna a las que se les escribió la fecha (EXIF): {s.exif_dates_written:,}",
            f"Copias sin GPS a las que se les escribió la ubicación del JSON (EXIF): {s.exif_gps_written:,}",
            "",
            "De dónde salió la fecha:",
        ]
        for label, count in sorted(s.date_sources.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  {count:>8,}  {label}")
        if dup_audit and dup_audit.total_duplicates > 0:
            lines += ["", "Desglose de duplicados:"]
            for rel_label, (cnt, b_saved) in dup_audit.by_relation.items():
                lines.append(f"  {cnt:>8,}  {rel_label} ({_fmt_bytes(b_saved)})")
            lines += ["", "  Por extensión (top 6):"]
            for ext_label, (cnt, b_saved) in list(dup_audit.by_extension.items())[:6]:
                lines.append(f"  {cnt:>8,}  {ext_label} ({_fmt_bytes(b_saved)})")
            lines += ["", "  Carpetas origen con más duplicados omitidos (top 8):"]
            for folder_label, (cnt, b_saved) in list(dup_audit.by_origin_folder.items())[:8]:
                lines.append(f"  {cnt:>8,}  {folder_label} ({_fmt_bytes(b_saved)})")
            if dup_audit.pairs_csv_path:
                lines.append(f"  Pares detallados CSV : {dup_audit.pairs_csv_path.name}")
            if dup_audit.detail_txt_path:
                lines.append(f"  Informe duplicados TXT: {dup_audit.detail_txt_path.name}")
        if s.reconciliation is not None:
            lines += [""] + reconciliation_lines(s.reconciliation, cfg.dry_run, cfg.unknown_folder_name)
        if s.ignored_reasons and s.reconciliation is None:
            lines += ["", "Ignorados por motivo:"]
            for reason, count in Counter(s.ignored_reasons).most_common(40):
                lines.append(f"  {count:>8,}  {reason}")
        if cfg.dry_run and cfg.fast_dry_run:
            lines += ["", "Simulación rápida: los duplicados NO se calcularon."]
        if s.geo_tz_missing:
            lines += ["", "Nota: " + self._geo_tz_note()]
        if s.error_details:
            lines += ["", "Primeros errores:"]
            lines += [f"  * {err}" for err in s.error_details[:20]]
        lines += ["", f"Detalle archivo por archivo: {s.report_path.name if s.report_path else ''}"]

        s.summary_lines = lines
        if s.summary_path:
            try:
                with open(_win_long_path(s.summary_path), "w", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
            except OSError:
                pass

    def _write_run_status(self, state: str, reason: str = "") -> None:
        """V2.21: deja en la raíz del destino cómo quedó la corrida (TXT legible + JSON).

        Se escribe "en_curso" al arrancar y se reemplaza al final. Si la app se cierra de golpe,
        queda "en_curso" con el nombre !ORDENAMIENTO_SIN_TERMINAR.txt y la próxima corrida lo detecta.
        Nunca corta la corrida: si no se puede escribir, se avisa en el log y se sigue.
        """
        if self.config.dry_run:
            return
        s = self.summary
        cfg = self.config
        finished_at = None if state == "en_curso" else datetime.now()
        counts = {
            "copiados": s.copied,
            "bytes_copiados": s.bytes_copied,
            "ya_copiados_antes": s.already_done,
            "duplicados_omitidos": s.duplicates_skipped,
            "sin_fecha": s.no_date,
            "ignorados": s.ignored,
            "errores": s.errors,
        }
        record: dict[str, object] = {
            "estado": state,
            "detalle": reason,
            "inicio": self._started_at.isoformat(timespec="seconds"),
            "fin": finished_at.isoformat(timespec="seconds") if finished_at else None,
            "version": APP_VERSION,
            "origen": str(self.source),
            "destino": str(self.dest),
            "opciones": resume_options_of(cfg),
            "resultado": counts,
            "resumen": s.summary_path.name if s.summary_path else None,
            "registro_csv": s.report_path.name if s.report_path else None,
            "corridas_anteriores": self._status_history[-RUN_HISTORY_MAX:],
        }
        rec = s.reconciliation
        if rec is not None and state != "en_curso":
            record["conciliacion"] = {
                "archivos_origen_windows": rec.physical_files,
                "bytes_origen_windows": rec.physical_bytes,
                "comprimidos": rec.containers,
                "archivos_dentro_de_comprimidos": rec.container_members,
                "archivos_analizados": rec.expected_entries,
                "por_categoria": {k: rec.by_category.get(k, [0, 0])[0] for k, _ in RECON_CATEGORIES},
                "sin_clasificar": len(rec.unclassified),
                "cuadra": rec.balanced,
            }
        title = RUN_STATE_TITLES.get(state, state.upper())
        bar = "=" * 64
        explain = {
            "en_curso": [
                "El ordenamiento empezó y todavía no terminó.",
                "Si ahora NO hay ninguna copia corriendo, se cortó de golpe (cierre forzado, corte",
                "de luz, disco desconectado). Volvé a correr la app con el mismo origen y este",
                "destino: sigue donde quedó sin duplicar nada.",
            ],
            "cancelado": [
                "Se canceló antes de terminar: FALTAN archivos por copiar.",
                "Volvé a correr la app con el mismo origen y este destino para terminarlo.",
            ],
            "detenido": [
                "Se detuvo antes de terminar por un problema: FALTAN archivos por copiar.",
                "Solucioná el problema y volvé a correr la app sobre este destino para terminarlo.",
            ],
            "completo": [
                "El ordenamiento terminó bien: se recorrió todo el origen.",
            ],
            "completo_con_errores": [
                "Se recorrió todo el origen, pero algunos archivos no se pudieron copiar.",
                "Mirá 'Errores' abajo y el detalle en el registro CSV.",
            ],
        }.get(state, [])
        lines = [bar, f"  ESTADO DEL ORDENAMIENTO: {title}", bar, ""] + explain
        if reason:
            lines += ["", f"Motivo: {reason}"]
        lines += [
            "",
            f"Inicio : {self._started_at.strftime('%d/%m/%Y %H:%M:%S')}",
            f"Fin    : {finished_at.strftime('%d/%m/%Y %H:%M:%S') if finished_at else '(todavía no terminó)'}",
            f"App    : {APP_SIGNATURE}",
            f"Origen : {_show_path(self.source)}",
            f"Destino: {_show_path(self.dest)}",
            "",
            "Resultado de esta corrida" + (" (hasta ahora)" if state == "en_curso" else "") + ":",
            f"  Copiados                         : {s.copied:,} ({_fmt_bytes(s.bytes_copied)})",
            f"  Ya copiados en corridas anteriores: {s.already_done:,}",
            f"  Duplicados omitidos              : {s.duplicates_skipped:,}",
            f"    de esos, sin fecha ({cfg.unknown_folder_name}): {s.no_date:,}",
            f"  Ignorados                        : {s.ignored:,}",
            f"  Errores                          : {s.errors:,}",
        ]
        if rec is not None and state != "en_curso":
            lines += ["", reconciliation_short(rec)]
        lines += [
            "",
            "Opciones usadas:",
        ]
        for name, value in resume_options_of(cfg).items():
            lines.append(f"  - {RESUME_OPTION_LABELS[name]}: {_fmt_option_value(value)}")
        if s.summary_path or s.report_path:
            lines += ["", "Detalle:"]
            if s.summary_path:
                lines.append(f"  Resumen completo : {s.summary_path.name}")
            if s.report_path:
                lines.append(f"  Archivo por archivo: {s.report_path.name}")
        if self._status_history:
            lines += ["", f"Corridas anteriores sobre este destino ({len(self._status_history)}):"]
            for prev in self._status_history[-10:]:
                res = prev.get("resultado") if isinstance(prev.get("resultado"), dict) else {}
                lines.append(
                    f"  {prev.get('inicio', '?')}  {RUN_STATE_TITLES.get(str(prev.get('estado')), prev.get('estado'))}"
                    f"  (copiados: {res.get('copiados', '?')})"
                )
        lines += ["", "Este archivo lo escribe la app al empezar y lo actualiza al terminar."]

        txt_name = _status_txt_name(state)
        try:
            _atomic_write_text(self.dest / RUN_STATUS_JSON, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
            _atomic_write_text(self.dest / txt_name, "\n".join(lines) + "\n", encoding="utf-8-sig")
            for other in set(RUN_STATUS_TXT.values()) - {txt_name}:
                try:
                    os.remove(_win_long_path(self.dest / other))
                except FileNotFoundError:
                    pass
            s.status_txt_path = self.dest / txt_name
        except OSError as exc:
            self.emit(
                ProgressUpdate(
                    phase="scanning",
                    log_line=f"[AVISO] No se pudo escribir {txt_name} en el destino: {exc}",
                )
            )

    def _resolve_date(self, item: SourceItem) -> DateResult:
        cfg = self.config
        sidecar: Optional[Sidecar] = None
        how = ""
        if item.kind != "otro":
            sidecar, how = self.index.find(item.filename, item.rel_parent_parts, item.container_parent)
        # V2.18: guardar la ubicación del JSON emparejado para escribirla en la copia de la foto
        if item.kind == "foto" and sidecar is not None and sidecar.lat is not None and sidecar.lon is not None:
            self._gps_by_item[item.rel_id] = (sidecar.lat, sidecar.lon, sidecar.alt)
        result = resolve_file_date(
            filename=item.filename,
            kind=item.kind,
            open_stream=item.open_stream,
            sidecar=sidecar,
            sidecar_how=how,
            fs_timestamp=item.mtime_ns / 1e9 if item.mtime_ns else None,
            prefer_json_over_exif=cfg.prefer_json_over_exif,
            use_filename_date=cfg.use_filename_date,
            use_fs_fallback=cfg.use_fs_fallback,
            utc_offset_hours=cfg.utc_offset_hours,
            time_zone=cfg.time_zone,
            use_geo_timezone=cfg.use_geo_timezone,
        )
        if (
            self._geo_tz_ok is False
            and sidecar is not None
            and sidecar.lat is not None
            and sidecar.lon is not None
            and result.source.startswith("takeout_json")
        ):
            self.summary.geo_tz_missing += 1
        return result

    def _date_edited_from_originals(
        self,
        pending: list[PendingItem],
        candidates: list[SourceItem],
        resolved: dict[str, DateResult],
    ) -> None:
        """V2.15: se copian la original y la '-edited'; si la editada no tiene fecha confiable
        propia, toma la de la original (misma carpeta lógica de Takeout, aunque esté en otra parte).
        """
        edited = [
            entry
            for entry in pending
            if entry.item.kind != "otro"
            and not entry.date_res.strong
            and edited_original_name(entry.item.filename)
        ]
        if not edited:
            return

        by_name: dict[tuple[str, str], list[SourceItem]] = {}
        for item in candidates:
            if item.kind == "otro":
                continue
            key = (logical_folder(item.rel_parent_parts), norm_text(item.filename))
            by_name.setdefault(key, []).append(item)

        for entry in edited:
            item = entry.item
            orig_name = edited_original_name(item.filename) or ""
            options = by_name.get((logical_folder(item.rel_parent_parts), norm_text(orig_name)))
            if not options:
                continue
            original = next((o for o in options if o.container_parent == item.container_parent), options[0])
            orig_date = resolved.get(original.rel_id)
            if orig_date is None:
                # La original pudo haberse copiado en una corrida anterior: se vuelve a leer su fecha.
                try:
                    orig_date = self._resolve_date(original)
                except Exception:
                    continue
                resolved[original.rel_id] = orig_date
            if orig_date.dt is None or not orig_date.strong:
                continue
            msg = f"versión editada: fecha tomada de la original {original.filename}"
            note = "; ".join(x for x in (entry.date_res.note, msg) if x)
            entry.date_res = DateResult(orig_date.dt, "edited_original", strong=True, note=note)
            entry.note = note
            entry.target_subdir = self._format_subdir(item, entry.date_res)

    def _run_inner(self, tmp_dir: Path) -> None:
        cfg = self.config
        self.state = ResumeState(self.dest, cfg.dry_run)
        if not cfg.dry_run:
            shutil.rmtree(_win_long_path(tmp_dir), ignore_errors=True)

        mode_msg = (
            "SIMULACIÓN: no se copia ningún archivo multimedia ni se modifica el estado."
            if cfg.dry_run
            else "COPIA: tus archivos originales no se modifican ni se eliminan."
        )
        self.emit(ProgressUpdate(phase="scanning", log_line=f"{mode_msg} [{APP_SIGNATURE}]"))
        # V2.19: el aviso de timezonefinder ya no sale siempre al arrancar. Se cuenta cuántas
        # fotos lo necesitaban de verdad (JSON con ubicación) y se informa una vez al final.
        self._geo_tz_ok = (not cfg.use_geo_timezone) or geo_timezone_available()
        if self.state.done:
            self.emit(
                ProgressUpdate(
                    phase="scanning",
                    log_line=f"Estado previo encontrado: {len(self.state.done):,} archivos ya registrados.",
                )
            )
        if self._option_changes:
            head = (
                "[AVISO] La simulación usa opciones distintas a las de la copia empezada en este destino"
                if cfg.dry_run
                else "[AVISO] Se reanuda con opciones distintas (confirmado); los archivos ya copiados quedan como están"
            )
            self.emit(ProgressUpdate(phase="scanning", log_line=f"{head}: " + "; ".join(self._option_changes)))
        if not cfg.dry_run:
            current = resume_options_of(cfg)
            if _read_saved_options(self.dest) != current:
                self.state.save_options(current)

        if _win_long_path(self.source).is_file():
            media: list[SourceItem] = []
            others: list[SourceItem] = []
            self._rc_container(_win_long_path(self.source).stat().st_size)
            self._scan_archive(self.source, Path(self.source.name), (), media, others)
        else:
            media, others = self._scan_directory()

        candidates = list(media)
        if cfg.include_other_files:
            candidates.extend(others)
        else:
            for item in others:
                self.summary.ignored_other += 1
                ext = media_ext(item.filename) or "(sin extensión)"
                self.summary.ignored += 1
                reason = f"extensión no incluida ({ext})"
                self._rc_set(item.recon_key, "ignorado", reason)
                self.summary.ignored_reasons[reason] = self.summary.ignored_reasons.get(reason, 0) + 1
                self.log_csv("ignorado", origin=item.rel_id, size=item.size, detail=reason)

        self.summary.total_found = len(candidates)
        self.emit(
            ProgressUpdate(
                phase="scanning",
                processed=len(candidates),
                total=len(candidates),
                ignored=self.summary.ignored,
                errors=self.summary.errors,
                log_line=(
                    f"Análisis inicial: {len(media):,} fotos/videos, {len(others):,} otros archivos, "
                    f"{len(self.index.all):,} JSON de metadatos."
                ),
            )
        )
        self._report_space(sum(item.size for item in candidates))

        size_counts = Counter(item.size for item in candidates)
        self.shared_sizes = {sz for sz, cnt in size_counts.items() if cnt > 1}

        # Fase A: resolver sidecars y fechas
        pending: list[PendingItem] = []
        resolved: dict[str, DateResult] = {}
        total_cand = len(candidates)
        for idx, item in enumerate(candidates, start=1):
            if self.should_stop():
                raise AbortRun("Cancelado por el usuario.")

            if idx == 1 or idx % 200 == 0 or idx == total_cand:
                self.emit(
                    ProgressUpdate(
                        phase="resolving",
                        processed=idx,
                        total=total_cand,
                        copied=self.summary.copied,
                        duplicates_skipped=self.summary.duplicates_skipped,
                        already_done=self.summary.already_done,
                        ignored=self.summary.ignored,
                        errors=self.summary.errors,
                        current_file=item.display_source,
                    )
                )

            done_dest = self.state.is_done(item.rel_id, item.size, item.mtime_ns)
            if done_dest:
                self.summary.already_done += 1
                self._rc_set(item.recon_key, "ya_copiado")
                if item.kind != "otro":
                    # V2.22: marcar su JSON como usado; si no, al reanudar se contaba como "sin archivo"
                    self.index.find(item.filename, item.rel_parent_parts, item.container_parent)
                self.log_csv(
                    "ya_copiado",
                    origin=item.rel_id,
                    dest=done_dest,
                    size=item.size,
                    detail="ya procesado en una corrida anterior",
                )
                continue

            try:
                date_res = self._resolve_date(item)
                resolved[item.rel_id] = date_res
            except Exception as exc:
                self.summary.errors += 1
                self._rc_set(item.recon_key, "error")
                detail = _diagnose_oserror(item.display_source, exc) if isinstance(exc, OSError) else str(exc)
                msg = f"Error con {item.display_source}: {detail}"
                self.summary.error_details.append(msg)
                self.log_csv("error", origin=item.rel_id, size=item.size, detail=detail)
                self.emit(
                    ProgressUpdate(
                        phase="resolving",
                        processed=idx,
                        total=total_cand,
                        errors=self.summary.errors,
                        current_file=item.display_source,
                        log_line=f"[ERROR] {msg}",
                    )
                )
                continue

            if "difieren" in date_res.note:
                self.summary.discrepancies += 1

            subdir = self._format_subdir(item, date_res)
            pending.append(
                PendingItem(item=item, date_res=date_res, target_subdir=subdir, note=date_res.note, scan_order=idx)
            )

        self._date_edited_from_originals(pending, candidates, resolved)
        if self.summary.geo_tz_missing:
            self.emit(
                ProgressUpdate(
                    phase="resolving",
                    already_done=self.summary.already_done,
                    ignored=self.summary.ignored,
                    errors=self.summary.errors,
                    log_line="[INFO] " + self._geo_tz_note(),
                )
            )

        # Fase B: primero los que tienen fecha para que una copia sin fecha no gane por hash.
        # Orden alfabético por ruta, salvo dentro de cada .tar/.tgz: ahí se respeta el orden
        # físico del comprimido para no forzar a gzip a descomprimir desde el principio.
        def _phase_b_key(entry: PendingItem) -> tuple[int, str, int]:
            dated = 0 if entry.date_res.dt else 1
            if entry.item.sequential_only:
                return (dated, entry.item.rel_id.split("::", 1)[0] + "::", entry.scan_order)
            return (dated, entry.item.rel_id, 0)

        pending.sort(key=_phase_b_key)
        total_pend = len(pending)
        self.emit(
            ProgressUpdate(
                phase="processing",
                processed=0,
                total=max(1, total_pend),
                already_done=self.summary.already_done,
                ignored=self.summary.ignored,
                errors=self.summary.errors,
                log_line=f"Procesando {total_pend:,} archivos pendientes...",
            )
        )

        for idx, entry in enumerate(pending, start=1):
            if self.should_stop():
                raise AbortRun("Cancelado por el usuario.")
            try:
                self._process_pending(entry, tmp_dir)
                self.consecutive_errors = 0
            except AbortRun:
                raise
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise AbortRun(
                        "Se llenó el disco de destino. Liberá espacio y volvé a correr: continúa donde quedó."
                    )
                self._record_processing_error(entry.item, exc)
            except Exception as exc:
                self._record_processing_error(entry.item, exc)

            if idx % 50 == 0 or idx == total_pend:
                self.emit(
                    ProgressUpdate(
                        phase="processing",
                        processed=idx,
                        total=total_pend,
                        copied=self.summary.copied,
                        duplicates_skipped=self.summary.duplicates_skipped,
                        already_done=self.summary.already_done,
                        ignored=self.summary.ignored,
                        errors=self.summary.errors,
                        bytes_copied=self.summary.bytes_copied,
                        current_file=entry.item.display_source,
                    )
                )

        self._log_orphans()

    def run(self) -> OrganizerSummary:
        if not _win_long_path(self.source).exists():
            raise FileNotFoundError(f"No existe el origen: {self.source}")
        if _win_long_path(self.source).is_file():
            if not _is_supported_archive(self.source):
                raise ValueError(
                    f"El archivo origen no es una carpeta ni un archivo .zip/.tgz/.tar.gz: {self.source}"
                )
        else:
            if self.source == self.dest or _is_relative_to(self.dest, self.source):
                raise ValueError("La carpeta destino debe estar fuera de la carpeta de origen.")

        if self.config.time_zone and get_zone(self.config.time_zone) is None:
            raise ValueError(
                f"Zona horaria desconocida: {self.config.time_zone!r}. Usá un nombre como "
                "'America/Argentina/Buenos_Aires' (en Windows hace falta: pip install tzdata)."
            )

        # V2.15: antes de crear o escribir nada, ver si se reanuda con otras opciones.
        option_changes = check_resume_options(self.config)
        if option_changes and not self.config.dry_run and self.config.archive_previous:
            # V2.21: empezar de cero sin mezclar formatos: lo anterior va a "_Ordenamiento_anterior_..."
            archived = archive_previous_run(self.dest, self.source, option_changes)
            self.summary.archived_previous_path = archived
            if archived is not None:
                self.emit(
                    ProgressUpdate(
                        phase="scanning",
                        log_line=(
                            "Se empieza de cero: el ordenamiento anterior (otras opciones) se movió a "
                            f"'{archived.name}' dentro del destino. Tus originales no se tocaron."
                        ),
                    )
                )
            option_changes = []
        elif option_changes and not self.config.dry_run and not self.config.allow_changed_options:
            raise ResumeOptionsChanged(option_changes)
        self._option_changes = option_changes

        _win_long_path(self.dest).mkdir(parents=True, exist_ok=True)
        self._started_at = datetime.now()
        if not self.config.dry_run:
            prev_status = read_run_status(self.dest)
            if prev_status:
                hist = prev_status.get("corridas_anteriores")
                self._status_history = [h for h in hist if isinstance(h, dict)] if isinstance(hist, list) else []
                self._status_history.append(
                    {k: prev_status.get(k) for k in ("estado", "inicio", "fin", "version", "resultado")}
                )
                if prev_status.get("estado") == "en_curso":
                    self.summary.previous_run_cut = str(prev_status.get("inicio") or "")
                    self.emit(
                        ProgressUpdate(
                            phase="scanning",
                            log_line=(
                                "[AVISO] La corrida anterior sobre este destino (empezada "
                                f"{prev_status.get('inicio')}) se cortó de golpe sin terminar. "
                                "Se sigue desde donde quedó."
                            ),
                        )
                    )
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        prefix = "simulacion" if self.config.dry_run else "registro"
        self.summary.report_path = self.dest / f"{prefix}_{stamp}.csv"
        self.summary.summary_path = self.dest / f"resumen_{prefix}_{stamp}.txt"
        tmp_dir = self.dest / TMP_DIR

        started = time.time()
        self._write_run_status("en_curso")
        try:
            self._run_with_report(tmp_dir)
        except BaseException as exc:
            # V2.21: un error inesperado también queda anotado en el destino como "sin terminar"
            self.summary.final_state = "detenido"
            self._write_run_status("detenido", f"Error inesperado: {exc}")
            raise

        return self._finish(started)

    def _run_with_report(self, tmp_dir: Path) -> None:
        try:
            with open(_win_long_path(self.summary.report_path), "w", newline="", encoding="utf-8-sig") as handle:
                self._log_handle = handle
                self.writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, delimiter=";")
                self.writer.writeheader()
                try:
                    self._run_inner(tmp_dir)
                except AbortRun as stop:
                    if self.should_stop():
                        self.summary.cancelled = True
                    else:
                        self.summary.aborted = str(stop)
                except KeyboardInterrupt:
                    self.summary.aborted = "Interrumpido por el usuario (Ctrl+C). Se puede reanudar."
                finally:
                    try:
                        self._classify_jsons()
                    except Exception:
                        pass
                    if self.state:
                        self.state.close()
                    handle.flush()
        finally:
            self.pool.close_all()
            self._log_handle = None
            self.writer = None

        if not self.config.dry_run:
            shutil.rmtree(_win_long_path(tmp_dir), ignore_errors=True)

    def _finish(self, started: float) -> OrganizerSummary:
        dup_audit: Optional[DuplicateAuditResult] = None
        if self.summary.duplicates_skipped > 0 and self.summary.report_path:
            try:
                dup_audit = audit_duplicates_from_csv(self.summary.report_path, write_files=True)
                self.summary.duplicates_csv_path = dup_audit.pairs_csv_path
                self.summary.duplicates_txt_path = dup_audit.detail_txt_path
            except Exception:
                dup_audit = None

        s = self.summary
        if s.cancelled:
            s.final_state = "cancelado"
        elif s.aborted:
            s.final_state = "detenido"
        else:
            s.final_state = "completo_con_errores" if s.errors else "completo"
        if not self.config.dry_run:
            # se anota antes del resumen para que el resumen pueda nombrar el archivo de estado
            s.status_txt_path = self.dest / _status_txt_name(s.final_state)
        s.reconciliation = self._build_reconciliation()
        self._write_reconciliation_csv(s.reconciliation)
        self._write_summary(time.time() - started, dup_audit=dup_audit)
        self._write_run_status(s.final_state, s.aborted or ("Cancelado por el usuario." if s.cancelled else ""))
        final_phase = "cancelled" if self.summary.cancelled else ("aborted" if self.summary.aborted else "done")
        final_msg = (
            "Proceso cancelado por el usuario."
            if self.summary.cancelled
            else (f"Proceso detenido: {self.summary.aborted}" if self.summary.aborted else "Proceso finalizado.")
        )
        self.emit(
            ProgressUpdate(
                phase=final_phase,
                processed=self.summary.total_found,
                total=max(1, self.summary.total_found),
                copied=self.summary.copied,
                duplicates_skipped=self.summary.duplicates_skipped,
                already_done=self.summary.already_done,
                ignored=self.summary.ignored,
                errors=self.summary.errors,
                bytes_copied=self.summary.bytes_copied,
                log_line=final_msg,
            )
        )
        return self.summary


def _origin_basename(origin: str) -> str:
    inner = origin.split("::", 1)[-1]
    return os.path.basename(inner.replace("\\", "/"))


def _origin_folder_label(origin: str) -> str:
    if "::" in origin:
        arc, inner = origin.split("::", 1)
        parent = os.path.dirname(inner.replace("\\", "/"))
        return f"{arc}::{parent or '.'}"
    parent = os.path.dirname(origin)
    return parent or "(raíz)"


def _classify_dup_relation(skipped_origin: str, kept_origin: str) -> str:
    if kept_origin == "(en destino previo)":
        return "contra archivo ya existente en destino"
    s_arc_mode = "::" in skipped_origin
    k_arc_mode = "::" in kept_origin
    if s_arc_mode != k_arc_mode:
        return "archivo comprimido (.zip/.tgz) vs carpeta descomprimida"
    if s_arc_mode and k_arc_mode:
        s_arc = skipped_origin.split("::", 1)[0]
        k_arc = kept_origin.split("::", 1)[0]
        if s_arc != k_arc:
            return "entre dos archivos .zip/.tgz distintos"
        return "dentro del mismo .zip/.tgz (distintas carpetas/álbumes)"
    s_dir = os.path.dirname(skipped_origin.replace("/", os.sep))
    k_dir = os.path.dirname(kept_origin.replace("/", os.sep))
    if norm_text(s_dir) == norm_text(k_dir):
        return "dentro de la misma carpeta"
    return "entre carpetas / álbumes distintos"


def audit_duplicates_from_csv(csv_path: Path, write_files: bool = True) -> DuplicateAuditResult:
    """Analiza un CSV de simulación o registro y genera un desglose auditable de duplicados."""
    resolved = csv_path.expanduser().resolve()
    long_csv = _win_long_path(resolved)
    if not long_csv.is_file():
        raise FileNotFoundError(f"No se encontró el archivo CSV: {resolved}")

    origin_by_dest: dict[str, str] = {}
    origin_by_hash: dict[str, str] = {}
    raw_dups: list[tuple[str, str, int, str]] = []

    with open(long_csv, "r", newline="", encoding="utf-8-sig") as handle:
        first_line = handle.readline()
        delimiter = ";" if first_line.count(";") >= first_line.count(",") else ","
        handle.seek(0)
        reader = csv.DictReader(handle, delimiter=delimiter)
        for row in reader:
            action = (row.get("accion") or "").strip()
            origen = row.get("origen") or ""
            destino = row.get("destino") or ""
            sha = row.get("sha256") or ""
            if action in ("se_copiaria", "copiado", "ya_copiado"):
                if destino:
                    origin_by_dest[destino] = origen
                if sha:
                    origin_by_hash.setdefault(sha, origen)
            elif action in ("se_omitiria_duplicado", "duplicado"):
                try:
                    size = int(row.get("tamano_bytes") or 0)
                except ValueError:
                    size = 0
                raw_dups.append((origen, destino, size, sha))

    pairs: list[DuplicatePair] = []
    rel_acc: dict[str, list[int]] = {}
    ext_acc: dict[str, list[int]] = {}
    folder_acc: dict[str, list[int]] = {}
    unique_hashes: set[str] = set()
    same_name_count = 0
    different_name_count = 0
    total_bytes = 0

    for skipped_origin, kept_dest, size, sha in raw_dups:
        kept_origin = (
            origin_by_dest.get(kept_dest)
            or (origin_by_hash.get(sha) if sha else None)
            or "(en destino previo)"
        )
        relation = _classify_dup_relation(skipped_origin, kept_origin)
        ext = media_ext(_origin_basename(skipped_origin)) or "(sin extensión)"
        folder_label = _origin_folder_label(skipped_origin)

        if sha:
            unique_hashes.add(sha)
        total_bytes += size

        if kept_origin != "(en destino previo)":
            if norm_text(_origin_basename(skipped_origin)) == norm_text(_origin_basename(kept_origin)):
                same_name_count += 1
            else:
                different_name_count += 1

        for acc, key in ((rel_acc, relation), (ext_acc, ext), (folder_acc, folder_label)):
            bucket = acc.setdefault(key, [0, 0])
            bucket[0] += 1
            bucket[1] += size

        pairs.append(
            DuplicatePair(
                size=size,
                ext=ext,
                relation=relation,
                skipped_origin=skipped_origin,
                kept_origin=kept_origin,
                kept_dest=kept_dest,
                sha256=sha,
            )
        )

    def _sorted_dict(acc: dict[str, list[int]]) -> dict[str, tuple[int, int]]:
        return {
            k: (v[0], v[1])
            for k, v in sorted(acc.items(), key=lambda kv: (-kv[1][1], -kv[1][0], kv[0]))
        }

    by_relation = _sorted_dict(rel_acc)
    by_extension = _sorted_dict(ext_acc)
    by_origin_folder = _sorted_dict(folder_acc)
    pairs.sort(key=lambda p: (-p.size, p.skipped_origin))
    top_heaviest = pairs[:30]

    report_lines: list[str] = [
        f"AUDITORÍA DE DUPLICADOS — {APP_SIGNATURE}",
        f"Archivo analizado: {_show_path(resolved)}",
        f"Total de duplicados omitidos: {len(pairs):,} ({_fmt_bytes(total_bytes)} ahorrados)",
        f"Hashes SHA-256 únicos repetidos: {len(unique_hashes):,}",
        f"Con el mismo nombre de archivo: {same_name_count:,}  |  Con distinto nombre: {different_name_count:,}",
    ]

    if "archivo comprimido (.zip/.tgz) vs carpeta descomprimida" in by_relation:
        cnt_z, bytes_z = by_relation["archivo comprimido (.zip/.tgz) vs carpeta descomprimida"]
        report_lines += [
            "",
            f"ATENCIÓN: {cnt_z:,} duplicados ({_fmt_bytes(bytes_z)}) provienen de tener archivos .zip/.tgz "
            "junto con sus carpetas ya descomprimidas en el mismo origen.",
        ]

    if pairs:
        report_lines += ["", "Desglose por tipo de relación:"]
        for rel_label, (cnt, b_saved) in by_relation.items():
            report_lines.append(f"  {cnt:>8,}  {rel_label} ({_fmt_bytes(b_saved)})")

        report_lines += ["", "Desglose por extensión:"]
        for ext_label, (cnt, b_saved) in by_extension.items():
            report_lines.append(f"  {cnt:>8,}  {ext_label} ({_fmt_bytes(b_saved)})")

        report_lines += ["", "Top 25 carpetas origen con más duplicados omitidos:"]
        for folder_label, (cnt, b_saved) in list(by_origin_folder.items())[:25]:
            report_lines.append(f"  {cnt:>8,}  {folder_label} ({_fmt_bytes(b_saved)})")

        report_lines += ["", "Top 30 duplicados más pesados (omitido vs conservado):"]
        for idx, pair in enumerate(top_heaviest, start=1):
            report_lines.append(f"  {idx:>2}. [{_fmt_bytes(pair.size)}] ({pair.relation})")
            report_lines.append(f"      Omitido   : {pair.skipped_origin}")
            report_lines.append(f"      Conservado: {pair.kept_origin} -> {pair.kept_dest}")
            report_lines.append(f"      SHA-256   : {pair.sha256}")
    else:
        report_lines += ["", "No se registraron archivos duplicados en este CSV."]

    detail_txt_path: Optional[Path] = None
    pairs_csv_path: Optional[Path] = None
    if write_files and pairs:
        detail_txt_path = resolved.parent / f"duplicados_detalle_{resolved.stem}.txt"
        pairs_csv_path = resolved.parent / f"duplicados_pares_{resolved.stem}.csv"

        with open(_win_long_path(detail_txt_path), "w", encoding="utf-8") as txt_f:
            txt_f.write("\n".join(report_lines) + "\n")

        with open(_win_long_path(pairs_csv_path), "w", newline="", encoding="utf-8-sig") as csv_f:
            writer = csv.writer(csv_f, delimiter=";")
            writer.writerow([
                "Tamano_MB",
                "Tamano_Bytes",
                "Extension",
                "Tipo_Duplicado",
                "Origen_Omitido",
                "Origen_Conservado",
                "Destino_Conservado",
                "SHA256",
            ])
            for pair in pairs:
                writer.writerow([
                    f"{pair.size / (1024 * 1024):.2f}",
                    pair.size,
                    pair.ext,
                    pair.relation,
                    pair.skipped_origin,
                    pair.kept_origin,
                    pair.kept_dest,
                    pair.sha256,
                ])

        report_lines += [
            "",
            f"Detalle TXT guardado en: {detail_txt_path.name}",
            f"Pares CSV ordenados por tamaño: {pairs_csv_path.name}",
        ]
        with open(_win_long_path(detail_txt_path), "w", encoding="utf-8") as txt_f:
            txt_f.write("\n".join(report_lines) + "\n")

    return DuplicateAuditResult(
        source_csv=resolved,
        total_duplicates=len(pairs),
        total_bytes_saved=total_bytes,
        unique_hashes=len(unique_hashes),
        same_name_count=same_name_count,
        different_name_count=different_name_count,
        by_relation=by_relation,
        by_extension=by_extension,
        by_origin_folder=by_origin_folder,
        top_heaviest=top_heaviest,
        report_lines=report_lines,
        detail_txt_path=detail_txt_path,
        pairs_csv_path=pairs_csv_path,
    )


def run_organization(
    config: OrganizerConfig,
    progress_cb: Optional[Callable[[ProgressUpdate], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    pause_event: Optional[threading.Event] = None,
) -> OrganizerSummary:
    """Ejecuta la organización recursiva desde carpeta o archivo comprimido.

    cancel_event: al activarlo corta lo antes posible (también en medio de un archivo grande),
    borra la copia a medias y guarda el avance. pause_event: mientras esté activo, la corrida
    espera sin copiar nada; al desactivarlo sigue donde estaba.
    """
    return _TakeoutRunner(
        config, progress_cb=progress_cb, cancel_event=cancel_event, pause_event=pause_event
    ).run()


def _install_ctrl_c_handler(cancel_event: threading.Event) -> Callable[[], None]:
    """V2.19: el primer Ctrl+C cancela limpio (borra la copia a medias y guarda el avance);
    un segundo Ctrl+C corta de inmediato. Devuelve una función que deja todo como estaba."""
    import signal

    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous = signal.getsignal(signal.SIGINT)

    def handler(signum: int, frame: object) -> None:
        if cancel_event.is_set():
            raise KeyboardInterrupt
        cancel_event.set()
        print(
            "\nCancelando: se descarta el archivo a medio copiar y se guarda el avance "
            "(Ctrl+C otra vez para cortar ya)...",
            file=sys.stderr,
            flush=True,
        )

    try:
        signal.signal(signal.SIGINT, handler)
    except (ValueError, OSError):
        return lambda: None
    return lambda: signal.signal(signal.SIGINT, previous)


def _confirm_option_changes_cli(changes: list[str], force: bool, fresh: bool = False) -> Optional[str]:
    """V2.15/V2.21: muestra qué opciones cambiaron y pregunta qué hacer en la consola.

    Devuelve "archive" (empezar de cero moviendo lo anterior a una subcarpeta), "continue"
    (seguir mezclando) o None (no hacer nada).
    """
    print("El destino ya tiene una copia empezada con otras opciones:", file=sys.stderr)
    for line in changes:
        print(f"  - {line}", file=sys.stderr)
    print(
        "Si seguís igual, lo ya copiado queda con las opciones viejas y lo nuevo con las nuevas "
        "(se mezclan dos formatos en el destino).",
        file=sys.stderr,
    )
    if fresh:
        print("Se empieza de cero por --empezar-de-cero (lo anterior se mueve a una subcarpeta).", file=sys.stderr)
        return "archive"
    if force:
        print("Se continúa por --forzar-reanudar.", file=sys.stderr)
        return "continue"
    if not sys.stdin or not sys.stdin.isatty():
        print(
            "No se puede preguntar (consola no interactiva). Cancelado sin tocar nada; usá "
            "--empezar-de-cero (recomendado) o --forzar-reanudar.",
            file=sys.stderr,
        )
        return None
    print(
        "  [E] Empezar de cero (recomendado): lo que hay en el destino se mueve a una subcarpeta\n"
        f"      '{ARCHIVE_PREFIX}...' con un LEEME, y se copia todo de nuevo con las opciones nuevas.\n"
        "  [C] Continuar igual, mezclando los dos formatos.\n"
        "  [N] No hacer nada.",
        file=sys.stderr,
    )
    try:
        answer = input("¿Qué hacemos? [E/C/N]: ")
    except EOFError:
        answer = ""
    answer = answer.strip().lower()
    if answer in {"e", "empezar", "cero"}:
        return "archive"
    if answer in {"c", "continuar", "s", "si", "sí", "y", "yes"}:
        return "continue"
    print("Cancelado sin tocar nada.", file=sys.stderr)
    return None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Organiza archivos de Google Takeout recursivamente en carpetas por fecha. ({APP_SIGNATURE})"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_SIGNATURE}")
    parser.add_argument("origen", nargs="?", type=Path, help="Carpeta raíz o archivo .zip/.tgz de origen")
    parser.add_argument("destino", nargs="?", type=Path, help="Carpeta destino (fuera del origen)")
    parser.add_argument(
        "--auditar-csv",
        type=Path,
        default=None,
        metavar="RUTA_CSV",
        help="Analiza un CSV (simulacion_*.csv o registro_*.csv) y genera el detalle de duplicados",
    )
    parser.add_argument(
        "--formato",
        default="%Y/%Y-%m-%d",
        help="Formato strftime de carpetas destino (ej: '%%Y/%%Y-%%m-%%d' o '%%Y-%%m-%%d')",
    )
    parser.add_argument("--simular", "--simulacion", dest="simular", action="store_true", help="Vista previa sin copiar")
    parser.add_argument(
        "--sin-hash",
        action="store_true",
        help="Con --simular: no calcula SHA-256 para duplicados (más rápido)",
    )
    parser.add_argument("--copiar-json", action="store_true", help="También copiar los .json de Takeout a _OTROS")
    parser.add_argument("--no-zips", action="store_true", help="No abrir archivos .zip/.tgz internos")
    parser.add_argument("--mantener-duplicados", action="store_true", help="No omitir duplicados exactos")
    parser.add_argument(
        "--usar-mtime",
        action="store_true",
        help="Usar fecha de modificación en disco si falta metadata (por defecto va a _SIN_FECHA)",
    )
    parser.add_argument(
        "--incluir-otros",
        action="store_true",
        help="Copiar también archivos que no son foto/video en _OTROS/",
    )
    parser.add_argument("--verificar", action="store_true", help="Releer cada copia y verificar su SHA-256")
    parser.add_argument(
        "--no-fechar",
        action="store_true",
        help="No ajustar las fechas de creación (Windows) y modificación de la copia a la fecha de captura",
    )
    parser.add_argument(
        "--utc-offset",
        type=float,
        default=None,
        metavar="HORAS",
        help="Diferencia horaria fija respecto a UTC (ej. -3). Por defecto usa la zona de la PC",
    )
    parser.add_argument(
        "--zona-horaria",
        default=None,
        metavar="ZONA",
        help=(
            "Zona horaria por nombre, respeta horarios de verano históricos "
            "(ej. America/Argentina/Buenos_Aires). Tiene prioridad sobre --utc-offset"
        ),
    )
    parser.add_argument(
        "--no-escribir-fecha",
        action="store_true",
        help="No escribir la fecha detectada en el EXIF de las copias JPEG que no tienen fecha interna",
    )
    parser.add_argument(
        "--no-escribir-gps",
        action="store_true",
        help="No escribir la ubicación del JSON de Google en el EXIF de las copias JPEG que no tienen GPS propio",
    )
    parser.add_argument(
        "--sin-zona-por-ubicacion",
        action="store_true",
        help="No usar la ubicación del JSON de Google para calcular la hora local del lugar",
    )
    parser.add_argument(
        "--forzar-reanudar",
        action="store_true",
        help=(
            "Reanudar sin preguntar aunque las opciones difieran de las de la copia empezada en el destino "
            "(sin esta opción se pregunta, y si no hay a quién preguntar se cancela sin tocar nada)"
        ),
    )
    parser.add_argument(
        "--empezar-de-cero",
        action="store_true",
        help=(
            "Si el destino tiene una copia empezada con otras opciones, mover todo lo que hay a una "
            f"subcarpeta '{ARCHIVE_PREFIX}...' (con un LEEME) y copiar todo de nuevo con las opciones nuevas"
        ),
    )
    args = parser.parse_args(argv)

    if args.auditar_csv is not None:
        try:
            audit = audit_duplicates_from_csv(args.auditar_csv, write_files=True)
        except (FileNotFoundError, OSError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        for line in audit.report_lines:
            print(line)
        return 0

    if not args.origen or not args.destino:
        parser.error("Tenés que indicar 'origen' y 'destino', o usar '--auditar-csv RUTA_CSV'.")

    cfg = OrganizerConfig(
        source_path=args.origen,
        dest_path=args.destino,
        folder_format=args.formato,
        dry_run=args.simular,
        fast_dry_run=args.sin_hash,
        skip_takeout_json=not args.copiar_json,
        scan_archives=not args.no_zips,
        use_fs_fallback=args.usar_mtime,
        skip_duplicates=not args.mantener_duplicados,
        apply_detected_mtime=not args.no_fechar,
        include_other_files=args.incluir_otros,
        verify_copy=args.verificar,
        utc_offset_hours=args.utc_offset,
        time_zone=args.zona_horaria,
        use_geo_timezone=not args.sin_zona_por_ubicacion,
        write_missing_exif_date=not args.no_escribir_fecha,
        write_missing_exif_gps=not args.no_escribir_gps,
    )

    def on_progress(p: ProgressUpdate) -> None:
        if p.log_line:
            print(p.log_line, flush=True)

    if not cfg.dry_run:
        changes = check_resume_options(cfg)
        if changes:
            choice = _confirm_option_changes_cli(changes, args.forzar_reanudar, args.empezar_de_cero)
            if choice is None:
                return 2
            if choice == "archive":
                cfg.archive_previous = True
            else:
                cfg.allow_changed_options = True

    cancel_event = threading.Event()
    restore = _install_ctrl_c_handler(cancel_event)
    try:
        summary = run_organization(cfg, progress_cb=on_progress, cancel_event=cancel_event)
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        restore()

    print("")
    for line in summary.summary_lines:
        print(line)
    return 1 if (summary.aborted or summary.cancelled) else 0


if __name__ == "__main__":
    raise SystemExit(main())
