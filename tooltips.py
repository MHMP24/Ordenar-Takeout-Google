"""Recuadros de ayuda que aparecen al dejar el mouse sobre cada opción de la ventana (V2.17).

Versión actual registrada en version.py — Creado por Claude.
"""

from __future__ import annotations

import tkinter as tk
from typing import Optional

# Para cada casilla: (qué pasa si está marcada, qué pasa si queda sin marcar).
# Las claves son los nombres de las variables de la ventana (app.py).
OPTION_HELP: dict[str, tuple[str, str]] = {
    "scan_archives_var": (
        "Además de las carpetas, abre los .zip / .tgz / .tar.gz que encuentre dentro del origen y "
        "procesa las fotos y videos que tienen adentro, sin descomprimirlos en el disco.",
        "Los archivos comprimidos que haya dentro del origen no se abren: su contenido no se procesa "
        "y se tratan como 'otros archivos'. Útil si ya los descomprimiste y no querés leerlos dos veces.",
    ),
    "skip_json_var": (
        "Los .json de Google Takeout solo se leen para sacar la fecha de cada foto; no se copian al destino.",
        "Igual se leen para la fecha, y además se tratan como 'otros archivos': se copian a "
        "_OTROS/json solo si también está marcada 'Copiar también otros archivos'.",
    ),
    "skip_dups_var": (
        "Si el mismo archivo (idéntico byte a byte, aunque tenga otro nombre) aparece varias veces en "
        "el backup, se copia una sola vez. Los repetidos quedan anotados en el registro y en el "
        "informe de duplicados.",
        "Se copia cada aparición, aunque sea idéntica. Las que caigan con el mismo nombre en la misma "
        "carpeta se renombran agregando _1, _2, etc. Ocupa más espacio.",
    ),
    "fast_dry_run_var": (
        "Solo afecta al botón Simular: la vista previa es más rápida porque no calcula el SHA-256, pero "
        "no puede detectar duplicados, así que la cantidad y el espacio estimados salen más altos.",
        "La simulación calcula el SHA-256 y muestra los duplicados reales (tarda más). "
        "No cambia nada en la copia real.",
    ),
    "verify_copy_var": (
        "Después de copiar cada archivo lo vuelve a leer desde el destino y compara su SHA-256 con el "
        "del original. Si no coincide, borra esa copia y la anota como error. Es más lento.",
        "No se relee la copia. Igual se controla el tamaño y el contenido leído mientras se copia.",
    ),
    "write_exif_var": (
        "Si una copia JPEG no tiene fecha interna y la fecha se sacó del JSON de Google, del nombre del "
        "archivo o de la foto original (versiones editadas), se escribe esa fecha en el EXIF de la COPIA, "
        "para que otros programas la ordenen bien. El original nunca se toca.",
        "Las copias quedan idénticas byte a byte al original, aunque no tengan fecha interna.",
    ),
    "write_gps_var": (
        "Si una copia JPEG no tiene coordenadas GPS propias y el JSON de Google trae la ubicación, se "
        "escriben latitud, longitud (y altitud si hay) en el EXIF de la COPIA, para verla en el mapa de "
        "otros programas. Nunca cambia la fecha ni pisa un GPS que ya tenía la foto. El original no se toca.",
        "Las copias conservan solo el GPS que ya traía la cámara; la ubicación del JSON se usa únicamente "
        "para calcular la hora local del lugar.",
    ),
    "use_filename_var": (
        "Si no hay fecha en el EXIF ni en el JSON, usa la que aparece en el nombre del archivo "
        "(por ejemplo IMG_20230514_103000.jpg, PXL_20230514_103000123.jpg o "
        "WhatsApp Image 2023-05-14 at 10.30.00.jpeg), con la hora si el nombre la tiene.",
        "Ignora el nombre del archivo. Los archivos sin otra fecha van a _SIN_FECHA "
        "(o a la fecha en disco, si esa opción está marcada).",
    ),
    "use_fs_fallback_var": (
        "Si no encuentra ninguna otra fecha, usa la fecha de modificación del archivo en el disco. "
        "Ojo: en backups de Takeout suele ser el día de la descarga, no el de la foto.",
        "Los archivos sin fecha confiable van a la carpeta _SIN_FECHA para que los revises a mano.",
    ),
    "apply_mtime_var": (
        "Cada copia queda con fecha de creación y de modificación iguales a la fecha de captura, así el "
        "Explorador de Windows y otros programas la ordenan bien.",
        "La copia conserva la fecha de modificación del original, y la de creación es el día en que se copió.",
    ),
    "include_other_var": (
        "También copia los archivos que no son fotos ni videos (PDF, CSV, documentos, etc.) a la "
        "carpeta _OTROS, separados por extensión.",
        "Los archivos que no son fotos ni videos se ignoran (quedan anotados en el registro).",
    ),
    "prefer_json_var": (
        "Cuando un archivo tiene fecha interna (EXIF o QuickTime) y también JSON de Google, gana la "
        "del JSON.",
        "Recomendado: gana la fecha interna del archivo, que es la que puso la cámara o el teléfono; "
        "el JSON se usa solo si falta. Si difieren en más de 2 días, queda anotado.",
    ),
}

