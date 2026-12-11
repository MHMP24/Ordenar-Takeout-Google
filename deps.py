"""Instala solas las librerías que le faltan a la app, para que nadie tenga que abrir una consola.

Versión actual registrada en version.py — Creado por Claude.

Qué hace al abrir la app (ventana o consola):
1. Revisa en un instante si están Pillow (obligatoria), timezonefinder y tzdata (opcionales:
   pasan la hora del JSON de Google a la hora del lugar de cada foto). tzdata solo se pide
   si el sistema no trae su propia base de zonas horarias (en Windows nunca la trae).
2. Si falta algo, lo instala con el pip del MISMO Python que está corriendo la app
   (``sys.executable -m pip install ...``), mostrando el avance. Si pip no está, prueba
   ``ensurepip``. Si la carpeta de Python no se puede escribir (Python en Archivos de
   programa), instala para el usuario (``--user``).
3. Si no hay internet o falla:
   - Pillow (obligatoria): explica qué hacer y la app no arranca (sin Pillow no puede leer fotos).
   - Opcionales: la app sigue igual con la hora de esta PC y avisa UNA sola vez. Reintenta
     sola, sin avisar, como mucho una vez por día (así no demora cada arranque sin internet).

No hace nada si:
- la app está empaquetada (PyInstaller, ``sys.frozen``): ahí las librerías tienen que ir
  dentro del paquete. Nota para cuando se empaquete: usar
  ``pyinstaller --collect-all timezonefinder --collect-data tzdata ...`` (timezonefinder y
  tzdata traen archivos de datos que PyInstaller no detecta solo).
- la variable de entorno ``ORDENAR_TAKEOUT_SIN_AUTOINSTALAR=1`` está puesta.

Solo usa la biblioteca estándar: tiene que poder correr justamente cuando falta todo lo demás.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import site
import subprocess
import sys
import sysconfig
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

ENV_DISABLE = "ORDENAR_TAKEOUT_SIN_AUTOINSTALAR"
RETRY_AFTER_SECONDS = 24 * 3600
PIP_TIMEOUT_SECONDS = 600
_TZ_PROBE = "America/Argentina/Buenos_Aires"


@dataclass(frozen=True)
class Dependency:
    pip_name: str  # nombre para pip
    spec: str  # requisito completo para pip, ej. "Pillow>=10.0"
    module: str  # módulo que se importa, ej. "PIL"
    required: bool
    purpose: str  # para qué sirve, en criollo


DEPENDENCIES: tuple[Dependency, ...] = (
    Dependency("Pillow", "Pillow>=10.0", "PIL", True, "leer y escribir las fotos"),
    Dependency(
        "timezonefinder",
        "timezonefinder>=6.0",
        "timezonefinder",
        False,
        "saber la zona horaria del lugar de cada foto",
    ),
    Dependency("tzdata", "tzdata", "tzdata", False, "base de zonas horarias (Windows no la trae)"),
)


@dataclass
class InstallResult:
    installed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    error: str = ""  # explicación corta si algo falló

    @property
    def ok(self) -> bool:
        return not self.failed


def _module_present(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _system_has_tz_database() -> bool:
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(_TZ_PROBE)
        return True
    except Exception:
        return False


def is_missing(dep: Dependency) -> bool:
    if dep.module == "tzdata":
        # Solo hace falta si el sistema no trae su base de zonas horarias.
        return not _module_present("tzdata") and not _system_has_tz_database()
    return not _module_present(dep.module)


def missing_dependencies(deps: tuple[Dependency, ...] = DEPENDENCIES) -> list[Dependency]:
    return [d for d in deps if is_missing(d)]


def autoinstall_disabled() -> bool:
    if getattr(sys, "frozen", False):
        return True
    return os.environ.get(ENV_DISABLE, "").strip().lower() in {"1", "si", "sí", "true", "yes"}


# ---------------------------------------------------------------------------
# Recuerdo de intentos fallidos (para no demorar cada arranque y avisar una sola vez)
# ---------------------------------------------------------------------------
def default_state_path() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "OrdenarTakeout" / "dependencias.json"
    base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    return base / "ordenar-takeout" / "dependencias.json"


def _load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass  # si no se puede guardar, lo peor que pasa es reintentar o avisar otra vez


# ---------------------------------------------------------------------------
# Instalación con pip
# ---------------------------------------------------------------------------
def _python_for_subprocess() -> str:
    """El mismo intérprete, pero python.exe en vez de pythonw.exe (pythonw no tiene consola)."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        candidate = exe.with_name("python.exe")
        if candidate.exists():
            return str(candidate)
    return str(exe)


def _in_virtualenv() -> bool:
    return sys.prefix != getattr(sys, "base_prefix", sys.prefix)


def _needs_user_install() -> bool:
    if _in_virtualenv():
        return False
    purelib = sysconfig.get_paths().get("purelib", "")
    return bool(purelib) and not os.access(purelib, os.W_OK)


