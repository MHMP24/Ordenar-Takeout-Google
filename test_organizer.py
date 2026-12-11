"""Pruebas unitarias y de integración para el organizador de Google Takeout V2."""

from __future__ import annotations

import csv
import io
import json
import os
import struct
import tarfile
import tempfile
import time
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

import version
from metadata import MAC_EPOCH_OFFSET
from organizer import (
    STATE_FILE,
    TMP_DIR,
    OrganizerConfig,
    _diagnose_oserror,
    _win_long_path,
    audit_duplicates_from_csv,
    reconciliation_short,
    run_organization,
)


def _make_jpeg_with_exif(
    date_orig: str | None = None,
    ifd0_date: str | None = None,
    color: tuple[int, int, int] = (120, 80, 200),
) -> bytes:
    img = Image.new("RGB", (16, 16), color=color)
    exif = Image.Exif()
    if ifd0_date is not None:
        exif[306] = ifd0_date
    if date_orig is not None:
        exif_ifd = exif.get_ifd(0x8769)
        exif_ifd[36867] = date_orig
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _make_plain_jpeg(color: tuple[int, int, int] = (10, 100, 180)) -> bytes:
    img = Image.new("RGB", (16, 16), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _make_png_bytes(color: tuple[int, int, int, int] = (255, 0, 0, 255), exif_date: str | None = None) -> bytes:
    img = Image.new("RGBA", (8, 8), color)
    buf = io.BytesIO()
    if exif_date:
        exif = Image.Exif()
        exif_ifd = exif.get_ifd(0x8769)
        exif_ifd[36867] = exif_date
        img.save(buf, format="PNG", exif=exif.tobytes())
    else:
        img.save(buf, format="PNG")
    return buf.getvalue()


def _make_tiff_raw_with_exif(date_str: str, endian: str = "<") -> bytes:
    marker = b"II" if endian == "<" else b"MM"
    date_bytes = date_str.encode("ascii") + b"\x00"
    ifd0_offset = 8
    exif_ifd_offset = 26
    date_offset = 44

    header = marker + struct.pack(endian + "HI", 42, ifd0_offset)
    ifd0 = (
        struct.pack(endian + "H", 1)
        + struct.pack(endian + "HHII", 0x8769, 4, 1, exif_ifd_offset)
        + struct.pack(endian + "I", 0)
    )
    exif_ifd = (
        struct.pack(endian + "H", 1)
        + struct.pack(endian + "HHII", 36867, 2, len(date_bytes), date_offset)
        + struct.pack(endian + "I", 0)
    )
    return header + ifd0 + exif_ifd + date_bytes


def _make_minimal_cr3(date_str: str) -> bytes:
    tiff = _make_tiff_raw_with_exif(date_str, endian="<")
    cmt2 = struct.pack(">I4s", 8 + len(tiff), b"CMT2") + tiff
    uuid_payload = b"\x85\xc0\xb6\x87\x82\x0f\x11\xe0\x81\x11\xf4\xce\x46\x2b\x6a\x48" + cmt2
    uuid_box = struct.pack(">I4s", 8 + len(uuid_payload), b"uuid") + uuid_payload
    moov = struct.pack(">I4s", 8 + len(uuid_box), b"moov") + uuid_box
    ftyp = struct.pack(">I4s", 16, b"ftyp") + b"crx \x00\x00\x00\x00"
    return ftyp + moov


def _make_minimal_raf(date_str: str) -> bytes:
    jpg_bytes = _make_jpeg_with_exif(date_orig=date_str, ifd0_date=date_str)
    jpeg_offset = 128
    header = bytearray(jpeg_offset)
    header[:16] = b"FUJIFILMCCD-RAW "
    struct.pack_into(">II", header, 84, jpeg_offset, len(jpg_bytes))
    return bytes(header) + jpg_bytes


def _make_minimal_mp4(dt_utc: datetime, apple_iso: str | None = None) -> bytes:
    mac_ts = int(dt_utc.replace(tzinfo=timezone.utc).timestamp()) + MAC_EPOCH_OFFSET
    mvhd_payload = struct.pack(">4sII", b"\x00\x00\x00\x00", mac_ts, mac_ts) + b"\x00" * 88
    mvhd = struct.pack(">I4s", 8 + len(mvhd_payload), b"mvhd") + mvhd_payload
    inner = mvhd
    if apple_iso is not None:
        meta_payload = b"com.apple.quicktime.creationdate\x00" + apple_iso.encode("ascii")
        udta = struct.pack(">I4s", 8 + len(meta_payload), b"udta") + meta_payload
        inner += udta
    moov = struct.pack(">I4s", 8 + len(inner), b"moov") + inner
    ftyp = struct.pack(">I4s", 16, b"ftyp") + b"isom\x00\x00\x02\x00"
    return ftyp + moov


class TestTakeoutOrganizerV2(unittest.TestCase):
    def test_recursive_takeout_folders_and_metadata_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "LexarBackup" / "Takeout"
            dst = root / "Organizado"

            # 1. Foto con EXIF DateTimeOriginal (2021-07-14) + 0x0132 (2025-01-01) + JSON distinto (2021-10-01) -> gana EXIF y cuenta discrepancia
            p1 = src / "Google Fotos" / "2021" / "Vacaciones" / "IMG_100.jpg"
            p1.parent.mkdir(parents=True, exist_ok=True)
            img100_bytes = _make_jpeg_with_exif("2021:07:14 10:30:00", "2025:01:01 00:00:00")
            p1.write_bytes(img100_bytes)
            ts_oct = int(datetime(2021, 10, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp())
            (p1.parent / "IMG_100.jpg.json").write_text(
                json.dumps({"title": "IMG_100.jpg", "photoTakenTime": {"timestamp": str(ts_oct)}}),
                encoding="utf-8",
            )

            # 2. Foto solo con 0x0132 (weak) + JSON photoTakenTime -> gana JSON sobre 0x0132
            p2 = src / "Google Fotos" / "Capturas" / "solo_mod.jpg"
            p2.parent.mkdir(parents=True, exist_ok=True)
            p2.write_bytes(_make_jpeg_with_exif(date_orig=None, ifd0_date="2025:01:01 00:00:00", color=(10, 20, 30)))
            ts_nov = int(datetime(2022, 11, 5, 15, 0, 0, tzinfo=timezone.utc).timestamp())
            (p2.parent / "solo_mod.jpg.supplemental-metadata.json").write_text(
                json.dumps({"title": "solo_mod.jpg", "photoTakenTime": {"timestamp": str(ts_nov)}}),
                encoding="utf-8",
            )

            # 3. Video Apple QuickTime (hora local 2020-05-01) > JSON (2020-05-02) > mvhd (2020-05-03)
            p3 = src / "Videos" / "iphone.mov"
            p3.parent.mkdir(parents=True, exist_ok=True)
            p3.write_bytes(
                _make_minimal_mp4(datetime(2020, 5, 3, 12, 0, 0), apple_iso="2020-05-01T19:30:00-03:00")
            )
            ts_may2 = int(datetime(2020, 5, 2, 12, 0, 0, tzinfo=timezone.utc).timestamp())
            (p3.parent / "iphone.mov.json").write_text(
                json.dumps({"title": "iphone.mov", "photoTakenTime": {"timestamp": str(ts_may2)}}),
                encoding="utf-8",
            )

            # 4. Video solo con mvhd (2019-08-09) + JSON (2019-08-05) -> JSON gana sobre mvhd
            p4 = src / "Videos" / "android.mp4"
            p4.write_bytes(_make_minimal_mp4(datetime(2019, 8, 9, 14, 0, 0)))
            ts_aug5 = int(datetime(2019, 8, 5, 15, 0, 0, tzinfo=timezone.utc).timestamp())
            (p4.parent / "android.mp4.json").write_text(
                json.dumps({"title": "android.mp4", "photoTakenTime": {"timestamp": str(ts_aug5)}}),
                encoding="utf-8",
            )

            # 5. Nombre con fecha y hora HH:MM:SS
            p5 = src / "WhatsApp" / "IMG_20230218_142530.png"
            p5.parent.mkdir(parents=True, exist_ok=True)
            p5.write_bytes(_make_png_bytes((20, 200, 20, 255)))

            # 6. Duplicado exacto de IMG_100.jpg con DISTINTO nombre y SIN JSON en carpeta diferente -> omitido globalmente
            p6 = src / "OtroAlbum" / "000_copia_sin_fecha_pero_mismo_hash.jpg"
            p6.parent.mkdir(parents=True, exist_ok=True)
            p6.write_bytes(img100_bytes)

            # 7. Mismo nombre que solo_mod.jpg pero distinto contenido en la misma fecha -> renombrado solo_mod_1.jpg
            p7 = src / "OtraCarpeta" / "solo_mod.jpg"
            p7.parent.mkdir(parents=True, exist_ok=True)
            p7.write_bytes(_make_plain_jpeg((200, 40, 40)))
            (p7.parent / "solo_mod.jpg.json").write_text(
                json.dumps({"title": "solo_mod.jpg", "photoTakenTime": {"timestamp": str(ts_nov)}}),
                encoding="utf-8",
            )

            cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d", utc_offset_hours=-3)
            summary = run_organization(cfg)

            self.assertEqual(summary.errors, 0)
            self.assertEqual(summary.copied, 6)
            self.assertEqual(summary.duplicates_skipped, 1)
            self.assertGreaterEqual(summary.discrepancies, 1)

            self.assertTrue((dst / "2021-07-14" / "IMG_100.jpg").exists())
            self.assertTrue((dst / "2022-11-05" / "solo_mod.jpg").exists())
            self.assertTrue((dst / "2022-11-05" / "solo_mod_1.jpg").exists())
            self.assertTrue((dst / "2020-05-01" / "iphone.mov").exists())
            self.assertTrue((dst / "2019-08-05" / "android.mp4").exists())
            p5_out = dst / "2023-02-18" / "IMG_20230218_142530.png"
            self.assertTrue(p5_out.exists())
            mtime_dt = datetime.fromtimestamp(p5_out.stat().st_mtime)
            self.assertEqual((mtime_dt.hour, mtime_dt.minute, mtime_dt.second), (14, 25, 30))
            self.assertFalse((dst / "_SIN_FECHA" / "OtroAlbum" / "000_copia_sin_fecha_pero_mismo_hash.jpg").exists())

    def test_split_takeout_json_live_photo_and_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "TakeoutPartido"
            dst = root / "Salida"

            # Foto en parte -001, JSON en parte -005
            f_dir = src / "takeout-20260807T161604Z-4-001" / "Takeout" / "Google Fotos" / "Viaje"
            j_dir = src / "takeout-20260807T161604Z-4-005" / "Takeout" / "Google Fotos" / "Viaje"
            f_dir.mkdir(parents=True)
            j_dir.mkdir(parents=True)

            (f_dir / "foto(1).png").write_bytes(_make_png_bytes((50, 60, 70, 255)))
            ts1 = int(datetime(2020, 3, 22, 15, 0, 0, tzinfo=timezone.utc).timestamp())
            (j_dir / "foto.png(1).json").write_text(
                json.dumps({"title": "foto.png", "photoTakenTime": {"timestamp": str(ts1)}}),
                encoding="utf-8",
            )

            # Live Photo: IMG_500.MOV sin fecha interna usa IMG_500.JPG.json en modo aproximado
            (f_dir / "IMG_500.MOV").write_bytes(b"not-an-mp4-video-stream")
            ts2 = int(datetime(2021, 1, 10, 15, 0, 0, tzinfo=timezone.utc).timestamp())
            (j_dir / "IMG_500.JPG.json").write_text(
                json.dumps({"title": "IMG_500.JPG", "photoTakenTime": {"timestamp": str(ts2)}}),
                encoding="utf-8",
            )

            # JSON huérfano sin archivo de media
            (j_dir / "perdida.jpg.json").write_text(
                json.dumps({"title": "perdida.jpg", "photoTakenTime": {"timestamp": str(ts2)}}),
                encoding="utf-8",
            )

            summary = run_organization(OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y/%Y-%m-%d"))
            self.assertEqual(summary.errors, 0)
            self.assertEqual(summary.copied, 2)
            self.assertEqual(summary.orphan_json, 1)
            self.assertTrue((dst / "2020" / "2020-03-22" / "foto(1).png").exists())
            self.assertTrue((dst / "2021" / "2021-01-10" / "IMG_500.MOV").exists())

    def test_zip_and_tgz_cross_archive_json_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Archivos"
            src.mkdir()
            dst = root / "Salida"

            plain_jpg = _make_plain_jpeg((30, 140, 210))
            ts = int(datetime(2024, 1, 20, 15, 0, 0, tzinfo=timezone.utc).timestamp())

            with zipfile.ZipFile(src / "takeout-001.zip", "w") as z1:
                z1.writestr("Takeout/Fotos/a.jpg", plain_jpg)

            with zipfile.ZipFile(src / "takeout-002.zip", "w") as z2:
                # JSON de a.jpg en el segundo ZIP + duplicado exacto con otro nombre
                z2.writestr(
                    "Takeout/Fotos/a.jpg.json",
                    json.dumps({"title": "a.jpg", "photoTakenTime": {"timestamp": str(ts)}}),
                )
                z2.writestr("Takeout/Album2/dup_a.jpg", plain_jpg)

            # Archivo .tar.gz con JPEG con EXIF
            tar_jpg = _make_jpeg_with_exif("2023:04:05 11:00:00", color=(99, 88, 77))
            with tarfile.open(src / "extra.tar.gz", "w:gz") as tf:
                info = tarfile.TarInfo("Takeout/TarFotos/b.jpg")
                info.size = len(tar_jpg)
                tf.addfile(info, io.BytesIO(tar_jpg))

            dry_cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y/%Y-%m-%d", dry_run=True)
            dry_summary = run_organization(dry_cfg)
            self.assertEqual(dry_summary.copied, 2)
            self.assertEqual(dry_summary.duplicates_skipped, 1)
            self.assertTrue(list(dst.glob("simulacion_*.csv")))
            self.assertTrue(list(dst.glob("resumen_simulacion_*.txt")))
            self.assertFalse((dst / STATE_FILE).exists())
            self.assertFalse((dst / "2024").exists())

            real_cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y/%Y-%m-%d", dry_run=False)
            real_summary = run_organization(real_cfg)
            self.assertEqual(real_summary.copied, 2)
            self.assertEqual(real_summary.duplicates_skipped, 1)
            self.assertTrue((dst / "2024" / "2024-01-20" / "a.jpg").exists())
            self.assertTrue((dst / "2023" / "2023-04-05" / "b.jpg").exists())

    def test_resumable_state_and_verified_atomic_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            dst = root / "Destino"
            src.mkdir()

            (src / "uno.jpg").write_bytes(_make_jpeg_with_exif("2022:08:01 10:00:00", color=(1, 2, 3)))
            (src / "dos.jpg").write_bytes(_make_jpeg_with_exif("2022:08:02 10:00:00", color=(4, 5, 6)))

            cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d", verify_copy=True)
            s1 = run_organization(cfg)
            self.assertEqual(s1.copied, 2)
            self.assertEqual(s1.already_done, 0)
            self.assertTrue((dst / STATE_FILE).is_file())
            self.assertFalse((dst / TMP_DIR).exists())

            # Agregamos un tercer archivo y volvemos a ejecutar sobre el mismo destino
            (src / "tres.jpg").write_bytes(_make_jpeg_with_exif("2022:08:03 10:00:00", color=(7, 8, 9)))
            s2 = run_organization(cfg)
            self.assertEqual(s2.already_done, 2)
            self.assertEqual(s2.copied, 1)
            self.assertFalse((dst / "2022-08-01" / "uno_1.jpg").exists())
            self.assertTrue((dst / "2022-08-03" / "tres.jpg").exists())

    def test_raw_sniff_junk_otros_and_sin_fecha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Camara" / "Takeout"
            dst = root / "Ordenado"
            (src / "AlbumRAW").mkdir(parents=True)
            (src / "__MACOSX").mkdir(parents=True)

            # RAW DNG (LE y BE), CR2, CR3, RAF + PNG renombrado como .jpg (sniff)
            (src / "AlbumRAW" / "shot_le.dng").write_bytes(_make_tiff_raw_with_exif("2022:04:10 18:20:00", endian="<"))
            (src / "AlbumRAW" / "shot_be.dng").write_bytes(_make_tiff_raw_with_exif("2022:04:11 08:00:00", endian=">"))
            (src / "AlbumRAW" / "canon.cr2").write_bytes(_make_tiff_raw_with_exif("2021:09:03 11:45:00", endian="<"))
            (src / "AlbumRAW" / "canon.cr3").write_bytes(_make_minimal_cr3("2023:06:19 16:00:00"))
            (src / "AlbumRAW" / "fuji.raf").write_bytes(_make_minimal_raf("2020:12:01 20:10:00"))
            (src / "AlbumRAW" / "png_disfrazado.jpg").write_bytes(
                _make_png_bytes((90, 90, 90, 255), exif_date="2021:02:14 09:00:00")
            )

            # Fechas inválidas + JSON solo con creationTime -> _SIN_FECHA/<carpeta_relativa>
            (src / "AlbumRAW" / "epoch.jpg").write_bytes(_make_jpeg_with_exif("1970:01:01 00:00:00", "1970:01:01 00:00:00"))
            (src / "AlbumRAW" / "future.jpg").write_bytes(_make_jpeg_with_exif("2099:12:31 23:59:59", "2099:12:31 23:59:59"))
            (src / "AlbumRAW" / "sin_fecha.png").write_bytes(_make_png_bytes((10, 20, 30, 255)))
            (src / "AlbumRAW" / "sin_fecha.png.json").write_text(
                json.dumps({"creationTime": {"timestamp": "1600000000"}}),
                encoding="utf-8",
            )

            # Basura
            (src / "AlbumRAW" / "._foto.jpg").write_bytes(b"appledouble")
            (src / "AlbumRAW" / ".DS_Store").write_bytes(b"dsstore")
            (src / "AlbumRAW" / "Thumbs.db").write_bytes(b"thumbs")
            (src / "AlbumRAW" / ".trashed-123.jpg").write_bytes(b"trashed")
            (src / "__MACOSX" / "x.jpg").write_bytes(b"macosx")
            (src / "AlbumRAW" / "vacio.jpg").write_bytes(b"")

            # Otro archivo (PDF)
            (src / "AlbumRAW" / "manual.pdf").write_bytes(b"%PDF-1.4\n")

            s1 = run_organization(
                OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d", include_other_files=False)
            )
            self.assertEqual(s1.errors, 0)
            self.assertEqual(s1.copied, 9)
            self.assertEqual(s1.ignored, 7)  # 6 basura + 1 pdf no incluido
            self.assertTrue((dst / "2022-04-10" / "shot_le.dng").exists())
            self.assertTrue((dst / "2022-04-11" / "shot_be.dng").exists())
            self.assertTrue((dst / "2021-09-03" / "canon.cr2").exists())
            self.assertTrue((dst / "2023-06-19" / "canon.cr3").exists())
            self.assertTrue((dst / "2020-12-01" / "fuji.raf").exists())
            self.assertTrue((dst / "2021-02-14" / "png_disfrazado.jpg").exists())
            self.assertTrue((dst / "_SIN_FECHA" / "AlbumRAW" / "epoch.jpg").exists())
            self.assertTrue((dst / "_SIN_FECHA" / "AlbumRAW" / "future.jpg").exists())
            self.assertTrue((dst / "_SIN_FECHA" / "AlbumRAW" / "sin_fecha.png").exists())
            self.assertFalse((dst / "_OTROS").exists())

            # Ahora habilitando otros archivos sobre un segundo destino
            dst2 = root / "OrdenadoConOtros"
            s2 = run_organization(
                OrganizerConfig(source_path=src, dest_path=dst2, folder_format="%Y-%m-%d", include_other_files=True)
            )
            self.assertEqual(s2.copied, 10)
            self.assertTrue((dst2 / "_OTROS" / "pdf" / "manual.pdf").exists())

    def test_win_long_path_diagnostics_and_version(self) -> None:
        self.assertEqual(version.APP_VERSION, "V2.22")
        self.assertEqual(version.APP_VERSION_DATE, "2026-12-11")
        self.assertIn("Creado por Claude", version.APP_SIGNATURE)

        short = Path(r"C:\Temp\foto.jpg")
        self.assertEqual(_win_long_path(short), short)

        long_p = Path("C:\\" + ("sub\\" * 70) + "foto.jpg")
        if os.name == "nt":
            self.assertTrue(str(_win_long_path(long_p)).startswith("\\\\?\\"))

        msg = _diagnose_oserror(str(long_p), OSError(22, "Invalid argument"))
        self.assertIn("Invalid argument", msg)
        self.assertIn("ruta origen", msg)

    def test_duplicate_audit_report_and_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            dst = root / "Destino"
            (src / "Photos from 2024").mkdir(parents=True)
            (src / "Album Viaje").mkdir(parents=True)

            # Archivo pesado en carpeta + duplicado dentro de .zip + duplicado en otro álbum con distinto nombre
            heavy_video = _make_minimal_mp4(datetime(2024, 6, 15, 14, 0, 0)) + (b"\x01\x02\x03\x04" * 2048)
            (src / "Photos from 2024" / "video_grande.mp4").write_bytes(heavy_video)
            (src / "Album Viaje" / "copia_album.mp4").write_bytes(heavy_video)

            with zipfile.ZipFile(src / "takeout-001.zip", "w") as zf:
                zf.writestr("Takeout/Google Fotos/Photos from 2024/video_grande.mp4", heavy_video)

            summary = run_organization(OrganizerConfig(source_path=src, dest_path=dst, dry_run=True))
            self.assertEqual(summary.duplicates_skipped, 2)
            self.assertIsNotNone(summary.report_path)
            self.assertIsNotNone(summary.duplicates_csv_path)
            self.assertIsNotNone(summary.duplicates_txt_path)
            self.assertTrue(summary.duplicates_csv_path.is_file())
            self.assertTrue(summary.duplicates_txt_path.is_file())
            self.assertTrue(any("Desglose de duplicados:" in line for line in summary.summary_lines))

            audit = audit_duplicates_from_csv(summary.report_path, write_files=False)
            self.assertEqual(audit.total_duplicates, 2)
            self.assertEqual(audit.total_bytes_saved, len(heavy_video) * 2)
            self.assertIn("archivo comprimido (.zip/.tgz) vs carpeta descomprimida", audit.by_relation)
            self.assertIn("entre carpetas / álbumes distintos", audit.by_relation)
            self.assertEqual(audit.top_heaviest[0].size, len(heavy_video))
            self.assertTrue(audit.top_heaviest[0].kept_origin)
            self.assertTrue(audit.top_heaviest[0].skipped_origin)


    def test_tgz_is_read_sequentially_without_restarting_gzip(self) -> None:
        """Un .tgz grande no debe descomprimirse desde el principio por cada archivo (V2.11)."""
        import _compression
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            src.mkdir()
            dst = root / "Destino"

            ts = int(datetime(2022, 3, 4, 12, 0, 0, tzinfo=timezone.utc).timestamp())
            entries: list[tuple[str, bytes]] = []
            # Orden físico inverso al alfabético para forzar el peor caso del orden anterior.
            for i in reversed(range(30)):
                data = _make_jpeg_with_exif(f"2021:05:{i % 28 + 1:02d} 10:00:00", color=(i * 8, 50, 90))
                entries.append((f"Takeout/Google Fotos/Album/foto_{i:02d}.jpg", data))
                if i % 5 == 0:  # duplicado exacto con otro nombre (obliga a calcular hash)
                    entries.append((f"Takeout/Google Fotos/Copias/z_copia_{i:02d}.jpg", data))
            sin_exif = _make_plain_jpeg((1, 2, 3))
            entries.append(("Takeout/Google Fotos/Album/sin_exif.jpg", sin_exif))
            entries.append(("Takeout/Google Fotos/Album/sin_fecha.jpg", _make_plain_jpeg((4, 5, 6))))
            # El JSON viene DESPUÉS de su foto dentro del .tgz
            entries.append(
                (
                    "Takeout/Google Fotos/Album/sin_exif.jpg.supplemental-metadata.json",
                    json.dumps({"title": "sin_exif.jpg", "photoTakenTime": {"timestamp": str(ts)}}).encode(),
                )
            )
            with tarfile.open(src / "takeout-001.tgz", "w:gz") as tf:
                for name, data in entries:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))

            real_rewind = _compression.DecompressReader._rewind
            calls = {"n": 0}

            def counting_rewind(reader):  # type: ignore[no-untyped-def]
                calls["n"] += 1
                return real_rewind(reader)

            with mock.patch.object(_compression.DecompressReader, "_rewind", counting_rewind):
                summary = run_organization(
                    OrganizerConfig(source_path=src, dest_path=dst, write_missing_exif_date=False)
                )

            self.assertEqual(summary.errors, 0)
            self.assertEqual(summary.copied, 32)
            self.assertEqual(summary.duplicates_skipped, 6)
            # escaneo + fechas + copia (con fecha / sin fecha): unas pocas pasadas, no una por archivo
            self.assertLessEqual(calls["n"], 4)

            self.assertEqual((dst / "2022" / "2022-03-04" / "sin_exif.jpg").read_bytes(), sin_exif)
            copied = [p for p in dst.rglob("*.jpg")]
            self.assertEqual(len(copied), 32)
            self.assertFalse(any(p.name.startswith("z_copia_") for p in copied))
            leftovers = list((dst / TMP_DIR).glob("*")) if (dst / TMP_DIR).exists() else []
            self.assertEqual(leftovers, [])

    def test_json_date_uses_local_time_of_photo_location(self) -> None:
        """Foto sin EXIF sacada en Tokio: el día sale de la hora del lugar, no de la PC (V2.12)."""
        from unittest import mock

        import metadata

        if not metadata.geo_timezone_available():
            self.skipTest("falta timezonefinder/tzdata")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album = root / "Takeout" / "Google Fotos" / "Viaje"
            album.mkdir(parents=True)
            dst = root / "Salida"
            # 2023-06-30 23:00 UTC = 2023-07-01 08:00 en Tokio = 2023-06-30 20:00 en Argentina (-3)
            ts = int(datetime(2023, 6, 30, 23, 0, 0, tzinfo=timezone.utc).timestamp())
            for name, geo in (
                ("tokio.jpg", {"latitude": 35.6812, "longitude": 139.7671, "altitude": 0.0}),
                ("sin_ubicacion.jpg", {"latitude": 0.0, "longitude": 0.0, "altitude": 0.0}),
            ):
                (album / name).write_bytes(_make_plain_jpeg((len(name), 20, 30)))
                (album / f"{name}.supplemental-metadata.json").write_text(
                    json.dumps({"title": name, "photoTakenTime": {"timestamp": str(ts)}, "geoData": geo}),
                    encoding="utf-8",
                )

            cfg = OrganizerConfig(source_path=root / "Takeout", dest_path=dst, utc_offset_hours=-3)
            summary = run_organization(cfg)
            self.assertEqual(summary.errors, 0)
            self.assertTrue((dst / "2023" / "2023-07-01" / "tokio.jpg").exists())
            self.assertTrue((dst / "2023" / "2023-06-30" / "sin_ubicacion.jpg").exists())
            csv_text = summary.report_path.read_text(encoding="utf-8-sig")
            self.assertIn("Asia/Tokyo", csv_text)

            # Con la opción desactivada vuelve al comportamiento anterior (offset fijo)
            dst2 = root / "Salida2"
            run_organization(
                OrganizerConfig(
                    source_path=root / "Takeout", dest_path=dst2, utc_offset_hours=-3, use_geo_timezone=False
                )
            )
            self.assertTrue((dst2 / "2023" / "2023-06-30" / "tokio.jpg").exists())

            # Sin timezonefinder instalado no se rompe: usa la conversión anterior
            dst3 = root / "Salida3"
            with mock.patch.object(metadata, "zone_name_for_coords", return_value=None):
                s3 = run_organization(OrganizerConfig(source_path=root / "Takeout", dest_path=dst3, utc_offset_hours=-3))
            self.assertEqual(s3.errors, 0)
            self.assertTrue((dst3 / "2023" / "2023-06-30" / "tokio.jpg").exists())

    def test_named_time_zone_respects_historical_dst(self) -> None:
        """Argentina tuvo horario de verano en 2007-2009: un offset fijo de -3 erra el día (V2.12)."""
        import metadata

        tz = metadata.get_zone("America/Argentina/Buenos_Aires")
        if tz is None:
            self.skipTest("falta tzdata")
        # 2008-01-15 02:30 UTC -> 00:30 del 15 con verano (UTC-2); con -3 fijo daría 23:30 del 14
        ts = int(datetime(2008, 1, 15, 2, 30, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(metadata.unix_to_local(ts, -3, tz), datetime(2008, 1, 15, 0, 30, 0))
        self.assertEqual(metadata.unix_to_local(ts, -3), datetime(2008, 1, 14, 23, 30, 0))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Takeout"
            src.mkdir()
            (src / "verano.jpg").write_bytes(_make_plain_jpeg((7, 8, 9)))
            (src / "verano.jpg.json").write_text(
                json.dumps({"title": "verano.jpg", "photoTakenTime": {"timestamp": str(ts)}}), encoding="utf-8"
            )
            run_organization(
                OrganizerConfig(
                    source_path=src,
                    dest_path=root / "Salida",
                    time_zone="America/Argentina/Buenos_Aires",
                    utc_offset_hours=-3,
                )
            )
            self.assertTrue((root / "Salida" / "2008" / "2008-01-15" / "verano.jpg").exists())
            with self.assertRaises(ValueError):
                run_organization(
                    OrganizerConfig(source_path=src, dest_path=root / "Salida4", time_zone="Marte/Olimpo")
                )

    def test_writes_date_only_into_copies_without_embedded_date(self) -> None:
        """V2.13: la fecha se escribe en la COPIA solo si no tenía fecha interna; originales intactos."""
        import hashlib

        import metadata

        def sha(path: Path) -> str:
            return hashlib.sha256(path.read_bytes()).hexdigest()

        def exif_original_date(path: Path) -> str | None:
            with Image.open(path) as im:
                return im.getexif().get_ifd(0x8769).get(0x9003)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Takeout" / "Google Fotos"
            (src / "Album").mkdir(parents=True)
            (src / "Otro").mkdir(parents=True)
            ts = int(datetime(2019, 8, 10, 15, 30, 0, tzinfo=timezone.utc).timestamp())

            def add(name: str, data: bytes, folder: str = "Album", with_json: bool = True) -> Path:
                path = src / folder / name
                path.write_bytes(data)
                if with_json:
                    (src / folder / f"{name}.supplemental-metadata.json").write_text(
                        json.dumps({"title": name, "photoTakenTime": {"timestamp": str(ts)}}), encoding="utf-8"
                    )
                return path

            sin_fecha = add("whatsapp.jpg", _make_plain_jpeg((200, 10, 10)))
            con_exif = add("camara.jpg", _make_jpeg_with_exif("2018:01:02 03:04:05", color=(10, 200, 10)))
            png = add("captura.png", _make_png_bytes((1, 2, 3, 255)))
            por_nombre = add("IMG_20200101_101010.jpg", _make_plain_jpeg((9, 9, 200)), with_json=False)
            dup = add("copia_whatsapp.jpg", sin_fecha.read_bytes(), folder="Otro")
            originals = {p: sha(p) for p in (sin_fecha, con_exif, png, por_nombre, dup)}

            dst = root / "Salida"
            summary = run_organization(
                OrganizerConfig(source_path=root / "Takeout", dest_path=dst, utc_offset_hours=-3, verify_copy=True)
            )
            self.assertEqual(summary.errors, 0)
            self.assertEqual(summary.copied, 4)
            self.assertEqual(summary.duplicates_skipped, 1)  # la deduplicación usa el hash del original
            self.assertEqual(summary.exif_dates_written, 2)

            # Originales intactos
            for path, digest in originals.items():
                self.assertEqual(sha(path), digest, f"se modificó el original {path.name}")

            # Sin fecha interna -> se escribe, sin recomprimir la imagen
            copia = dst / "2019" / "2019-08-10" / "whatsapp.jpg"
            self.assertEqual(exif_original_date(copia), "2019:08:10 12:30:00")
            with Image.open(copia) as a, Image.open(sin_fecha) as b:
                self.assertEqual(a.tobytes(), b.tobytes())
            copia_nombre = dst / "2020" / "2020-01-01" / "IMG_20200101_101010.jpg"
            self.assertEqual(exif_original_date(copia_nombre), "2020:01:01 10:10:10")

            # Ya tenía fecha / formato no soportado -> copia idéntica
            self.assertEqual(sha(dst / "2018" / "2018-01-02" / "camara.jpg"), originals[con_exif])
            self.assertEqual(sha(dst / "2019" / "2019-08-10" / "captura.png"), originals[png])

            csv_text = summary.report_path.read_text(encoding="utf-8-sig")
            self.assertIn("escrita en el EXIF de la copia", csv_text)

            # Reanudar no vuelve a copiar ni duplica
            again = run_organization(
                OrganizerConfig(source_path=root / "Takeout", dest_path=dst, utc_offset_hours=-3)
            )
            self.assertEqual(again.copied, 0)
            self.assertEqual(again.errors, 0)

            # Opción desactivada -> copias idénticas al original
            dst2 = root / "Salida2"
            run_organization(
                OrganizerConfig(
                    source_path=root / "Takeout", dest_path=dst2, utc_offset_hours=-3, write_missing_exif_date=False
                )
            )
            self.assertEqual(sha(dst2 / "2019" / "2019-08-10" / "whatsapp.jpg"), originals[sin_fecha])

        # Unidad: un JPEG con EXIF pero sin fechas recibe la fecha y conserva sus otros datos
        with tempfile.TemporaryDirectory() as tmp:
            exif = Image.Exif()
            exif[0x010F] = "MarcaX"  # Make
            buf = io.BytesIO()
            Image.new("RGB", (8, 8), (5, 5, 5)).save(buf, "JPEG", exif=exif.tobytes())
            path = Path(tmp) / "x.jpg"
            path.write_bytes(buf.getvalue())
            wrote, _ = metadata.embed_capture_date_if_missing(path, datetime(2015, 5, 6, 7, 8, 9))
            self.assertTrue(wrote)
            with Image.open(path) as im:
                ex = im.getexif()
                self.assertEqual(ex.get(0x010F), "MarcaX")
                self.assertEqual(ex.get_ifd(0x8769).get(0x9003), "2015:05:06 07:08:09")
            wrote_again, why = metadata.embed_capture_date_if_missing(path, datetime(2001, 1, 1))
            self.assertFalse(wrote_again)
            self.assertIn("ya tenía fecha", why)

    def test_creation_time_matches_capture_date_on_copies(self) -> None:
        """V2.14: en Windows la fecha de creación de la copia = fecha de captura (solo copias con fecha)."""
        import time as _time
        from unittest import mock

        import organizer

        if os.name != "nt":
            self.assertFalse(organizer._set_creation_time(Path("no_importa.jpg"), 0.0))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            src.mkdir()
            con_fecha = src / "con_fecha.jpg"
            con_fecha.write_bytes(_make_jpeg_with_exif("2017:09:08 07:06:05", color=(1, 1, 1)))
            sin_fecha = src / "sin_fecha.jpg"
            sin_fecha.write_bytes(_make_plain_jpeg((2, 2, 2)))
            before = {p: p.stat().st_mtime_ns for p in (con_fecha, sin_fecha)}

            calls: list[tuple[str, float]] = []
            real = organizer._set_creation_time

            def spy(path: Path, stamp: float) -> bool:
                calls.append((path.name, stamp))
                return real(path, stamp)

            dst = root / "Salida"
            with mock.patch.object(organizer, "_set_creation_time", spy):
                summary = run_organization(OrganizerConfig(source_path=src, dest_path=dst))
            self.assertEqual(summary.errors, 0)
            expected = _time.mktime(datetime(2017, 9, 8, 7, 6, 5).timetuple())
            self.assertEqual(calls, [("con_fecha.jpg", expected)])  # la copia sin fecha no se toca
            copia = dst / "2017" / "2017-09-08" / "con_fecha.jpg"
            self.assertEqual(copia.stat().st_mtime, expected)
            if os.name == "nt":
                self.assertAlmostEqual(copia.stat().st_ctime, expected, delta=2)
            for path, mtime in before.items():
                self.assertEqual(path.stat().st_mtime_ns, mtime, "se modificó un original")

            # Con la casilla de ajustar fecha desactivada no se toca la creación
            calls.clear()
            with mock.patch.object(organizer, "_set_creation_time", spy):
                run_organization(OrganizerConfig(source_path=src, dest_path=root / "Salida2", apply_detected_mtime=False))
            self.assertEqual(calls, [])

    def test_edited_and_original_both_kept_and_edited_takes_original_date(self) -> None:
        """V2.15: se conservan original y '-edited'; la editada sin fecha propia usa la de la original."""
        import csv

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "TakeoutPartido"
            dst = root / "Salida"
            part1 = src / "takeout-20260807T161604Z-4-001" / "Takeout" / "Google Fotos" / "Viaje"
            part2 = src / "takeout-20260807T161604Z-4-002" / "Takeout" / "Google Fotos" / "Viaje"
            part1.mkdir(parents=True)
            part2.mkdir(parents=True)

            # Original con EXIF y editada sin ninguna fecha, en la misma carpeta
            (part1 / "IMG_7.jpg").write_bytes(_make_jpeg_with_exif("2020:05:10 09:00:00", color=(200, 10, 10)))
            (part1 / "IMG_7-edited.jpg").write_bytes(_make_plain_jpeg(color=(10, 200, 10)))
            # Original en otra parte del backup, editada en español
            (part2 / "IMG_8.jpg").write_bytes(_make_jpeg_with_exif("2019:03:03 18:30:00", color=(1, 1, 250)))
            (part1 / "IMG_8-editado.jpg").write_bytes(_make_plain_jpeg(color=(250, 250, 1)))
            # Editada con fecha propia: conserva la suya
            (part1 / "IMG_9.jpg").write_bytes(_make_jpeg_with_exif("2018:01:01 10:00:00", color=(90, 90, 90)))
            (part1 / "IMG_9-edited.jpg").write_bytes(_make_jpeg_with_exif("2018:06:06 10:00:00", color=(30, 90, 30)))

            originals = {p: p.read_bytes() for p in src.rglob("*") if p.is_file()}
            summary = run_organization(OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d"))

            self.assertEqual(summary.errors, 0)
            self.assertEqual(summary.copied, 6)
            self.assertEqual(summary.duplicates_skipped, 0)
            for day, name in (
                ("2020-05-10", "IMG_7.jpg"),
                ("2020-05-10", "IMG_7-edited.jpg"),
                ("2019-03-03", "IMG_8.jpg"),
                ("2019-03-03", "IMG_8-editado.jpg"),
                ("2018-01-01", "IMG_9.jpg"),
                ("2018-06-06", "IMG_9-edited.jpg"),
            ):
                self.assertTrue((dst / day / name).is_file(), f"falta {day}/{name}")
            self.assertFalse(any(dst.rglob("*_1.jpg")))
            self.assertEqual(summary.date_sources.get("Fecha de la foto original (versión editada)"), 2)

            # La copia JPEG editada recibió la fecha en su EXIF
            with Image.open(dst / "2020-05-10" / "IMG_7-edited.jpg") as img:
                self.assertEqual(img.getexif().get_ifd(0x8769).get(36867), "2020:05:10 09:00:00")

            with open(summary.report_path, encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle, delimiter=";"))
            edited_row = next(r for r in rows if r["origen"].endswith("IMG_8-editado.jpg"))
            self.assertIn("fecha tomada de la original IMG_8.jpg", edited_row["detalle"])

            # Originales intactos
            for path, data in originals.items():
                self.assertEqual(path.read_bytes(), data)

            # Reanudando con una editada nueva cuya original ya se copió antes
            (part1 / "IMG_7-editado.jpg").write_bytes(_make_plain_jpeg(color=(120, 0, 120)))
            s2 = run_organization(OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d"))
            self.assertEqual(s2.copied, 1)
            self.assertTrue((dst / "2020-05-10" / "IMG_7-editado.jpg").is_file())

    def test_resume_with_changed_options_requires_confirmation(self) -> None:
        """V2.15: reanudar con otras opciones avisa y no toca nada sin confirmación."""
        from organizer import ResumeOptionsChanged, check_resume_options

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            dst = root / "Destino"
            src.mkdir()
            (src / "uno.jpg").write_bytes(_make_jpeg_with_exif("2022:08:01 10:00:00", color=(1, 2, 3)))

            cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d")
            self.assertEqual(check_resume_options(cfg), [])
            run_organization(cfg)
            self.assertEqual(check_resume_options(cfg), [])

            # Mismas opciones (aunque cambie la verificación): reanuda sin preguntar
            same = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d", verify_copy=True)
            self.assertEqual(run_organization(same).already_done, 1)

            (src / "dos.jpg").write_bytes(_make_jpeg_with_exif("2022:08:02 10:00:00", color=(4, 5, 6)))
            changed = OrganizerConfig(
                source_path=src, dest_path=dst, folder_format="%Y/%m", skip_duplicates=False
            )
            changes = check_resume_options(changed)
            self.assertEqual(len(changes), 2)
            self.assertTrue(any("Formato de carpetas" in c and "%Y-%m-%d" in c and "%Y/%m" in c for c in changes))
            self.assertTrue(any("Omitir duplicados" in c for c in changes))

            before_files = sorted(p.relative_to(dst) for p in dst.rglob("*"))
            before_state = (dst / STATE_FILE).read_bytes()
            with self.assertRaises(ResumeOptionsChanged) as ctx:
                run_organization(changed)
            self.assertEqual(ctx.exception.changes, changes)
            self.assertEqual(sorted(p.relative_to(dst) for p in dst.rglob("*")), before_files)
            self.assertEqual((dst / STATE_FILE).read_bytes(), before_state)

            # La simulación no se bloquea, solo avisa en el log
            logs: list[str] = []
            sim = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y/%m", dry_run=True)
            run_organization(sim, progress_cb=lambda p: p.log_line and logs.append(p.log_line))
            self.assertTrue(any("[AVISO]" in line and "Formato de carpetas" in line for line in logs))
            self.assertEqual((dst / STATE_FILE).read_bytes(), before_state)

            # Con confirmación sigue: lo ya copiado queda donde estaba, lo nuevo usa las opciones nuevas
            changed.allow_changed_options = True
            s = run_organization(changed)
            self.assertEqual(s.already_done, 1)
            self.assertEqual(s.copied, 1)
            self.assertTrue((dst / "2022-08-01" / "uno.jpg").is_file())
            self.assertTrue((dst / "2022" / "08" / "dos.jpg").is_file())

            # Las opciones nuevas quedan guardadas: ahora lo distinto es volver a las viejas
            changed.allow_changed_options = False
            self.assertEqual(check_resume_options(changed), [])
            self.assertEqual(len(check_resume_options(cfg)), 2)

        # Un estado de una versión anterior (sin opciones guardadas) no bloquea y desde ahí las guarda
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            dst = root / "Destino"
            src.mkdir()
            dst.mkdir()
            (src / "uno.jpg").write_bytes(_make_jpeg_with_exif("2022:08:01 10:00:00", color=(1, 2, 3)))
            (dst / STATE_FILE).write_text(
                json.dumps({"o": "viejo.jpg", "s": 1, "m": 1, "h": "x", "d": "2000/viejo.jpg"}) + "\n",
                encoding="utf-8",
            )
            legacy = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d")
            self.assertEqual(check_resume_options(legacy), [])
            self.assertEqual(run_organization(legacy).copied, 1)
            self.assertIn('"opciones"', (dst / STATE_FILE).read_text(encoding="utf-8"))

    def test_cli_resume_with_changed_options(self) -> None:
        """V2.15: en consola se pregunta; sin consola interactiva se cancela salvo --forzar-reanudar."""
        import contextlib
        import sys
        from unittest import mock

        import organizer

        class _FakeStdin:
            def __init__(self, tty: bool) -> None:
                self._tty = tty

            def isatty(self) -> bool:
                return self._tty

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            dst = root / "Destino"
            src.mkdir()
            (src / "uno.jpg").write_bytes(_make_jpeg_with_exif("2022:08:01 10:00:00", color=(1, 2, 3)))
            sink = io.StringIO()

            def cli(*extra: str) -> int:
                with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                    return organizer.main([str(src), str(dst), *extra])

            self.assertEqual(cli("--formato", "%Y-%m-%d"), 0)
            state_before = (dst / STATE_FILE).read_bytes()

            with mock.patch.object(sys, "stdin", _FakeStdin(False)):
                self.assertEqual(cli("--formato", "%Y/%m"), 2)
            self.assertEqual((dst / STATE_FILE).read_bytes(), state_before)

            with mock.patch.object(sys, "stdin", _FakeStdin(True)), mock.patch("builtins.input", return_value="n"):
                self.assertEqual(cli("--formato", "%Y/%m"), 2)
            self.assertEqual((dst / STATE_FILE).read_bytes(), state_before)

            with mock.patch.object(sys, "stdin", _FakeStdin(True)), mock.patch("builtins.input", return_value="s"):
                self.assertEqual(cli("--formato", "%Y/%m"), 0)

            with mock.patch.object(sys, "stdin", _FakeStdin(False)):
                self.assertEqual(cli("--formato", "%Y-%m-%d", "--forzar-reanudar"), 0)
            self.assertIn("antes %Y/%m, ahora %Y-%m-%d", sink.getvalue())

    def test_writes_gps_from_json_only_into_copies_without_gps(self) -> None:
        """V2.18: la ubicación del JSON se escribe en la COPIA JPEG solo si no tiene GPS propio."""
        import hashlib

        import metadata

        def sha(path: Path) -> str:
            return hashlib.sha256(path.read_bytes()).hexdigest()

        def gps_of(path: Path) -> dict:
            with Image.open(path) as im:
                return dict(im.getexif().get_ifd(0x8825))

        vegas = {"latitude": 36.1147, "longitude": -115.1728, "altitude": 610.0}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Takeout" / "Google Fotos" / "Viaje"
            src.mkdir(parents=True)
            # 21/10/2015 20:00 en Las Vegas (UTC-7) = 22/10/2015 03:00 UTC
            ts = int(datetime(2015, 10, 22, 3, 0, 0, tzinfo=timezone.utc).timestamp())

            def add(name: str, data: bytes, geo: dict | None) -> Path:
                path = src / name
                path.write_bytes(data)
                meta: dict = {"title": name, "photoTakenTime": {"timestamp": str(ts)}}
                if geo is not None:
                    meta["geoData"] = geo
                (src / f"{name}.supplemental-metadata.json").write_text(json.dumps(meta), encoding="utf-8")
                return path

            exif_gps = Image.Exif()
            own = exif_gps.get_ifd(0x8825)
            own[1], own[2], own[3], own[4] = "S", (34.0, 36.0, 0.0), "W", (58.0, 22.0, 0.0)
            exif_gps.get_ifd(0x8769)[36867] = "2015:10:21 20:00:00"
            buf = io.BytesIO()
            Image.new("RGB", (16, 16), (7, 7, 7)).save(buf, "JPEG", exif=exif_gps.tobytes())

            con_exif = add("vegas.jpg", _make_jpeg_with_exif("2015:10:21 20:00:00", color=(200, 1, 1)), vegas)
            sin_nada = add("sin_nada.jpg", _make_plain_jpeg((1, 200, 1)), vegas)
            con_gps = add("con_gps.jpg", buf.getvalue(), vegas)
            png = add("captura.png", _make_png_bytes((1, 2, 3, 255)), vegas)
            sin_ubic = add(
                "sin_ubicacion.jpg",
                _make_jpeg_with_exif("2015:10:21 20:00:00", color=(1, 1, 200)),
                {"latitude": 0.0, "longitude": 0.0, "altitude": 0.0},
            )
            originals = {p: sha(p) for p in (con_exif, sin_nada, con_gps, png, sin_ubic)}

            dst = root / "Salida"
            summary = run_organization(
                OrganizerConfig(
                    source_path=root / "Takeout",
                    dest_path=dst,
                    folder_format="%Y/%Y-%m-%d",
                    utc_offset_hours=-7,
                    use_geo_timezone=False,
                    verify_copy=True,
                )
            )
            self.assertEqual(summary.errors, 0)
            self.assertEqual(summary.copied, 5)
            self.assertEqual(summary.exif_gps_written, 2)
            self.assertEqual(summary.exif_dates_written, 1)
            for path, digest in originals.items():
                self.assertEqual(sha(path), digest, f"se modificó el original {path.name}")

            day = dst / "2015" / "2015-10-21"
            # Tenía fecha EXIF y no GPS: recibe la ubicación, la fecha queda igual y la imagen no se recomprime
            copia = day / "vegas.jpg"
            gps = gps_of(copia)
            lat, lon = metadata.read_jpeg_gps(copia.read_bytes())
            self.assertAlmostEqual(lat, 36.1147, places=4)
            self.assertAlmostEqual(lon, -115.1728, places=4)
            self.assertAlmostEqual(float(gps[6]), 610.0, places=1)
            self.assertNotIn(7, gps)  # nunca se escribe la hora GPS
            self.assertNotIn(29, gps)
            with Image.open(copia) as im:
                self.assertEqual(im.getexif().get_ifd(0x8769).get(0x9003), "2015:10:21 20:00:00")
            with Image.open(copia) as a, Image.open(con_exif) as b:
                self.assertEqual(a.tobytes(), b.tobytes())

            # Sin fecha ni GPS: recibe las dos en una sola escritura
            copia2 = day / "sin_nada.jpg"
            self.assertIsNotNone(metadata.read_jpeg_gps(copia2.read_bytes())[0])
            with Image.open(copia2) as im:
                self.assertEqual(im.getexif().get_ifd(0x8769).get(0x9003), "2015:10:21 20:00:00")

            # Ya tenía GPS propio, PNG y JSON sin ubicación real: copias idénticas al original
            self.assertEqual(sha(day / "con_gps.jpg"), originals[con_gps])
            self.assertEqual(sha(day / "captura.png"), originals[png])
            self.assertEqual(sha(day / "sin_ubicacion.jpg"), originals[sin_ubic])

            csv_text = summary.report_path.read_text(encoding="utf-8-sig")
            self.assertIn("del JSON escrita en el EXIF de la copia", csv_text)
            self.assertIn("se les escribió la ubicación del JSON (EXIF): 2", summary.summary_path.read_text(encoding="utf-8"))

            # Opción desactivada: la copia queda idéntica al original
            dst2 = root / "Salida2"
            off = run_organization(
                OrganizerConfig(
                    source_path=root / "Takeout",
                    dest_path=dst2,
                    folder_format="%Y/%Y-%m-%d",
                    utc_offset_hours=-7,
                    use_geo_timezone=False,
                    write_missing_exif_gps=False,
                )
            )
            self.assertEqual(off.exif_gps_written, 0)
            self.assertEqual(sha(dst2 / "2015" / "2015-10-21" / "vegas.jpg"), originals[con_exif])

    def test_filename_time_whatsapp_and_pixel(self) -> None:
        """V2.18: se toma la hora de los nombres de WhatsApp ("at 14.22.10") y Pixel (con milisegundos)."""
        from metadata import extract_date_from_filename as by_name

        cases = {
            "WhatsApp Image 2021-03-05 at 14.22.10.jpeg": datetime(2021, 3, 5, 14, 22, 10),
            "WhatsApp Image 2021-03-05 at 14.22.10 (1).jpeg": datetime(2021, 3, 5, 14, 22, 10),
            "WhatsApp Video 2022-07-08 at 09.15.33.mp4": datetime(2022, 7, 8, 9, 15, 33),
            "PXL_20230102_153022123.jpg": datetime(2023, 1, 2, 15, 30, 22),
            "PXL_20230102_153022123.MP.jpg": datetime(2023, 1, 2, 15, 30, 22),
            # Sin cambios respecto de antes
            "IMG_20230514_153022.jpg": datetime(2023, 5, 14, 15, 30, 22),
            "Screenshot_20210415-123456.png": datetime(2021, 4, 15, 12, 34, 56),
            "IMG-20190514-WA0001.jpg": datetime(2019, 5, 14),
            "VID_20200101_1530221234.mp4": datetime(2020, 1, 1),  # demasiados dígitos: solo el día
        }
        for name, expected in cases.items():
            self.assertEqual(by_name(name), expected, name)
        self.assertIsNone(by_name("Foto 2020-1-5.jpg"))

    def test_every_option_has_hover_help(self) -> None:
        """V2.17: cada casilla de la ventana explica qué pasa marcada y sin marcar al pasar el mouse."""
        import re
        import tkinter as tk
        from unittest import mock

        import tooltips

        app_src = (Path(__file__).parent / "app.py").read_text(encoding="utf-8")
        bool_vars = set(re.findall(r"self\.(\w+_var) = tk\.BooleanVar", app_src))
        self.assertEqual(len(bool_vars), 12)
        self.assertEqual(bool_vars, set(tooltips.OPTION_HELP))
        for key in bool_vars:
            text = tooltips.option_help_text(key)
            self.assertIn("Marcada: ", text)
            self.assertIn("Sin marcar: ", text)
            self.assertTrue(all(len(part) > 20 for part in tooltips.OPTION_HELP[key]))

        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("sin pantalla para Tkinter")
        root.withdraw()
        try:
            import app

            created: list[tuple[object, str]] = []
            real_tooltip = tooltips.Tooltip

            def record(widget: object, text: str) -> object:
                created.append((widget, text))
                return real_tooltip(widget, text)

            with mock.patch.object(app, "Tooltip", side_effect=record):
                app.TakeoutOrganizerApp(root)

            checks = [w for w, _ in created if w.winfo_class() == "TCheckbutton"]
            self.assertEqual(len(checks), 12)
            self.assertEqual(len(created), 12 + 1 + 2 + 6)  # casillas, formato, origen/destino, botones
            for widget, text in created:
                if widget.winfo_class() == "TCheckbutton":
                    self.assertIn("Sin marcar: ", text)

            # El recuadro aparece y desaparece
            tip = real_tooltip(checks[0], "ayuda")
            tip._show()
            self.assertIsNotNone(tip._tip)
            tip._hide()
            self.assertIsNone(tip._tip)
        finally:
            root.destroy()

    # ------------------------------------------------------------------ V2.19
    def test_reconciliation_every_source_file_in_one_category(self) -> None:
        """V2.22: origen (como lo cuenta Windows) = suma de categorías, con .zip contados aparte."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Takeout"
            dst = root / "Salida"
            album = src / "Takeout" / "Google Fotos" / "Viaje"
            other = src / "Takeout" / "Google Fotos" / "Copia"
            album.mkdir(parents=True)
            other.mkdir(parents=True)
            ts = int(datetime(2020, 3, 22, 15, 0, 0, tzinfo=timezone.utc).timestamp())

            def meta(title: str) -> str:
                return json.dumps({"title": title, "photoTakenTime": {"timestamp": str(ts)}})

            a_bytes = _make_jpeg_with_exif(date_orig="2020:03:22 10:00:00")
            (album / "a.jpg").write_bytes(a_bytes)
            (album / "a.jpg.json").write_text(meta("a.jpg"), encoding="utf-8")  # JSON usado
            (other / "a_copia.jpg").write_bytes(a_bytes)  # duplicado exacto
            (album / "sinfecha.png").write_bytes(_make_png_bytes((1, 2, 3, 255)))  # copiado sin fecha
            (album / "perdida.jpg.json").write_text(meta("perdida.jpg"), encoding="utf-8")  # JSON sin media
            (album / "metadatos.json").write_text(json.dumps({"title": "Viaje"}), encoding="utf-8")  # otro JSON
            (album / "desktop.ini").write_text("[x]", encoding="utf-8")  # basura
            (album / "vacio.jpg").write_bytes(b"")  # 0 bytes
            (album / "notas.txt").write_text("hola", encoding="utf-8")  # extensión no incluida
            (album / "pagina.html").write_text("<p>x</p>", encoding="utf-8")  # extensión no incluida
            with zipfile.ZipFile(src / "takeout-002.zip", "w") as zf:
                zf.writestr("Takeout/Google Fotos/Zip/d.jpg", _make_plain_jpeg((9, 9, 9)))
                zf.writestr("Takeout/Google Fotos/Zip/d.jpg.json", meta("d.jpg"))
                zf.writestr("Takeout/Google Fotos/Zip/a.jpg", a_bytes)  # duplicado dentro del zip
                zf.writestr("Takeout/archive_browser.html", "<html></html>")
            (src / "roto.zip").write_bytes(b"esto no es un zip")

            windows_files = sum(len(files) for _, _, files in os.walk(src))
            windows_bytes = sum(p.stat().st_size for p in src.rglob("*") if p.is_file())

            summary = run_organization(OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y"))
            rec = summary.reconciliation
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec.physical_files, windows_files)
            self.assertEqual(rec.physical_bytes, windows_bytes)
            self.assertEqual((rec.containers, rec.container_members, rec.containers_unreadable), (2, 4, 1))
            # 10 sueltos + 4 dentro del zip bueno + 1 zip roto
            self.assertEqual(rec.expected_entries, windows_files - 2 + 4 + 1)
            self.assertTrue(rec.balanced, rec.by_category)
            self.assertEqual(rec.unclassified, [])
            self.assertEqual(rec.count("copiado_media"), summary.copied)
            self.assertEqual(rec.count("copiado_media"), 3)  # a.jpg, sinfecha.png, d.jpg
            self.assertEqual(rec.no_date_files, summary.no_date)
            self.assertEqual(rec.count("duplicado"), summary.duplicates_skipped)
            self.assertEqual(rec.count("duplicado"), 2)
            self.assertEqual(rec.count("json_usado"), 2)
            self.assertEqual(rec.count("json_sin_media"), 1)
            self.assertEqual(rec.count("json_otro"), 1)
            self.assertEqual(rec.count("ignorado"), summary.ignored)
            self.assertEqual(rec.count("ignorado"), 5)  # desktop.ini, vacio.jpg, notas.txt, 2 html
            self.assertEqual(rec.count("error"), 1)  # roto.zip
            self.assertEqual(set(rec.ignored_by_ext), {".ini", ".jpg", ".txt", ".html"})
            self.assertEqual(rec.ignored_by_ext[".html"][0], 2)

            text = "\n".join(summary.summary_lines)
            self.assertIn("CONCILIACIÓN", text)
            self.assertIn("-> CUADRA", text)
            self.assertIn("ya incluidas arriba", text)
            self.assertIn("Ignorados por extensión", text)
            self.assertIsNotNone(rec.csv_path)
            assert rec.csv_path is not None
            recon_csv = rec.csv_path.read_text(encoding="utf-8-sig")
            self.assertIn("CUADRA", recon_csv)
            self.assertIn("ignorado_por_extension;.html;2", recon_csv)

            # El registro CSV tiene una fila por archivo analizado (el zip roto como 1 error)
            assert summary.report_path is not None
            with open(summary.report_path, encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle, delimiter=";"))
            self.assertEqual(len(rows), rec.expected_entries)
            self.assertEqual(sum(1 for r in rows if r["accion"] == "json_usado"), 2)

            status = json.loads((dst / "_estado_ordenamiento.json").read_text(encoding="utf-8"))
            self.assertTrue(status["conciliacion"]["cuadra"])
            self.assertEqual(status["conciliacion"]["archivos_origen_windows"], windows_files)

            # Segunda corrida (reanudar): todo "ya copiado", y los JSON siguen contando como usados
            summary2 = run_organization(OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y"))
            rec2 = summary2.reconciliation
            assert rec2 is not None
            self.assertTrue(rec2.balanced, rec2.by_category)
            self.assertEqual(rec2.count("ya_copiado"), 5)  # 3 copiados + 2 duplicados ya resueltos
            self.assertEqual(rec2.count("json_usado"), 2)
            self.assertEqual(rec2.count("json_sin_media"), 1)
            self.assertEqual(summary2.orphan_json, 1)

    def test_cancel_then_delete_copies_and_run_again(self) -> None:
        """V2.19: cancelar, borrar a mano lo copiado y volver a correr: se copia todo de nuevo, sin faltantes."""
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            dst = root / "Destino"
            src.mkdir()
            for i in range(6):
                (src / f"f{i}.jpg").write_bytes(_make_jpeg_with_exif(f"2022:08:0{i + 1} 10:00:00", color=(i, 2, 3)))
            (src / "repetida.jpg").write_bytes((src / "f0.jpg").read_bytes())

            cancel = threading.Event()
            copies = [0]

            def on_progress(p) -> None:
                if p.log_line and "[COPIADO]" in p.log_line:
                    copies[0] += 1
                    if copies[0] == 3:
                        cancel.set()

            cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d")
            s1 = run_organization(cfg, progress_cb=on_progress, cancel_event=cancel)
            self.assertTrue(s1.cancelled)
            self.assertEqual(s1.copied, 3)
            # V2.22: lo que no llegó a procesarse figura como "sin procesar" y la cuenta igual cierra
            assert s1.reconciliation is not None
            self.assertTrue(s1.reconciliation.balanced)
            self.assertEqual(s1.reconciliation.count("copiado_media"), 3)
            self.assertEqual(s1.reconciliation.count("sin_procesar"), 7 - 3)
            self.assertIn("sin procesar 4", reconciliation_short(s1.reconciliation))

            for copy in list(dst.rglob("*.jpg")):
                copy.unlink()

            s2 = run_organization(cfg)
            self.assertEqual(s2.already_done, 0)
            self.assertEqual(s2.copied, 6)
            self.assertEqual(s2.duplicates_skipped, 1)
            self.assertEqual(len(list(dst.rglob("*.jpg"))), 6)
            self.assertEqual(list(dst.rglob("*_1.jpg")), [])

            # Una tercera corrida ya no copia nada
            s3 = run_organization(cfg)
            self.assertEqual(s3.copied, 0)
            self.assertEqual(s3.already_done, 7)

    def test_cancel_in_the_middle_of_a_big_file_leaves_nothing_half_copied(self) -> None:
        """V2.19: Cancelar corta dentro de un archivo grande, borra el .part y no anota nada a medias."""
        import sys
        import threading

        class CancelInsideCopy(threading.Event):
            def __init__(self) -> None:
                super().__init__()
                self.chunks = 0

            def is_set(self) -> bool:  # se activa al segundo bloque de la copia
                frame = sys._getframe(1)
                while frame is not None:
                    if frame.f_code.co_name == "_copy_verified":
                        self.chunks += 1
                        if self.chunks == 2:
                            self.set()
                        break
                    frame = frame.f_back
                return super().is_set()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            dst = root / "Destino"
            src.mkdir()
            big = os.urandom(5 * 1024 * 1024 + 123)
            (src / "VID_20220801_100000.mp4").write_bytes(big)

            cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d")
            cancel = CancelInsideCopy()
            s1 = run_organization(cfg, cancel_event=cancel)
            self.assertTrue(s1.cancelled)
            self.assertEqual(s1.copied, 0)
            self.assertEqual(list(dst.rglob("*.mp4")), [])
            self.assertEqual(list(dst.rglob("*.part")), [])
            self.assertFalse((dst / TMP_DIR).exists())
            self.assertNotIn("VID_20220801", (dst / STATE_FILE).read_text(encoding="utf-8"))
            self.assertEqual((src / "VID_20220801_100000.mp4").read_bytes(), big)  # original intacto

            s2 = run_organization(cfg)
            self.assertEqual(s2.copied, 1)
            self.assertEqual((dst / "2022-08-01" / "VID_20220801_100000.mp4").read_bytes(), big)

    def test_abrupt_close_right_after_copy_does_not_duplicate(self) -> None:
        """V2.19: si la app muere justo después de dejar una copia (con fecha escrita en el EXIF),
        la próxima corrida la reconoce y no crea foto_1.jpg."""
        from unittest import mock

        import organizer

        class Killed(BaseException):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            dst = root / "Destino"
            src.mkdir()
            for i in range(3):
                (src / f"IMG_2021010{i + 1}_101010.jpg").write_bytes(_make_plain_jpeg(color=(i, 50, 60)))

            real_replace = os.replace
            calls = [0]
            on_disk_state: list[bytes] = []

            def replace_then_die(a, b):
                real_replace(a, b)
                if str(b).endswith(".jpg"):
                    calls[0] += 1
                    if calls[0] == 2:
                        # Lo que hay en el disco en el instante del "corte de luz"
                        on_disk_state.append((dst / STATE_FILE).read_bytes())
                        raise Killed()

            cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d")
            with mock.patch.object(organizer.os, "replace", side_effect=replace_then_die):
                with self.assertRaises(Killed):
                    run_organization(cfg)
            (dst / STATE_FILE).write_bytes(on_disk_state[0])  # lo que flusheó el cierre no cuenta

            s2 = run_organization(cfg)
            self.assertEqual(s2.already_done, 2)
            self.assertEqual(s2.copied, 1)
            self.assertEqual(list(dst.rglob("*_1.jpg")), [])
            self.assertEqual(len(list(dst.rglob("*.jpg"))), 3)

    def test_pause_waits_and_resume_continues(self) -> None:
        """V2.19: en pausa no se copia nada; al reanudar termina normalmente."""
        import threading
        import time as _time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "Origen"
            dst = root / "Destino"
            src.mkdir()
            for i in range(3):
                (src / f"f{i}.jpg").write_bytes(_make_jpeg_with_exif(f"2022:08:0{i + 1} 10:00:00", color=(i, 9, 9)))

            pause = threading.Event()
            pause.set()
            cancel = threading.Event()
            phases: list[str] = []
            result: list[object] = []
            cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d")
            worker = threading.Thread(
                target=lambda: result.append(
                    run_organization(
                        cfg, progress_cb=lambda p: phases.append(p.phase), cancel_event=cancel, pause_event=pause
                    )
                )
            )
            worker.start()
            _time.sleep(0.6)
            self.assertTrue(worker.is_alive())
            self.assertIn("paused", phases)
            self.assertEqual(list(dst.rglob("*.jpg")), [])

            pause.clear()
            worker.join(10)
            self.assertFalse(worker.is_alive())
            self.assertIn("resumed", phases)
            self.assertEqual(result[0].copied, 3)

            # Cancelar estando en pausa también destraba la corrida
            dst2 = root / "Destino2"
            pause.set()
            cancel2 = threading.Event()
            out: list[object] = []
            cfg2 = OrganizerConfig(source_path=src, dest_path=dst2, folder_format="%Y-%m-%d")
            w2 = threading.Thread(
                target=lambda: out.append(run_organization(cfg2, cancel_event=cancel2, pause_event=pause))
            )
            w2.start()
            _time.sleep(0.4)
            cancel2.set()
            w2.join(10)
            self.assertFalse(w2.is_alive())
            self.assertTrue(out[0].cancelled)
            self.assertEqual(list(dst2.rglob("*.jpg")), [])

    def test_cli_first_ctrl_c_cancels_cleanly(self) -> None:
        """V2.19: en consola, el primer Ctrl+C pide cancelar limpio y el segundo corta ya."""
        import signal
        import threading

        from organizer import _install_ctrl_c_handler

        before = signal.getsignal(signal.SIGINT)
        event = threading.Event()
        restore = _install_ctrl_c_handler(event)
        try:
            handler = signal.getsignal(signal.SIGINT)
            handler(signal.SIGINT, None)
            self.assertTrue(event.is_set())
            with self.assertRaises(KeyboardInterrupt):
                handler(signal.SIGINT, None)
        finally:
            restore()
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_timezone_hint_only_when_it_matters(self) -> None:
        """V2.19: sin timezonefinder ya no se avisa siempre al arrancar; solo se informa (una vez,
        al final) cuántas fotos con ubicación en el JSON usaron la hora de la PC."""
        from unittest import mock

        import organizer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            album = root / "Takeout" / "Google Fotos" / "Viaje"
            album.mkdir(parents=True)
            ts = int(datetime(2023, 6, 30, 23, 0, 0, tzinfo=timezone.utc).timestamp())
            (album / "con_lugar.jpg").write_bytes(_make_plain_jpeg((1, 20, 30)))
            (album / "con_lugar.jpg.json").write_text(
                json.dumps(
                    {
                        "title": "con_lugar.jpg",
                        "photoTakenTime": {"timestamp": str(ts)},
                        "geoData": {"latitude": 35.68, "longitude": 139.76, "altitude": 0.0},
                    }
                ),
                encoding="utf-8",
            )
            (album / "con_exif.jpg").write_bytes(_make_jpeg_with_exif("2022:01:01 10:00:00", color=(3, 3, 3)))

            lines: list[str] = []
            with mock.patch.object(organizer, "geo_timezone_available", return_value=False):
                s = run_organization(
                    OrganizerConfig(source_path=root / "Takeout", dest_path=root / "Salida"),
                    progress_cb=lambda p: lines.append(p.log_line or ""),
                )
            self.assertEqual(s.geo_tz_missing, 1)
            self.assertFalse(any("[AVISO]" in ln and "timezonefinder" in ln for ln in lines))
            self.assertEqual(sum("[INFO]" in ln and "timezonefinder" in ln for ln in lines), 1)
            self.assertTrue(any(ln.startswith("Nota: 1 fotos") for ln in s.summary_lines))

            # Sin fotos con ubicación en el JSON no se dice nada
            (album / "con_lugar.jpg.json").unlink()
            lines.clear()
            with mock.patch.object(organizer, "geo_timezone_available", return_value=False):
                s2 = run_organization(
                    OrganizerConfig(source_path=root / "Takeout", dest_path=root / "Salida2"),
                    progress_cb=lambda p: lines.append(p.log_line or ""),
                )
            self.assertEqual(s2.geo_tz_missing, 0)
            self.assertFalse(any("timezonefinder" in ln for ln in lines))

    def test_gui_pause_resume_and_cancel_buttons(self) -> None:
        """V2.19: la ventana tiene Pausar/Reanudar y Cancelar, y cerrar con la X en plena copia cancela limpio."""
        import threading
        import time as _time
        import tkinter as tk
        from tkinter import messagebox
        from unittest import mock

        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("sin pantalla para Tkinter")
        root.withdraw()
        try:
            import app

            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "Origen"
                dst = Path(tmp) / "Destino"
                src.mkdir()
                for i in range(3):
                    (src / f"f{i}.jpg").write_bytes(
                        _make_jpeg_with_exif(f"2022:08:0{i + 1} 10:00:00", color=(i, 7, 7))
                    )
                ui = app.TakeoutOrganizerApp(root)
                self.assertEqual(str(ui.btn_pause["state"]), "disabled")
                ui.source_var.set(str(src))
                ui.dest_var.set(str(dst))

                started = threading.Event()
                real_run = app.run_organization

                def slow_start(cfg, progress_cb=None, cancel_event=None, pause_event=None):
                    # Pausa antes de arrancar para poder mirar la ventana con el proceso frenado
                    started.set()
                    while not ui._pause_event.is_set() and not ui._cancel_event.is_set():
                        _time.sleep(0.01)
                    return real_run(cfg, progress_cb, cancel_event, pause_event)

                def pump(seconds: float) -> None:
                    end = _time.time() + seconds
                    while _time.time() < end:
                        root.update()
                        _time.sleep(0.02)

                with mock.patch.object(app, "run_organization", side_effect=slow_start), mock.patch.object(
                    messagebox, "askyesno", return_value=True
                ), mock.patch.object(messagebox, "showinfo") as info:
                    ui._start_run(dry_run=False)
                    self.assertEqual(str(ui.btn_pause["state"]), "normal")
                    ui._toggle_pause()
                    self.assertEqual(ui.btn_pause["text"], "Reanudar")
                    pump(0.5)
                    self.assertTrue(ui._worker.is_alive())
                    self.assertEqual(list(dst.rglob("*.jpg")), [])

                    ui._toggle_pause()
                    self.assertEqual(ui.btn_pause["text"], "Pausar")
                    for _ in range(300):
                        pump(0.02)
                        if not ui._worker.is_alive() and info.called:
                            break
                    self.assertEqual(len(list(dst.rglob("*.jpg"))), 3)
                    self.assertEqual(str(ui.btn_pause["state"]), "disabled")
                    self.assertEqual(str(ui.btn_cancel["state"]), "disabled")

                    # Cerrar con la X sin nada corriendo cierra directo; corriendo, pregunta y cancela
                    dst2 = Path(tmp) / "Destino2"
                    ui.dest_var.set(str(dst2))
                    ui._start_run(dry_run=False)
                    ui._toggle_pause()
                    with mock.patch.object(root, "destroy") as destroyed:
                        ui._on_close()
                        self.assertTrue(ui._cancel_event.is_set())
                        for _ in range(300):
                            pump(0.02)
                            if destroyed.called:
                                break
                        self.assertTrue(destroyed.called)
                    self.assertEqual(list(dst2.rglob("*.jpg")), [])
        finally:
            root.destroy()


class TestStartFreshAndRunStatus(unittest.TestCase):
    """V2.21: empezar de cero archivando lo anterior y marca visible de cómo terminó la corrida."""

    def _setup(self, root: Path, n: int = 4) -> tuple[Path, Path]:
        src = root / "Origen"
        dst = root / "Destino"
        src.mkdir()
        for i in range(n):
            (src / f"f{i}.jpg").write_bytes(_make_jpeg_with_exif(f"2022:08:0{i + 1} 10:00:00", color=(i, 9, 9)))
        return src, dst

    @staticmethod
    def _snapshot(folder: Path) -> dict[str, bytes]:
        return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}

    def test_start_fresh_archives_previous_and_copies_everything_again(self) -> None:
        import threading

        from organizer import ARCHIVE_PREFIX, ARCHIVE_README, RUN_STATUS_JSON, check_resume_options

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = self._setup(root)
            originals = self._snapshot(src)

            # Primera corrida con un formato, cancelada a mitad de camino
            cancel = threading.Event()
            seen = [0]

            def on_progress(p) -> None:
                if p.log_line and "[COPIADO]" in p.log_line:
                    seen[0] += 1
                    if seen[0] == 2:
                        cancel.set()

            old = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y/%Y-%m-%d")
            s1 = run_organization(old, progress_cb=on_progress, cancel_event=cancel)
            self.assertTrue(s1.cancelled)
            self.assertEqual(s1.final_state, "cancelado")
            self.assertTrue((dst / "!ORDENAMIENTO_SIN_TERMINAR.txt").is_file())

            # Segunda con otro formato y "empezar de cero"
            new = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y/%Y-%m", archive_previous=True)
            self.assertTrue(check_resume_options(new))
            logs: list[str] = []
            s2 = run_organization(new, progress_cb=lambda p: p.log_line and logs.append(p.log_line))
            self.assertEqual(s2.already_done, 0)
            self.assertEqual(s2.copied, 4)
            self.assertEqual(s2.final_state, "completo")
            archived = s2.archived_previous_path
            self.assertIsNotNone(archived)
            self.assertTrue(archived.name.startswith(ARCHIVE_PREFIX + "INCOMPLETO_"))
            self.assertTrue(any("Se empieza de cero" in line for line in logs))

            # Lo viejo quedó entero dentro de la carpeta archivada, con su LEEME
            readme = (archived / ARCHIVE_README).read_text(encoding="utf-8")
            self.assertIn("NO había terminado", readme)
            self.assertIn("Formato de carpetas", readme)
            self.assertEqual(len(list((archived / "2022").rglob("*.jpg"))), 2)
            self.assertTrue((archived / STATE_FILE).is_file())
            self.assertTrue((archived / "!ORDENAMIENTO_SIN_TERMINAR.txt").is_file())

            # En la raíz: solo el formato nuevo, sin mezcla, y marcado COMPLETO
            top = sorted(p.name for p in dst.iterdir())
            self.assertIn("!ORDENAMIENTO_COMPLETO.txt", top)
            self.assertNotIn("!ORDENAMIENTO_SIN_TERMINAR.txt", top)
            self.assertEqual(sorted(p.name for p in (dst / "2022").iterdir()), ["2022-08"])
            self.assertEqual(len(list((dst / "2022" / "2022-08").glob("*.jpg"))), 4)
            self.assertEqual(json.loads((dst / RUN_STATUS_JSON).read_text(encoding="utf-8"))["estado"], "completo")
            self.assertEqual(check_resume_options(new), [])

            # Una tercera vez con otro formato: la carpeta archivada anterior no se mete dentro de la nueva
            third = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d", archive_previous=True)
            s3 = run_organization(third)
            self.assertEqual(s3.copied, 4)
            self.assertTrue(s3.archived_previous_path.name.startswith(ARCHIVE_PREFIX + "COMPLETO_"))
            self.assertNotEqual(s3.archived_previous_path, archived)
            self.assertTrue(archived.is_dir())
            self.assertFalse((s3.archived_previous_path / archived.name).exists())
            self.assertIn("terminado completo", (s3.archived_previous_path / ARCHIVE_README).read_text(encoding="utf-8"))

            # Los originales nunca se tocaron
            self.assertEqual(self._snapshot(src), originals)

    def test_archive_never_moves_the_source_inside_destination(self) -> None:
        from organizer import ARCHIVE_README, archive_previous_run

        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "Destino"
            src = dst / "Takeout" / "Fotos"
            src.mkdir(parents=True)
            (src / "a.jpg").write_bytes(b"x")
            (dst / "2020").mkdir()
            (dst / "2020" / "b.jpg").write_bytes(b"y")
            (dst / STATE_FILE).write_text("", encoding="utf-8")
            archived = archive_previous_run(dst, source=src)
            self.assertTrue((src / "a.jpg").is_file())
            self.assertTrue((archived / "2020" / "b.jpg").is_file())
            self.assertIn("contiene el origen", (archived / ARCHIVE_README).read_text(encoding="utf-8"))

    def test_archive_failure_halfway_puts_everything_back(self) -> None:
        from unittest import mock

        import organizer
        from organizer import ArchiveError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = self._setup(root)
            run_organization(OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y/%Y-%m-%d"))
            before = self._snapshot(dst)
            names_before = sorted(p.name for p in dst.iterdir())

            real_replace = os.replace
            calls = [0]

            def flaky(a, b):
                calls[0] += 1
                if calls[0] == 3:
                    raise PermissionError(13, "El archivo está en uso")
                return real_replace(a, b)

            new = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y/%Y-%m", archive_previous=True)
            with mock.patch.object(organizer.os, "replace", side_effect=flaky):
                with self.assertRaises(ArchiveError) as ctx:
                    run_organization(new)
            self.assertIn("Se dejó todo como estaba", str(ctx.exception))
            self.assertEqual(sorted(p.name for p in dst.iterdir()), names_before)
            self.assertEqual(self._snapshot(dst), before)

            # Y después, sin el problema, funciona
            self.assertEqual(run_organization(new).copied, 4)

    def test_status_file_complete_cut_and_unexpected_error(self) -> None:
        from unittest import mock

        import organizer
        from organizer import RUN_STATUS_JSON

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = self._setup(root)
            cfg = OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y-%m-%d")

            # La simulación no deja marca
            run_organization(OrganizerConfig(source_path=src, dest_path=dst, dry_run=True))
            self.assertFalse((dst / RUN_STATUS_JSON).exists())
            self.assertEqual(list(dst.glob("!ORDENAMIENTO_*")), [])

            # Mientras corre dice EN CURSO / SIN TERMINAR
            during: list[dict] = []

            def peek(p) -> None:
                if p.log_line and "[COPIADO]" in p.log_line and not during:
                    during.append(json.loads((dst / RUN_STATUS_JSON).read_text(encoding="utf-8")))
                    self.assertTrue((dst / "!ORDENAMIENTO_SIN_TERMINAR.txt").is_file())

            s = run_organization(cfg, progress_cb=peek)
            self.assertEqual(during[0]["estado"], "en_curso")
            self.assertIsNone(during[0]["fin"])
            self.assertEqual(s.final_state, "completo")
            self.assertEqual([p.name for p in dst.glob("!ORDENAMIENTO_*")], ["!ORDENAMIENTO_COMPLETO.txt"])
            txt = (dst / "!ORDENAMIENTO_COMPLETO.txt").read_text(encoding="utf-8-sig")
            self.assertIn("ESTADO DEL ORDENAMIENTO: COMPLETO", txt)
            self.assertIn(version.APP_VERSION, txt)
            self.assertIn("Formato de carpetas: %Y-%m-%d", txt)
            data = json.loads((dst / RUN_STATUS_JSON).read_text(encoding="utf-8"))
            self.assertEqual(data["resultado"]["copiados"], 4)
            self.assertEqual(data["version"], version.APP_VERSION)
            self.assertIsNotNone(data["fin"])
            self.assertIn("Estado: COMPLETO", "\n".join(s.summary_lines))

            # Cierre de golpe: queda "en_curso"; la próxima corrida lo detecta y lo deja en el historial
            data["estado"] = "en_curso"
            data["fin"] = None
            (dst / RUN_STATUS_JSON).write_text(json.dumps(data), encoding="utf-8")
            logs: list[str] = []
            s2 = run_organization(cfg, progress_cb=lambda p: p.log_line and logs.append(p.log_line))
            self.assertTrue(any("se cortó de golpe" in line for line in logs))
            self.assertIsNotNone(s2.previous_run_cut)
            data2 = json.loads((dst / RUN_STATUS_JSON).read_text(encoding="utf-8"))
            self.assertEqual(data2["estado"], "completo")
            self.assertEqual(data2["corridas_anteriores"][-1]["estado"], "en_curso")

            # Error inesperado: queda SIN TERMINAR con el motivo, y el error sigue saliendo
            with mock.patch.object(organizer._TakeoutRunner, "_run_inner", side_effect=RuntimeError("se rompió")):
                with self.assertRaises(RuntimeError):
                    run_organization(cfg)
            self.assertEqual([p.name for p in dst.glob("!ORDENAMIENTO_*")], ["!ORDENAMIENTO_SIN_TERMINAR.txt"])
            data3 = json.loads((dst / RUN_STATUS_JSON).read_text(encoding="utf-8"))
            self.assertEqual(data3["estado"], "detenido")
            self.assertIn("se rompió", data3["detalle"])

    def test_cli_start_fresh(self) -> None:
        import contextlib
        import sys
        from unittest import mock

        import organizer

        class _Tty:
            def isatty(self) -> bool:
                return True

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, dst = self._setup(root, n=2)
            sink = io.StringIO()

            def cli(*extra: str) -> int:
                with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                    return organizer.main([str(src), str(dst), *extra])

            self.assertEqual(cli("--formato", "%Y-%m-%d"), 0)
            self.assertEqual(cli("--formato", "%Y/%m", "--empezar-de-cero"), 0)
            self.assertEqual(len(list(dst.glob(organizer.ARCHIVE_PREFIX + "*"))), 1)
            self.assertTrue((dst / "2022" / "08").is_dir())
            with mock.patch.object(sys, "stdin", _Tty()), mock.patch("builtins.input", return_value="e"):
                self.assertEqual(cli("--formato", "%Y"), 0)
            self.assertEqual(len(list(dst.glob(organizer.ARCHIVE_PREFIX + "*"))), 2)
            self.assertIn("[E] Empezar de cero", sink.getvalue())

    def test_gui_three_option_dialog_and_final_state(self) -> None:
        import time as _time
        import tkinter as tk
        from tkinter import messagebox
        from unittest import mock

        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("sin pantalla para Tkinter")
        root.withdraw()
        try:
            import app

            # El diálogo devuelve lo que se toca; la X equivale a Cancelar
            for key in ("archive", "continue", "cancel", None):
                def press(k=key) -> None:
                    wins = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
                    if not wins:
                        root.after(20, press)
                        return
                    if k is None:
                        wins[-1].close()
                    else:
                        wins[-1].buttons[k].invoke()

                root.after(20, press)
                got = app.ask_choice(
                    root, "t", "m", [("archive", "A"), ("continue", "C"), ("cancel", "X")], "archive", "cancel"
                )
                self.assertEqual(got, key or "cancel")

            with tempfile.TemporaryDirectory() as tmp:
                src, dst = self._setup(Path(tmp), n=2)
                run_organization(OrganizerConfig(source_path=src, dest_path=dst, folder_format="%Y/%Y-%m-%d"))
                ui = app.TakeoutOrganizerApp(root)
                ui.source_var.set(str(src))
                ui.dest_var.set(str(dst))
                ui.format_label_var.set("AAAA / AAAA-MM (ej: 2023/2023-05)")
                with mock.patch.object(messagebox, "askyesno", return_value=True), mock.patch.object(
                    ui, "_ask_options_changed", return_value="archive"
                ) as asked, mock.patch.object(messagebox, "showinfo") as info, mock.patch.object(
                    messagebox, "showwarning"
                ) as warn:
                    ui._start_run(dry_run=False)
                    self.assertTrue(asked.called)
                    for _ in range(400):
                        root.update()
                        _time.sleep(0.01)
                        if info.called or warn.called:
                            break
                    self.assertTrue(info.called)
                    self.assertFalse(warn.called)
                    title, body = info.call_args[0]
                    self.assertEqual(title, "Ordenamiento COMPLETO")
                    self.assertIn("!ORDENAMIENTO_COMPLETO.txt", body)
                    self.assertIn("_Ordenamiento_anterior_", body)
                    self.assertIn("Conciliación: Windows ve", body)  # V2.22
                    self.assertIn("CUADRA (diferencia 0)", body)
                    self.assertIn("de esos, sin fecha", body)
                    self.assertEqual(ui.status_var.get(), "Ordenamiento COMPLETO")
                self.assertEqual(sorted(p.name for p in (dst / "2022").iterdir()), ["2022-08"])
        finally:
            root.destroy()


class TestDependencyAutoInstall(unittest.TestCase):
    """V2.20: la app instala sola lo que le falta, sin internet sigue y avisa una sola vez."""

    def setUp(self) -> None:
        from unittest import mock

        import deps

        self.deps = deps
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "dependencias.json"
        self.missing: set[str] = set()
        self.calls: list[list[str]] = []
        self.patches = [
            mock.patch.object(deps, "is_missing", side_effect=lambda d: d.module in self.missing),
            mock.patch.object(deps, "_refresh_import_paths", lambda: None),
            mock.patch.dict(os.environ, {deps.ENV_DISABLE: ""}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _runner(self, online: bool):
        def run(cmd: list[str], on_line) -> int:
            self.calls.append(cmd)
            if cmd[1:4] == ["-m", "pip", "--version"]:
                return 0
            if not online:
                on_line("WARNING: Retrying ... Failed to establish a new connection: getaddrinfo failed")
                on_line("ERROR: Could not find a version that satisfies the requirement timezonefinder")
                return 1
            for spec in cmd[cmd.index("install") + 1 :]:
                for d in self.deps.DEPENDENCIES:
                    if spec == d.spec:
                        self.missing.discard(d.module)
            return 0

        return run

    def _installs(self) -> list[list[str]]:
        return [c for c in self.calls if "install" in c]

    def test_installs_missing_with_same_python(self) -> None:
        import contextlib

        self.missing = {"timezonefinder", "tzdata"}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ok = self.deps.ensure_dependencies_cli(state_path=self.state, runner=self._runner(online=True))
        self.assertTrue(ok)
        self.assertEqual(self.missing, set())
        cmd = self._installs()[0]
        self.assertEqual(cmd[1:4], ["-m", "pip", "install"])
        self.assertIn("timezonefinder>=6.0", cmd)
        self.assertIn("tzdata", cmd)
        self.assertNotIn("Pillow>=10.0", cmd)  # lo que ya está no se reinstala
        self.assertIn("Listo", err.getvalue())

        # Ya instalado: el siguiente arranque no llama a pip.
        self.calls.clear()
        self.assertTrue(self.deps.ensure_dependencies_cli(state_path=self.state, runner=self._runner(online=True)))
        self.assertEqual(self.calls, [])

    def test_offline_keeps_going_warns_once_and_retries_at_most_daily(self) -> None:
        import contextlib
        from unittest import mock

        self.missing = {"timezonefinder"}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ok = self.deps.ensure_dependencies_cli(state_path=self.state, runner=self._runner(online=False))
        self.assertTrue(ok)  # opcional: la app arranca igual
        self.assertIn("AVISO", err.getvalue())
        self.assertIn("internet", err.getvalue())
        self.assertIn("timezonefinder", json.loads(self.state.read_text(encoding="utf-8"))["avisado"])

        # Arranque enseguida: ni intenta (no demora) ni avisa.
        self.calls.clear()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertTrue(self.deps.ensure_dependencies_cli(state_path=self.state, runner=self._runner(online=False)))
        self.assertEqual(self.calls, [])
        self.assertEqual(err.getvalue(), "")

        # Un día después reintenta, pero sigue sin internet: no repite el aviso.
        later = time.time() + self.deps.RETRY_AFTER_SECONDS + 60
        err = io.StringIO()
        with mock.patch.object(self.deps.time, "time", return_value=later), contextlib.redirect_stderr(err):
            self.assertTrue(self.deps.ensure_dependencies_cli(state_path=self.state, runner=self._runner(online=False)))
        self.assertEqual(len(self._installs()), 1)
        self.assertNotIn("AVISO", err.getvalue())

        # Con internet de nuevo, se instala.
        with mock.patch.object(self.deps.time, "time", return_value=later + 2 * self.deps.RETRY_AFTER_SECONDS):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertTrue(
                    self.deps.ensure_dependencies_cli(state_path=self.state, runner=self._runner(online=True))
                )
        self.assertEqual(self.missing, set())

    def test_missing_pillow_without_internet_stops_with_clear_message(self) -> None:
        import contextlib

        self.missing = {"PIL"}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ok = self.deps.ensure_dependencies_cli(state_path=self.state, runner=self._runner(online=False))
        self.assertFalse(ok)
        self.assertIn("Pillow", err.getvalue())
        self.assertIn("pip install -r requirements.txt", err.getvalue())
        # La obligatoria se reintenta siempre (sin esperar un día).
        self.calls.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            self.deps.ensure_dependencies_cli(state_path=self.state, runner=self._runner(online=False))
        self.assertEqual(len(self._installs()), 1)

    def test_no_autoinstall_when_packaged_or_disabled(self) -> None:
        from unittest import mock

        self.missing = {"timezonefinder"}
        with mock.patch.object(self.deps.sys, "frozen", True, create=True):
            self.assertEqual(self.deps.plan(self.state).to_install, [])
        with mock.patch.dict(os.environ, {self.deps.ENV_DISABLE: "1"}):
            self.assertEqual(self.deps.plan(self.state).to_install, [])
        self.assertEqual([d.pip_name for d in self.deps.plan(self.state).to_install], ["timezonefinder"])

    def test_pip_command_uses_user_dir_only_when_needed(self) -> None:
        from unittest import mock

        tz = [d for d in self.deps.DEPENDENCIES if d.pip_name == "timezonefinder"]
        with mock.patch.object(self.deps, "_needs_user_install", return_value=True):
            self.assertIn("--user", self.deps.build_pip_command(tz, python="py"))
        with mock.patch.object(self.deps, "_needs_user_install", return_value=False):
            cmd = self.deps.build_pip_command(tz, python="py")
        self.assertNotIn("--user", cmd)
        self.assertEqual(cmd[:4], ["py", "-m", "pip", "install"])
        # pythonw.exe (sin consola) -> python.exe del mismo Python.
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "python.exe").write_bytes(b"")
            with mock.patch.object(self.deps.sys, "executable", str(Path(td) / "pythonw.exe")):
                self.assertEqual(self.deps._python_for_subprocess(), str(Path(td) / "python.exe"))

    def test_gui_shows_progress_window_and_closes(self) -> None:
        import tkinter as tk
        from tkinter import messagebox
        from unittest import mock

        try:
            probe = tk.Tk()
            probe.destroy()
        except tk.TclError:
            self.skipTest("sin pantalla para Tkinter")
        self.missing = {"timezonefinder"}
        with mock.patch.object(messagebox, "showwarning") as warn, mock.patch.object(messagebox, "showerror") as error:
            self.assertTrue(self.deps.ensure_dependencies_gui(state_path=self.state, runner=self._runner(online=True)))
            warn.assert_not_called()
            error.assert_not_called()
            self.missing = {"timezonefinder"}
            self.assertTrue(self.deps.ensure_dependencies_gui(state_path=self.state, runner=self._runner(online=False)))
            warn.assert_called_once()
            error.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