# Ayuda de los demás controles (no son casillas, así que llevan un solo texto).
CONTROL_HELP: dict[str, str] = {
    "source": "Carpeta del backup (puede tener muchas subcarpetas y partes de Takeout) o un archivo "
    ".zip / .tgz / .tar.gz. Solo se lee: nunca se modifica ni se borra nada.",
    "dest": "Carpeta donde se crean las copias ordenadas por fecha. Tiene que estar fuera del origen. "
    "Si ya tiene una copia empezada, continúa donde quedó.",
    "format": "Cómo se arman las carpetas del destino a partir de la fecha de captura. "
    "Por ejemplo, AAAA / AAAA-MM-DD deja una foto del 14/07/2021 en 2021/2021-07-14. "
    "Si reanudás una copia, conviene no cambiarlo (la app te avisa).",
    "simulate": "Recorre todo y muestra qué haría, sin copiar nada. Genera simulacion_*.csv y un "
    "resumen en el destino.",
    "run": "Copia las fotos y videos al destino ordenados por fecha. Los originales no se modifican "
    "ni se borran. Si se corta, volvé a correrlo y sigue donde quedó.",
    "cancel": "Corta el proceso enseguida, aunque esté copiando un video grande: la copia a medias se "
    "descarta (nunca queda un archivo roto en el destino) y el avance se guarda. Volvé a correrlo "
    "sobre el mismo destino y sigue donde quedó. Los originales no se tocan.",
    "pause": "Frena la copia sin cancelarla (por ejemplo para usar el disco o la PC para otra cosa). "
    "Nada se copia mientras está en pausa. Tocá Reanudar para seguir en el mismo punto.",
    "audit": "Elegí un registro_*.csv o simulacion_*.csv ya generado y arma el informe de duplicados "
    "sin volver a recorrer el backup.",
    "open_dest": "Abre la carpeta destino en el Explorador.",
}


def option_help_text(key: str) -> str:
    """Texto del recuadro de una casilla: qué pasa marcada y sin marcar."""
    checked, unchecked = OPTION_HELP[key]
    return f"Marcada: {checked}\n\nSin marcar: {unchecked}"


class Tooltip:
    """Recuadro de ayuda que aparece al dejar el mouse quieto sobre un control."""

    DELAY_MS = 450
    WRAP_PX = 420

    def __init__(self, widget: tk.Misc, text: str) -> None:
        self.widget = widget
        self.text = text
        self._after_id: Optional[str] = None
        self._tip: Optional[tk.Toplevel] = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event: object = None) -> None:
        self._cancel()
        self._after_id = self.widget.after(self.DELAY_MS, self._show)

    def _cancel(self) -> None:
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except tk.TclError:
                pass
            self._after_id = None

    def _show(self) -> None:
        self._after_id = None
        if self._tip is not None:
            return
        tip = tk.Toplevel(self.widget)
        tip.wm_overrideredirect(True)
        try:
            tip.attributes("-topmost", True)
        except tk.TclError:
            pass
        label = tk.Label(
            tip,
            text=self.text,
            justify=tk.LEFT,
            wraplength=self.WRAP_PX,
            background="#ffffe8",
            foreground="#222222",
            relief=tk.SOLID,
            borderwidth=1,
            padx=8,
            pady=6,
            font=("Segoe UI", 9),
        )
        label.pack()
        tip.update_idletasks()
        x = self.widget.winfo_pointerx() + 16
        y = self.widget.winfo_pointery() + 18
        width, height = tip.winfo_reqwidth(), tip.winfo_reqheight()
        screen_w, screen_h = self.widget.winfo_screenwidth(), self.widget.winfo_screenheight()
        x = max(0, min(x, screen_w - width - 4))
        if y + height > screen_h - 4:
            y = max(0, self.widget.winfo_pointery() - height - 12)
        tip.wm_geometry(f"+{x}+{y}")
        self._tip = tip

    def _hide(self, _event: object = None) -> None:
        self._cancel()
        if self._tip is not None:
            self._tip.destroy()
            self._tip = None