def build_pip_command(deps: list[Dependency], python: Optional[str] = None, user: Optional[bool] = None) -> list[str]:
    cmd = [
        python or _python_for_subprocess(),
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-input",
        "--timeout",
        "15",
        "--retries",
        "1",
    ]
    if _needs_user_install() if user is None else user:
        cmd.append("--user")
    cmd.extend(d.spec for d in deps)
    return cmd


Runner = Callable[[list[str], Callable[[str], None]], int]


def _run_streaming(cmd: list[str], on_line: Callable[[str], None]) -> int:
    """Corre un comando sin abrir ventana, pasando cada línea de salida a on_line."""
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PIP_NO_INPUT="1")
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            **kwargs,
        )
    except OSError as exc:
        on_line(f"No se pudo ejecutar {cmd[0]}: {exc}")
        return 127
    timer = threading.Timer(PIP_TIMEOUT_SECONDS, proc.kill)
    timer.daemon = True
    timer.start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                on_line(line)
        return proc.wait()
    finally:
        timer.cancel()


def _refresh_import_paths() -> None:
    """Hace visibles en ESTA ejecución los paquetes recién instalados (incluido --user)."""
    try:
        user_site = site.getusersitepackages()
        if user_site and os.path.isdir(user_site) and user_site not in sys.path:
            site.addsitedir(user_site)
    except Exception:
        pass
    importlib.invalidate_caches()


def _short_error(lines: list[str]) -> str:
    text = "\n".join(lines[-40:]).lower()
    if any(
        k in text
        for k in (
            "getaddrinfo",
            "name or service not known",
            "temporary failure in name resolution",
            "failed to establish a new connection",
            "no matching distribution",
            "connection",
            "timed out",
            "proxy",
        )
    ):
        return "No hay conexión a internet (o un firewall/proxy bloquea la descarga)."
    if "permission" in text or "access is denied" in text or "acceso denegado" in text:
        return "Windows no dejó escribir en la carpeta de Python (permisos)."
    if "no module named pip" in text:
        return "Este Python no trae pip."
    for line in reversed(lines):
        if line.strip().lower().startswith("error"):
            return line.strip()[:200]
    return "pip no pudo instalarlas."


def install(
    deps: list[Dependency],
    on_line: Callable[[str], None] = lambda _l: None,
    runner: Optional[Runner] = None,
) -> InstallResult:
    """Instala deps con el pip de este mismo Python. Nunca lanza excepciones."""
    run = runner or _run_streaming
    result = InstallResult()
    if not deps:
        return result
    lines: list[str] = []

    def collect(line: str) -> None:
        lines.append(line)
        on_line(line)

    try:
        py = _python_for_subprocess()
        if run([py, "-m", "pip", "--version"], lambda _l: None) != 0:
            collect("pip no está disponible; probando instalarlo con ensurepip...")
            ensure_cmd = [py, "-m", "ensurepip", "--upgrade"]
            if _needs_user_install():
                ensure_cmd.append("--user")
            run(ensure_cmd, collect)
        code = run(build_pip_command(deps, python=py), collect)
        if code != 0 and not _in_virtualenv() and "--user" not in build_pip_command(deps, python=py):
            # Python en una carpeta protegida que os.access no detectó: reintentar para el usuario.
            joined = "\n".join(lines[-20:]).lower()
            if "permission" in joined or "access is denied" in joined or "acceso denegado" in joined:
                collect("Reintentando la instalación solo para este usuario (--user)...")
                run(build_pip_command(deps, python=py, user=True), collect)
    except Exception as exc:  # nunca romper el arranque por esto
        collect(f"Error inesperado instalando: {exc}")
    _refresh_import_paths()
    for d in deps:
        (result.failed if is_missing(d) else result.installed).append(d.pip_name)
    if result.failed:
        result.error = _short_error(lines)
    return result


# ---------------------------------------------------------------------------
# Decisión: qué instalar y qué avisar
# ---------------------------------------------------------------------------
@dataclass
class Plan:
    to_install: list[Dependency]
    required_missing: list[Dependency]


def plan(state_path: Optional[Path] = None, now: Optional[float] = None) -> Plan:
    """Qué hay que instalar ahora. Las opcionales que fallaron hace menos de un día se saltean."""
    if autoinstall_disabled():
        return Plan([], [])
    missing = missing_dependencies()
    required = [d for d in missing if d.required]
    optional = [d for d in missing if not d.required]
    if optional and not required:
        state = _load_state(state_path or default_state_path())
        last = float(state.get("ultimo_fallo", 0) or 0)
        if (now if now is not None else time.time()) - last < RETRY_AFTER_SECONDS:
            optional = []
    return Plan(required + optional, required)


def record_result(
    result: InstallResult, state_path: Optional[Path] = None, now: Optional[float] = None
) -> bool:
    """Guarda el resultado. Devuelve True si hay que avisar (primer fallo de esas librerías)."""
    path = state_path or default_state_path()
    state = _load_state(path)
    if result.ok:
        if state:
            _save_state(path, {"avisado": [], "ultimo_fallo": 0})
        return False
    state["ultimo_fallo"] = now if now is not None else time.time()
    warned = set(state.get("avisado") or [])
    new = [n for n in result.failed if n not in warned]
    state["avisado"] = sorted(warned | set(result.failed))
    _save_state(path, state)
    return bool(new)


