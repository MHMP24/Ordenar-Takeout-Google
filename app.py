"""Interfaz gráfica (Tkinter) para organizar backups de Google Takeout por fecha.

Versión actual registrada en version.py — Creado por Claude.
"""

from __future__ import annotations

import os
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Optional

if __name__ == "__main__":
    # V2.20: instala sola lo que falte (Pillow, timezonefinder, tzdata) ANTES de importar el
    # motor, que necesita Pillow. Mostrando una ventanita de avance; sin internet sigue igual.
    import deps

    if not deps.ensure_dependencies(gui=True):
        raise SystemExit(1)

from organizer import (
    ARCHIVE_PREFIX,
    FOLDER_FORMATS,
    RUN_STATE_TITLES,
    OrganizerConfig,
    OrganizerSummary,
    ProgressUpdate,
    _fmt_bytes,
    _show_path,
    audit_duplicates_from_csv,
    check_resume_options,
    reconciliation_short,
    read_run_status,
    run_organization,
)
from tooltips import CONTROL_HELP, Tooltip, option_help_text
from version import APP_SIGNATURE, VERSION_LABEL


class TakeoutOrganizerApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"Organizador de Backup Google Takeout por Fecha — {VERSION_LABEL}")
        self.root.geometry("880x720")
        self.root.minsize(780, 620)

        self._queue: queue.Queue[object] = queue.Queue()
        self._cancel_event: Optional[threading.Event] = None
        self._pause_event: Optional[threading.Event] = None
        self._close_when_done = False
        self._worker: Optional[threading.Thread] = None
        self._pb_mode: str = "determinate"

        self.source_var = tk.StringVar()
        self.dest_var = tk.StringVar()
        self.format_label_var = tk.StringVar(value=list(FOLDER_FORMATS.keys())[0])

        self.scan_archives_var = tk.BooleanVar(value=True)
        self.skip_json_var = tk.BooleanVar(value=True)
        self.skip_dups_var = tk.BooleanVar(value=True)
        self.fast_dry_run_var = tk.BooleanVar(value=False)
        self.verify_copy_var = tk.BooleanVar(value=False)
        self.use_filename_var = tk.BooleanVar(value=True)
        self.use_fs_fallback_var = tk.BooleanVar(value=False)
        self.apply_mtime_var = tk.BooleanVar(value=True)
        self.write_exif_var = tk.BooleanVar(value=True)
        self.write_gps_var = tk.BooleanVar(value=True)
        self.include_other_var = tk.BooleanVar(value=False)
        self.prefer_json_var = tk.BooleanVar(value=False)

        self.status_var = tk.StringVar(
            value="Listo. Seleccioná la carpeta o archivo de origen y una carpeta destino fuera del origen."
        )
        self.stats_var = tk.StringVar(
            value="Copiados: 0 (0 B)  |  Duplicados: 0  |  Ya copiados: 0  |  Ignorados: 0  |  Errores: 0"
        )

        self._build_ui()
        # V2.19: cerrar la ventana con la X en plena copia pregunta y cancela limpio
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_queue)

    def _build_ui(self) -> None:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")

        main = ttk.Frame(self.root, padding=12)
        main.pack(fill=tk.BOTH, expand=True)

        header = ttk.Label(
            main,
            text="Organizador recursivo, reanudable y seguro de fotos y videos por fecha real",
            font=("Segoe UI", 11, "bold"),
        )
        header.pack(anchor="w")
        sub = ttk.Label(
            main,
            text="Recorre carpetas y archivos .zip/.tgz sin modificar los originales. Si se corta, podés reanudar.",
            foreground="#555555",
        )
        sub.pack(anchor="w", pady=(1, 8))

        # 1. Origen y Destino
        paths_frame = ttk.LabelFrame(main, text="1. Origen y Destino", padding=8)
        paths_frame.pack(fill=tk.X, pady=(0, 8))
        paths_frame.columnconfigure(1, weight=1)

        ttk.Label(paths_frame, text="Origen (Lexar / Takeout):").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
        src_entry = ttk.Entry(paths_frame, textvariable=self.source_var)
        src_entry.grid(row=0, column=1, sticky="ew", pady=3)
        Tooltip(src_entry, CONTROL_HELP["source"])
        btn_src_frame = ttk.Frame(paths_frame)
        btn_src_frame.grid(row=0, column=2, padx=(8, 0), pady=3)
        ttk.Button(btn_src_frame, text="Carpeta...", command=self._pick_source_dir).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btn_src_frame, text="Archivo .zip/.tgz...", command=self._pick_source_file).pack(side=tk.LEFT)

        ttk.Label(paths_frame, text="Carpeta Destino:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
        dest_entry = ttk.Entry(paths_frame, textvariable=self.dest_var)
        dest_entry.grid(row=1, column=1, sticky="ew", pady=3)
        Tooltip(dest_entry, CONTROL_HELP["dest"])
        ttk.Button(paths_frame, text="Elegir destino...", command=self._pick_dest_dir).grid(
            row=1, column=2, sticky="ew", padx=(8, 0), pady=3
        )

        # 2. Organización y Opciones
        opts_frame = ttk.LabelFrame(main, text="2. Organización y Opciones", padding=8)
        opts_frame.pack(fill=tk.X, pady=(0, 8))
        opts_frame.columnconfigure(0, weight=1)
        opts_frame.columnconfigure(1, weight=1)

        fmt_row = ttk.Frame(opts_frame)
        fmt_row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Label(fmt_row, text="Estructura de carpetas:").pack(side=tk.LEFT, padx=(0, 8))
        fmt_combo = ttk.Combobox(
            fmt_row,
            textvariable=self.format_label_var,
            values=list(FOLDER_FORMATS.keys()),
            state="readonly",
            width=44,
        )
        fmt_combo.pack(side=tk.LEFT)
        Tooltip(fmt_combo, CONTROL_HELP["format"])

        checks_left = [
            (self.scan_archives_var, "scan_archives_var", "Abrir también archivos .zip / .tgz / .tar.gz internos"),
            (self.skip_json_var, "skip_json_var", "No copiar .json de Takeout (solo leer photoTakenTime)"),
            (self.skip_dups_var, "skip_dups_var", "Omitir duplicados exactos globales (tamaño + SHA-256)"),
            (self.fast_dry_run_var, "fast_dry_run_var", "Simulación rápida (sin calcular SHA-256 de duplicados)"),
            (self.verify_copy_var, "verify_copy_var", "Verificar cada copia releyendo SHA-256 del destino"),
            (self.write_exif_var, "write_exif_var", "Escribir la fecha en copias JPEG que no la tienen (nunca en originales)"),
        ]
        checks_right = [
            (self.use_filename_var, "use_filename_var", "Leer fecha del nombre si falta metadata (IMG_20230514_...)"),
            (self.use_fs_fallback_var, "use_fs_fallback_var", "Usar fecha en disco si falta metadata (si no: _SIN_FECHA)"),
            (self.apply_mtime_var, "apply_mtime_var", "Poner la fecha de captura como creación y modificación de la copia"),
            (self.include_other_var, "include_other_var", "Copiar también otros archivos (PDF, CSV) a _OTROS"),
            (self.prefer_json_var, "prefer_json_var", "Priorizar .json de Takeout sobre EXIF/QuickTime internos"),
            (self.write_gps_var, "write_gps_var", "Escribir la ubicación del JSON en copias JPEG sin GPS (nunca en originales)"),
        ]
        # V2.17: cada casilla muestra al pasar el mouse qué pasa marcada y sin marcar
        for idx, (var, key, label) in enumerate(checks_left, start=1):
            check = ttk.Checkbutton(opts_frame, text=label, variable=var)
            check.grid(row=idx, column=0, sticky="w", padx=(0, 12), pady=1)
            Tooltip(check, option_help_text(key))
        for idx, (var, key, label) in enumerate(checks_right, start=1):
            check = ttk.Checkbutton(opts_frame, text=label, variable=var)
            check.grid(row=idx, column=1, sticky="w", pady=1)
            Tooltip(check, option_help_text(key))

        # Acciones
        act_frame = ttk.Frame(main)
        act_frame.pack(fill=tk.X, pady=(0, 8))

        self.btn_simulate = ttk.Button(
            act_frame,
            text="Simular (Vista previa sin copiar)",
            command=lambda: self._start_run(dry_run=True),
        )
        self.btn_simulate.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_run = ttk.Button(
            act_frame,
            text="Copiar y organizar archivos",
            command=lambda: self._start_run(dry_run=False),
        )
        self.btn_run.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_pause = ttk.Button(act_frame, text="Pausar", command=self._toggle_pause, state=tk.DISABLED)
        self.btn_pause.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_cancel = ttk.Button(act_frame, text="Cancelar", command=self._cancel_run, state=tk.DISABLED)
        self.btn_cancel.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_audit_dups = ttk.Button(
            act_frame,
            text="Auditar duplicados (CSV)...",
            command=self._audit_duplicates_csv,
        )
        self.btn_audit_dups.pack(side=tk.LEFT, padx=(0, 8))

        self.btn_open_dest = ttk.Button(act_frame, text="Abrir carpeta destino", command=self._open_dest)
        self.btn_open_dest.pack(side=tk.RIGHT)

        for button, key in (
            (self.btn_simulate, "simulate"),
            (self.btn_run, "run"),
            (self.btn_pause, "pause"),
            (self.btn_cancel, "cancel"),
            (self.btn_audit_dups, "audit"),
            (self.btn_open_dest, "open_dest"),
        ):
            Tooltip(button, CONTROL_HELP[key])

        # 3. Progreso y Registro
        prog_frame = ttk.LabelFrame(main, text="3. Progreso", padding=8)
        prog_frame.pack(fill=tk.BOTH, expand=True)

        self.progress_bar = ttk.Progressbar(prog_frame, mode="determinate", maximum=100, value=0)
        self.progress_bar.pack(fill=tk.X, pady=(0, 5))

        ttk.Label(prog_frame, textvariable=self.stats_var, font=("Segoe UI", 9, "bold")).pack(anchor="w")
        ttk.Label(prog_frame, textvariable=self.status_var, foreground="#444444").pack(anchor="w", pady=(2, 5))

        self.log_box = scrolledtext.ScrolledText(prog_frame, height=10, state=tk.DISABLED, font=("Consolas", 9))
        self.log_box.pack(fill=tk.BOTH, expand=True)

        footer = ttk.Label(main, text=APP_SIGNATURE, foreground="#666666", font=("Segoe UI", 8))
        footer.pack(anchor="e", pady=(5, 0))

    def _pick_source_dir(self) -> None:
        chosen = filedialog.askdirectory(title="Seleccioná la carpeta de origen (ej: Takeout en disco Lexar)")
        if chosen:
            self.source_var.set(chosen)

    def _pick_source_file(self) -> None:
        chosen = filedialog.askopenfilename(
            title="Seleccioná el archivo comprimido de Google Takeout",
            filetypes=[("Archivos comprimidos", "*.zip *.tgz *.tar.gz *.tar"), ("Todos los archivos", "*.*")],
        )
        if chosen:
            self.source_var.set(chosen)

    def _pick_dest_dir(self) -> None:
        chosen = filedialog.askdirectory(title="Seleccioná la carpeta destino (fuera de la carpeta origen)")
        if chosen:
            self.dest_var.set(chosen)

    def _open_dest(self) -> None:
        dest = self.dest_var.get().strip()
        if dest and Path(dest).exists():
            os.startfile(dest)  # type: ignore[attr-defined]
        else:
            messagebox.showinfo("Carpeta destino", "La carpeta destino todavía no existe o no fue seleccionada.")

    def _append_log(self, text: str) -> None:
        self.log_box.configure(state=tk.NORMAL)
        self.log_box.insert(tk.END, text + "\n")
        self.log_box.see(tk.END)
        self.log_box.configure(state=tk.DISABLED)

    def _set_pb_indeterminate(self) -> None:
        if self._pb_mode != "indeterminate":
            self.progress_bar.configure(mode="indeterminate")
            self.progress_bar.start(12)
            self._pb_mode = "indeterminate"

    def _set_pb_determinate(self, value: int, maximum: int) -> None:
        if self._pb_mode != "determinate":
            self.progress_bar.stop()
            self.progress_bar.configure(mode="determinate")
            self._pb_mode = "determinate"
        safe_max = max(1, maximum)
        safe_val = min(max(0, value), safe_max)
        self.progress_bar.configure(maximum=safe_max, value=safe_val)

    def _set_running(self, running: bool) -> None:
        state_idle = tk.DISABLED if running else tk.NORMAL
        self.btn_simulate.configure(state=state_idle)
        self.btn_run.configure(state=state_idle)
        self.btn_audit_dups.configure(state=state_idle)
        self.btn_cancel.configure(state=tk.NORMAL if running else tk.DISABLED)
        self.btn_pause.configure(state=tk.NORMAL if running else tk.DISABLED, text="Pausar")
        if running:
            self._set_pb_indeterminate()
        else:
            self.progress_bar.stop()
            self._pb_mode = "determinate"
            self.progress_bar.configure(mode="determinate")

    def _audit_duplicates_csv(self) -> None:
        initial_dir = self.dest_var.get().strip()
        chosen = filedialog.askopenfilename(
            title="Seleccioná el CSV generado (simulacion_*.csv o registro_*.csv)",
            initialdir=initial_dir if initial_dir and Path(initial_dir).exists() else None,
            filetypes=[("Reportes Takeout", "simulacion_*.csv registro_*.csv"), ("Archivos CSV", "*.csv")],
        )
        if not chosen:
            return
        try:
            audit = audit_duplicates_from_csv(Path(chosen), write_files=True)
        except Exception as exc:
            messagebox.showerror("Error al auditar CSV", str(exc))
            return

        self.log_box.configure(state=tk.NORMAL)
        self.log_box.delete("1.0", tk.END)
        self.log_box.configure(state=tk.DISABLED)
        for line in audit.report_lines:
            self._append_log(line)

        self.status_var.set(
            f"Auditoría lista: {audit.total_duplicates:,} duplicados ({_fmt_bytes(audit.total_bytes_saved)} ahorrados)"
        )
        if audit.total_duplicates == 0:
            messagebox.showinfo("Auditoría de duplicados", "No se encontraron duplicados en ese CSV.")
            return

        txt_name = _show_path(audit.detail_txt_path) if audit.detail_txt_path else "-"
        csv_name = _show_path(audit.pairs_csv_path) if audit.pairs_csv_path else "-"
        messagebox.showinfo(
            "Auditoría de duplicados",
            f"Duplicados omitidos: {audit.total_duplicates:,} ({_fmt_bytes(audit.total_bytes_saved)} ahorrados)\n"
            f"Mismo nombre: {audit.same_name_count:,}  |  Distinto nombre: {audit.different_name_count:,}\n\n"
            f"Informe TXT: {txt_name}\nPares ordenados CSV: {csv_name}",
        )

    def _start_run(self, dry_run: bool) -> None:
        src_str = self.source_var.get().strip()
        dst_str = self.dest_var.get().strip()

        if not src_str or not dst_str:
            messagebox.showwarning("Faltan datos", "Tenés que elegir tanto el Origen como la Carpeta Destino.")
            return

        src = Path(src_str)
        dst = Path(dst_str)
        if not src.exists():
            messagebox.showerror("Origen inválido", f"No se encontró el origen:\n{src}")
            return

        src_res = src.resolve()
        dst_res = dst.resolve()
        if src_res == dst_res:
            messagebox.showerror("Error", "La carpeta destino no puede ser igual al origen.")
            return
        if src_res.is_dir():
            try:
                dst_res.relative_to(src_res)
                messagebox.showerror("Error", "La carpeta destino debe estar fuera de la carpeta origen.")
                return
            except ValueError:
                pass

        if not dry_run:
            ok = messagebox.askyesno(
                "Confirmar copia",
                f"Se analizará:\n{src}\n\n"
                f"Y se copiarán los archivos organizados por fecha en:\n{dst}\n\n"
                "Tus archivos originales NO serán modificados ni eliminados. Si se corta, podés volver a "
                "ejecutarlo sobre el mismo destino y continuará donde quedó.\n\n¿Continuar?",
            )
            if not ok:
                return

        self.log_box.configure(state=tk.NORMAL)
        self.log_box.delete("1.0", tk.END)
        self.log_box.configure(state=tk.DISABLED)

        fmt = FOLDER_FORMATS[self.format_label_var.get()]
        cfg = OrganizerConfig(
            source_path=src,
            dest_path=dst,
            folder_format=fmt,
            dry_run=dry_run,
            fast_dry_run=self.fast_dry_run_var.get(),
            skip_takeout_json=self.skip_json_var.get(),
            scan_archives=self.scan_archives_var.get(),
            prefer_json_over_exif=self.prefer_json_var.get(),
            use_filename_date=self.use_filename_var.get(),
            use_fs_fallback=self.use_fs_fallback_var.get(),
            skip_duplicates=self.skip_dups_var.get(),
            apply_detected_mtime=self.apply_mtime_var.get(),
            write_missing_exif_date=self.write_exif_var.get(),
            write_missing_exif_gps=self.write_gps_var.get(),
            include_other_files=self.include_other_var.get(),
            verify_copy=self.verify_copy_var.get(),
        )

        # V2.15/V2.21: si el destino ya tiene una copia empezada con otras opciones, ofrecer
        # empezar de cero (moviendo lo anterior a una subcarpeta) en vez de mezclar formatos.
        if not dry_run:
            try:
                changes = check_resume_options(cfg)
            except Exception:
                changes = []
            if changes:
                choice = self._ask_options_changed(changes, dst)
                if choice == "archive":
                    cfg.archive_previous = True
                elif choice == "continue":
                    cfg.allow_changed_options = True
                else:
                    return

        self._cancel_event = threading.Event()
        self._pause_event = threading.Event()
        self._set_running(True)
        self.status_var.set("Explorando archivos..." if not dry_run else "Iniciando simulación...")

        def worker() -> None:
            try:
                summary = run_organization(
                    cfg,
                    progress_cb=lambda p: self._queue.put(p),
                    cancel_event=self._cancel_event,
                    pause_event=self._pause_event,
                )
                self._queue.put(("summary", dry_run, summary))
            except Exception as exc:
                self._queue.put(("fatal", str(exc)))

        self._worker = threading.Thread(target=worker, daemon=True)
        self._worker.start()

    def _ask_options_changed(self, changes: list[str], dest: Path) -> str:
        """V2.21: diálogo con 3 salidas claras. Devuelve "archive", "continue" o "cancel"."""
        try:
            prev = read_run_status(dest.resolve())
        except Exception:
            prev = None
        if prev and prev.get("estado") in ("completo", "completo_con_errores"):
            prev_txt = "La copia anterior había terminado completa, pero con estas otras opciones:"
        elif prev:
            prev_txt = "La copia anterior quedó SIN TERMINAR y usaba estas otras opciones:"
        else:
            prev_txt = "Este destino ya tiene una copia empezada con otras opciones:"
        message = (
            prev_txt
            + "\n\n- "
            + "\n- ".join(changes)
            + "\n\nSi continuás igual, lo ya copiado queda con el formato viejo y lo nuevo con el nuevo: "
            "el destino queda mezclado.\n\n"
            "Empezar de cero mueve todo lo que hay en el destino a una subcarpeta "
            f"'{ARCHIVE_PREFIX}...' (con un LEEME que explica qué es) y copia todo de nuevo con las "
            "opciones nuevas. Es instantáneo (no copia nada) y tus originales no se tocan. Cuando el "
            "nuevo termine COMPLETO podés borrar esa subcarpeta para recuperar espacio."
        )
        return ask_choice(
            self.root,
            "Opciones distintas a la copia empezada",
            message,
            [
                ("archive", "Empezar de cero (archivar la anterior)"),
                ("continue", "Continuar igual"),
                ("cancel", "Cancelar"),
            ],
            default="archive",
            cancel="cancel",
        )

    def _cancel_run(self) -> None:
        if self._cancel_event:
            self._cancel_event.set()
            if self._pause_event:
                self._pause_event.clear()
            self.btn_cancel.configure(state=tk.DISABLED)
            self.btn_pause.configure(state=tk.DISABLED)
            self.status_var.set("Cancelando: se descarta la copia a medias y se guarda el avance...")

    def _toggle_pause(self) -> None:
        """V2.19: pausa / reanuda la corrida sin perder nada."""
        if not self._pause_event or (self._cancel_event and self._cancel_event.is_set()):
            return
        if self._pause_event.is_set():
            self._pause_event.clear()
            self.btn_pause.configure(text="Pausar")
            if self._pb_mode == "indeterminate":
                self.progress_bar.start(12)
            self.status_var.set("Reanudando...")
        else:
            self._pause_event.set()
            self.btn_pause.configure(text="Reanudar")
            if self._pb_mode == "indeterminate":
                self.progress_bar.stop()
            self.status_var.set("En pausa (termina el bloque actual y espera). Tocá Reanudar para seguir.")

    def _is_running(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def _on_close(self) -> None:
        if not self._is_running():
            self.root.destroy()
            return
        ok = messagebox.askyesno(
            "Hay un proceso en curso",
            "Se está procesando el backup.\n\n¿Cancelar y salir? Se descarta solo el archivo que se "
            "estaba copiando y se guarda el avance; la próxima vez continúa donde quedó.",
            icon=messagebox.WARNING,
            default=messagebox.NO,
        )
        if ok:
            self._close_when_done = True
            self._cancel_run()

    def _poll_queue(self) -> None:
        try:
            while True:
                item = self._queue.get_nowait()
                if isinstance(item, ProgressUpdate) and item.phase in ("paused", "resumed"):
                    if item.log_line:
                        self._append_log(item.log_line)
                    continue
                if isinstance(item, ProgressUpdate):
                    self.stats_var.set(
                        f"Copiados: {item.copied:,} ({_fmt_bytes(item.bytes_copied)})  |  "
                        f"Duplicados: {item.duplicates_skipped:,}  |  Ya copiados: {item.already_done:,}  |  "
                        f"Ignorados: {item.ignored:,}  |  Errores: {item.errors:,}"
                    )
                    if item.phase == "scanning":
                        self._set_pb_indeterminate()
                        if item.current_file:
                            short = (
                                item.current_file
                                if len(item.current_file) <= 85
                                else "..." + item.current_file[-82:]
                            )
                            self.status_var.set(f"Explorando ({item.processed:,}): {short}")
                    elif item.phase in ("resolving", "processing") and item.total > 0:
                        self._set_pb_determinate(item.processed, item.total)
                        pct = (item.processed * 100.0) / item.total
                        label = "Leyendo fechas" if item.phase == "resolving" else "Procesando"
                        short = (
                            item.current_file
                            if len(item.current_file) <= 72
                            else "..." + item.current_file[-69:]
                        )
                        self.status_var.set(f"{label}: {item.processed:,}/{item.total:,} ({pct:.0f}%) — {short}")

                    if item.log_line:
                        self._append_log(item.log_line)
                elif isinstance(item, tuple) and item[0] == "summary":
                    _, dry_run, summary = item
                    if self._close_when_done:
                        self.root.destroy()
                        return
                    self._finish_with_summary(dry_run, summary)
                elif isinstance(item, tuple) and item[0] == "fatal":
                    if self._close_when_done:
                        self.root.destroy()
                        return
                    self._set_running(False)
                    self.status_var.set("Error en la ejecución.")
                    messagebox.showerror("Error", item[1])
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _finish_with_summary(self, dry_run: bool, summary: OrganizerSummary) -> None:
        self._set_running(False)
        self._set_pb_determinate(summary.total_found or 1, summary.total_found or 1)

        state = summary.final_state
        if dry_run:
            if summary.aborted:
                mode_text = "Simulación detenida"
            elif summary.cancelled:
                mode_text = "Simulación cancelada"
            else:
                mode_text = "Simulación completada"
        elif state == "completo":
            mode_text = "Ordenamiento COMPLETO"
        elif state == "completo_con_errores":
            mode_text = f"Ordenamiento COMPLETO, con {summary.errors:,} errores"
        elif state == "cancelado":
            mode_text = "Ordenamiento SIN TERMINAR (cancelado)"
        else:
            mode_text = "Ordenamiento SIN TERMINAR (se detuvo)"

        self.status_var.set(mode_text)
        self.stats_var.set(
            f"Copiados: {summary.copied:,} ({_fmt_bytes(summary.bytes_copied)})  |  "
            f"Duplicados: {summary.duplicates_skipped:,}  |  Ya copiados: {summary.already_done:,}  |  "
            f"Ignorados: {summary.ignored:,}  |  Errores: {summary.errors:,}"
        )

        self._append_log("")
        for line in summary.summary_lines:
            self._append_log(line)

        head = ""
        if not dry_run and state:
            head = f"ESTADO: {RUN_STATE_TITLES.get(state, state)}\n"
            if state in ("cancelado", "detenido"):
                head += "Faltan archivos. Volvé a correrlo sobre el mismo destino para terminarlo.\n"
            if summary.status_txt_path:
                head += f"En el destino quedó '{summary.status_txt_path.name}' para quien lo abra.\n"
            head += "\n"
        if summary.archived_previous_path:
            head += (
                f"El ordenamiento anterior quedó en '{summary.archived_previous_path.name}' "
                "dentro del destino.\n\n"
            )
        extra = f"\n\nATENCIÓN: {summary.aborted}" if summary.aborted else ""
        report_txt = _show_path(summary.report_path) if summary.report_path else "-"
        summary_txt = _show_path(summary.summary_path) if summary.summary_path else "-"
        dup_info = ""
        if summary.duplicates_txt_path or summary.duplicates_csv_path:
            d_txt = _show_path(summary.duplicates_txt_path) if summary.duplicates_txt_path else "-"
            d_csv = _show_path(summary.duplicates_csv_path) if summary.duplicates_csv_path else "-"
            dup_info = f"\nDetalle duplicados TXT: {d_txt}\nPares duplicados CSV: {d_csv}"
        recon_txt = ""
        recon_csv = ""
        if summary.reconciliation is not None:
            # V2.22: el cuadre origen = categorías, en corto (el detalle está en el resumen TXT)
            recon_txt = reconciliation_short(summary.reconciliation, dry_run) + "\n\n"
            if summary.reconciliation.csv_path:
                recon_csv = f"\nConciliación CSV: {_show_path(summary.reconciliation.csv_path)}"
        show = messagebox.showinfo if (dry_run or state == "completo") else messagebox.showwarning
        show(
            mode_text,
            head
            + f"{'Se copiarían' if dry_run else 'Copiados'}: {summary.copied:,} ({_fmt_bytes(summary.bytes_copied)})\n"
            f"  de esos, sin fecha (_SIN_FECHA): {summary.no_date:,}\n"
            f"Duplicados omitidos: {summary.duplicates_skipped:,} ({_fmt_bytes(summary.bytes_duplicate)} ahorrados)\n"
            f"Ya copiados previamente: {summary.already_done:,}\n"
            f"Ignorados: {summary.ignored:,}\n"
            f"Errores: {summary.errors:,}\n\n"
            f"{recon_txt}"
            f"Registro CSV: {report_txt}\nResumen TXT: {summary_txt}{dup_info}{recon_csv}{extra}",
        )


def ask_choice(
    parent: tk.Misc,
    title: str,
    message: str,
    choices: list[tuple[str, str]],
    default: str,
    cancel: str,
) -> str:
    """V2.21: diálogo modal con botones de texto propio (messagebox solo ofrece Sí/No).

    choices: (clave, texto del botón). Enter elige el botón por defecto; Esc o la X, el de cancelar.
    """
    win = tk.Toplevel(parent)
    win.title(title)
    win.resizable(False, False)
    try:
        win.transient(parent.winfo_toplevel())
    except tk.TclError:
        pass
    result = {"value": cancel}

    def pick(key: str) -> None:
        result["value"] = key
        win.destroy()

    body = ttk.Frame(win, padding=16)
    body.pack(fill=tk.BOTH, expand=True)
    ttk.Label(body, text="\u26a0", font=("Segoe UI", 22), foreground="#c98a00").grid(
        row=0, column=0, sticky="n", padx=(0, 12)
    )
    ttk.Label(body, text=message, wraplength=520, justify=tk.LEFT).grid(row=0, column=1, sticky="w")
    buttons = ttk.Frame(body)
    buttons.grid(row=1, column=0, columnspan=2, sticky="e", pady=(16, 0))
    win.buttons = {}  # type: ignore[attr-defined]
    for key, label in choices:
        btn = ttk.Button(
            buttons, text=label, command=lambda k=key: pick(k), default="active" if key == default else "normal"
        )
        btn.pack(side=tk.LEFT, padx=4)
        win.buttons[key] = btn  # type: ignore[attr-defined]
    win.close = lambda: pick(cancel)  # type: ignore[attr-defined]
    win.protocol("WM_DELETE_WINDOW", win.close)  # type: ignore[attr-defined]
    win.bind("<Escape>", lambda _e: pick(cancel))
    win.bind("<Return>", lambda _e: pick(default))
    win.buttons[default].focus_set()  # type: ignore[attr-defined]
    try:  # centrado sobre la ventana principal
        win.update_idletasks()
        top = parent.winfo_toplevel()
        x = top.winfo_rootx() + max(0, (top.winfo_width() - win.winfo_reqwidth()) // 2)
        y = top.winfo_rooty() + max(0, (top.winfo_height() - win.winfo_reqheight()) // 3)
        win.geometry(f"+{x}+{y}")
    except tk.TclError:
        pass
    try:
        win.grab_set()
    except tk.TclError:
        pass
    parent.wait_window(win)
    return result["value"]


def main() -> None:
    root = tk.Tk()
    TakeoutOrganizerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