def failure_message(result: InstallResult, required_failed: bool) -> str:
    names = ", ".join(result.failed)
    manual = f'"{_python_for_subprocess()}" -m pip install -r requirements.txt'
    if required_failed:
        return (
            f"No se pudo instalar {names}, que la app necesita para leer las fotos.\n\n"
            f"Motivo: {result.error}\n\n"
            "Conectate a internet y volvé a abrir la app (se instala sola). "
            f"O instalalo a mano con:\n{manual}"
        )
    verb = "No se pudo instalar" if len(result.failed) == 1 else "No se pudieron instalar"
    return (
        f"{verb} {names}.\n\n"
        f"Motivo: {result.error}\n\n"
        "La app funciona igual: la hora del JSON de Google se pasa a la zona de esta PC en vez de "
        "la del lugar de cada foto (solo cambia el día en fotos de viaje cerca de medianoche).\n\n"
        "Se va a volver a intentar sola en otro arranque con internet. Este aviso no se repite."
    )


# ---------------------------------------------------------------------------
# Puntos de entrada: consola y ventana
# ---------------------------------------------------------------------------
def _print(text: str) -> None:
    stream = sys.stderr if sys.stderr is not None else sys.stdout
    if stream is None:  # pythonw sin consola
        return
    try:
        print(text, file=stream, flush=True)
    except Exception:
        pass


def ensure_dependencies_cli(state_path: Optional[Path] = None, runner: Optional[Runner] = None) -> bool:
    """Versión consola. Devuelve False solo si falta una obligatoria y no se pudo instalar."""
    p = plan(state_path)
    if not p.to_install:
        return True
    names = ", ".join(d.pip_name for d in p.to_install)
    _print(f"Instalando componentes que faltan (solo la primera vez): {names} ...")
    result = install(p.to_install, on_line=lambda line: _print(f"  {line}"), runner=runner)
    must_warn = record_result(result, state_path)
    if result.ok:
        _print(f"Listo: {'se instaló' if len(result.installed) == 1 else 'se instalaron'} {', '.join(result.installed)}.")
        return True
    required_failed = any(d.required and d.pip_name in result.failed for d in p.to_install)
    if required_failed or must_warn:
        _print("AVISO: " + failure_message(result, required_failed))
    return not required_failed


def ensure_dependencies_gui(state_path: Optional[Path] = None, runner: Optional[Runner] = None) -> bool:
    """Versión ventana: muestra una ventanita con el avance mientras instala."""
    p = plan(state_path)
    if not p.to_install:
        return True
    try:
        import queue
        import tkinter as tk
        from tkinter import messagebox, ttk
    except Exception:
        return ensure_dependencies_cli(state_path, runner)

    names = ", ".join(d.pip_name for d in p.to_install)
    events: "queue.Queue[tuple[str, object]]" = queue.Queue()
    outcome: dict = {}

    root = tk.Tk()
    root.title("Organizador Takeout — preparando")
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)
    ttk.Label(
        frame,
        text=f"Instalando componentes que faltan (solo la primera vez):\n{names}",
        justify="left",
    ).pack(anchor="w")
    bar = ttk.Progressbar(frame, mode="indeterminate", length=420)
    bar.pack(fill="x", pady=(10, 6))
    bar.start(12)
    detail = tk.StringVar(value="Descargando...")
    ttk.Label(frame, textvariable=detail, foreground="#555", wraplength=420, justify="left").pack(anchor="w")
    root.protocol("WM_DELETE_WINDOW", lambda: None)  # no cortar una instalación a medias

    def worker() -> None:
        res = install(p.to_install, on_line=lambda line: events.put(("line", line)), runner=runner)
        events.put(("done", res))

    def poll() -> None:
        try:
            while True:
                kind, payload = events.get_nowait()
                if kind == "line":
                    detail.set(str(payload)[:160])
                else:
                    outcome["result"] = payload
                    root.quit()
                    return
        except queue.Empty:
            pass
        root.after(100, poll)

    threading.Thread(target=worker, daemon=True).start()
    root.after(100, poll)
    root.mainloop()
    bar.stop()

    result: InstallResult = outcome.get("result") or InstallResult(
        failed=[d.pip_name for d in p.to_install], error="Se interrumpió la instalación."
    )
    must_warn = record_result(result, state_path)
    required_failed = any(d.required and d.pip_name in result.failed for d in p.to_install)
    try:
        if required_failed:
            messagebox.showerror("Falta un componente", failure_message(result, True), parent=root)
        elif must_warn and result.failed:
            messagebox.showwarning("Aviso", failure_message(result, False), parent=root)
    finally:
        root.destroy()
    return not required_failed


def ensure_dependencies(gui: bool = False) -> bool:
    """Revisa e instala lo que falte. Nunca lanza excepciones; False = no se puede arrancar."""
    try:
        return ensure_dependencies_gui() if gui else ensure_dependencies_cli()
    except Exception as exc:
        _print(f"No se pudieron revisar las dependencias ({exc}); se sigue igual.")
        return all(not d.required or not is_missing(d) for d in DEPENDENCIES)
