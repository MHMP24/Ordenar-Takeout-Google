# Historial de Versiones

Convención utilizada:
- **Cambios mínimos** (`+0.01`): ej. `V4.01`, `V4.02`
- **Cambios más importantes** (`+0.1`): ej. `V4.1`, `V4.2`
- **Cambios profundos / estructurales** (`+1`): ej. `V5`, `V6`

---

## V2.22 — 2026-12-11
- **Creado por Claude.**
- **Conciliación origen = resultado**: ahora se puede comparar el número de Propiedades de Windows con lo que hizo la app sin hacer cuentas a mano. El resumen TXT tiene una sección nueva **CONCILIACIÓN** en dos niveles:
  1. **Lo que ve Windows**: archivos y bytes de la carpeta origen contados igual que Propiedades (cada `.zip`/`.tar`/`.tgz` es 1 archivo), separando cuántos son comprimidos y cuántos archivos tienen adentro.
  2. **Archivos analizados** (sueltos + cada archivo dentro de los comprimidos, uno por uno) y en qué terminó cada uno, en **una sola** categoría con cantidad y tamaño: fotos/videos copiados (los *sin fecha* van **incluidos** ahí y se muestran aparte solo como detalle), otros copiados, ya copiados antes, duplicados omitidos, JSON de Google usados, JSON sin foto/video, otros JSON (álbumes), ignorados, errores y, si se cortó, sin procesar. Cierra con **Suma de categorías = Archivos analizados → Diferencia 0 → CUADRA**, o **NO CUADRA** con la lista de archivos sin clasificar.
- **Ignorados por extensión**: tabla con extensión, cantidad, tamaño y motivo (archivo vacío, del sistema, extensión no incluida...). Reemplaza a la lista "Ignorados por motivo".
- Nuevo `conciliacion_registro_*.csv` (o `conciliacion_simulacion_*.csv`) con todo lo anterior, la lista completa de ignorados por extensión y de archivos sin clasificar.
- El **registro CSV** ahora tiene una fila por cada JSON de Takeout (`json_usado`, `json_sin_archivo`, `json_otro`): antes los JSON no aparecían y el CSV no se podía cuadrar contra el origen. Ahora tiene exactamente una fila por archivo analizado.
- **Diálogo final**: dos líneas con la conciliación corta (`copiados + duplicados + JSON + ignorados + errores = total -> CUADRA`) y el sin fecha aclarado como "de esos, sin fecha". En `!ORDENAMIENTO_*.txt` y `_estado_ordenamiento.json` también queda el cuadre.
- Corregido: al reanudar, los JSON de fotos ya copiadas en una corrida anterior se contaban como "JSON sin archivo asociado". Ahora se reconocen como usados.
- Un `.zip`/`.tar` que no se puede abrir cuenta como 1 error en la conciliación (su contenido no se puede ver). Una carpeta que no se puede leer se avisa como no contada.
- Tests nuevos: `test_reconciliation_every_source_file_in_one_category`; se amplían `test_cancel_then_delete_copies_and_run_again` (sin procesar) y `test_gui_three_option_dialog_and_final_state` (texto del diálogo).

## V2.21 — 2026-12-11
- **Creado por Claude.**
- **Empezar de cero en vez de mezclar formatos**: si el destino ya tiene una copia empezada con otras opciones (por ejemplo, carpetas `%Y/%Y-%m-%d` y ahora `%Y/%Y-%m`), el aviso ahora tiene tres botones: **Empezar de cero (archivar la anterior)** (recomendado), **Continuar igual** y **Cancelar**. Empezar de cero **mueve** (no copia: es instantáneo y no duplica GB) todo lo que había en el destino a una subcarpeta `_Ordenamiento_anterior_INCOMPLETO_AAAA-MM-DD_HHMM` (o `..._COMPLETO_...` si esa corrida había terminado bien), con un `LEEME - QUE ES ESTA CARPETA.txt` que explica qué es, por qué quedó ahí, qué opciones cambiaron y cuándo se puede borrar. El estado queda vacío y se copia todo de nuevo con las opciones nuevas, sin mezclar.
- El archivado nunca toca los originales: si el origen está dentro del destino, esa carpeta no se mueve. Tampoco mete adentro ordenamientos anteriores ya archivados ni carpetas del sistema (Papelera, System Volume Information). Soporta rutas largas de Windows. **Si un movimiento falla a mitad de camino** (archivo abierto en otro programa, etc.), devuelve a su lugar lo ya movido, deja el destino como estaba con su estado y explica qué pasó.
- Consola: nueva opción `--empezar-de-cero`; si se pregunta, `[E]` empieza de cero, `[C]` continúa igual, `[N]` no hace nada.
- **Marca de cómo terminó, visible para quien abra el destino**: en la raíz del destino queda un archivo cuyo nombre ya dice el estado, sin tener que abrirlo: `!ORDENAMIENTO_COMPLETO.txt`, `!ORDENAMIENTO_COMPLETO_CON_ERRORES.txt` o `!ORDENAMIENTO_SIN_TERMINAR.txt` (el `!` lo pone primero en el Explorador). Se escribe al empezar como EN CURSO y se reemplaza al final. Adentro: estado, inicio y fin, versión de la app, origen y destino, opciones usadas, copiados, ya copiados antes, duplicados omitidos, sin fecha, ignorados, errores y las corridas anteriores. Lo mismo queda en `_estado_ordenamiento.json` para la app.
- Si la app se cierra de golpe (corte de luz, administrador de tareas), el archivo queda como `SIN_TERMINAR` / EN CURSO; la próxima corrida lo detecta y lo avisa en el log. Un error inesperado también queda anotado como SIN TERMINAR con el motivo. La simulación no deja marca.
- La ventana muestra el resultado final como **Ordenamiento COMPLETO**, **COMPLETO con N errores** o **SIN TERMINAR (cancelado / se detuvo)**, con advertencia si falta algo, y el resumen TXT incluye el estado.
- Tests nuevos: `test_start_fresh_archives_previous_and_copies_everything_again`, `test_archive_never_moves_the_source_inside_destination`, `test_archive_failure_halfway_puts_everything_back`, `test_status_file_complete_cut_and_unexpected_error`, `test_cli_start_fresh`, `test_gui_three_option_dialog_and_final_state`.

## V2.20 — 2026-12-11
- **Creado por Claude.**
- **Las librerías que faltan se instalan solas**: al abrir la app (ventana o consola) se revisa en un instante si están `Pillow`, `timezonefinder` y `tzdata`. Si falta alguna, se instala con el `pip` del mismo Python que corre la app, con una ventanita de progreso (o el avance en la consola). Quien use la app no tiene que abrir una consola ni escribir nada. `tzdata` solo se pide si el sistema no trae su propia base de zonas horarias (Windows nunca la trae).
- Si `pip` no está, se prueba `ensurepip`. Si la carpeta de Python no se puede escribir (Python instalado en Archivos de programa), se instala solo para el usuario (`--user`) y se usa en la misma ejecución.
- **Sin internet**: si falla `timezonefinder`/`tzdata`, la app sigue igual con la hora de la PC y avisa **una sola vez**; reintenta sola como mucho una vez por día, así un arranque sin internet no se demora. Si falla `Pillow` (obligatoria), explica qué hacer y no arranca. El recuerdo de los intentos se guarda en `%LOCALAPPDATA%\OrdenarTakeout\dependencias.json`.
- **`Iniciar Organizador.bat`**: busca un Python 3.9+ que funcione de verdad (`py` o `python`; no cuenta el acceso directo de Microsoft Store que solo abre la tienda). Si no hay ninguno, ofrece instalarlo con `winget` o abre la página de descarga.
- No hace nada si la app está empaquetada (PyInstaller) o con la variable `ORDENAR_TAKEOUT_SIN_AUTOINSTALAR=1`. Nota para empaquetar: `pyinstaller --collect-all timezonefinder --collect-data tzdata ...` para que viajen dentro del paquete.
- Nuevo módulo `deps.py` (solo biblioteca estándar).
- Tests nuevos: `test_installs_missing_with_same_python`, `test_offline_keeps_going_warns_once_and_retries_at_most_daily`, `test_missing_pillow_without_internet_stops_with_clear_message`, `test_no_autoinstall_when_packaged_or_disabled`, `test_pip_command_uses_user_dir_only_when_needed`, `test_gui_shows_progress_window_and_closes`.

## V2.19 — 2026-12-11
- **Creado por Claude.**
- **Botón Pausar / Reanudar**: frena la corrida sin cancelarla (no se copia nada mientras está en pausa) y sigue en el mismo punto al reanudar. También pausa la exploración y la lectura de fechas.
- **Cancelar corta enseguida**: antes esperaba a terminar el archivo actual (un video de varios GB podía tardar minutos). Ahora corta en medio de la copia o del cálculo de SHA-256, descarta la copia a medias (`.part`) y guarda el avance. Nunca queda un archivo roto en el destino y los originales no se tocan.
- **Cerrar la ventana con la X durante una copia** ahora pregunta y cancela limpio antes de salir (antes cortaba de golpe).
- **Consola**: el primer Ctrl+C cancela limpio igual que el botón; un segundo Ctrl+C corta ya.
- **Corregido: copias duplicadas como `foto_1.jpg` tras un cierre brusco**. El estado se guardaba en tandas de 50; si la app se cerraba de golpe (X, corte de luz, administrador de tareas), las últimas copias quedaban sin anotar y, si tenían fecha o GPS escritos en el EXIF, la siguiente corrida no las reconocía y las volvía a copiar con otro nombre. Ahora cada copia se anota en el estado justo **antes** de aparecer en su lugar final y se escribe al disco enseguida.
- **Aviso de `timezonefinder`/`tzdata` menos intrusivo**: ya no aparece en cada arranque. Solo si el backup tiene fotos con fecha y ubicación en el JSON de Google, se informa una vez (en el log y al final del resumen) cuántas usaron la hora de la PC. Nuevo `requirements.txt` con las dependencias (las de zona horaria marcadas como opcionales) y sección de instalación en el README.
- Tests nuevos: `test_cancel_then_delete_copies_and_run_again`, `test_cancel_in_the_middle_of_a_big_file_leaves_nothing_half_copied`, `test_abrupt_close_right_after_copy_does_not_duplicate`, `test_pause_waits_and_resume_continues`, `test_cli_first_ctrl_c_cancels_cleanly`, `test_timezone_hint_only_when_it_matters`, `test_gui_pause_resume_and_cancel_buttons`.

## V2.18 — 2026-12-10
- **Creado por Claude.**
- **Ubicación en las copias**: si una copia JPEG no tiene coordenadas GPS propias y el JSON de Google trae la ubicación (`geoData` / `geoDataExif`), se escriben latitud, longitud y altitud (si hay) en el EXIF de la **copia**. Nunca se pisa un GPS que ya traía la foto, nunca se escribe la hora GPS y los originales no se tocan. Se ignora la ubicación vacía de Google (`0.0, 0.0`). Si a la foto también le falta la fecha, las dos se escriben en una sola pasada, sin recomprimir la imagen y verificando lo escrito antes de reemplazar el archivo.
- Nueva casilla en la interfaz (con su ayuda al pasar el mouse) y opción `--no-escribir-gps` para desactivarlo. El resumen cuenta cuántas copias recibieron ubicación y el CSV lo anota en cada archivo. La opción se guarda en el estado del destino para avisar si se reanuda con otra configuración.
- **Hora en el nombre de WhatsApp y Pixel**: `WhatsApp Image 2021-03-05 at 14.22.10.jpeg` y `PXL_20230102_153022123.jpg` ahora toman también la hora (antes solo el día).
- Tests nuevos: `test_writes_gps_from_json_only_into_copies_without_gps`, `test_filename_time_whatsapp_and_pixel`.

## V2.17 — 2026-12-10
- **Creado por Claude.**
- **Ayuda al pasar el mouse**: en la ventana, cada casilla de opciones muestra un recuadro que explica qué pasa si queda **marcada** y qué pasa si queda **sin marcar**. También tienen ayuda el formato de carpetas, los campos de origen y destino y los botones (Simular, Copiar, Cancelar, Auditar y Abrir destino). El recuadro aparece al dejar el mouse quieto medio segundo y se va al sacarlo o al hacer clic.
- Los textos están en el nuevo archivo `tooltips.py`, para cambiarlos en un solo lugar.
- Nuevo test `test_every_option_has_hover_help`: verifica que ninguna casilla quede sin ayuda.

## V2.16 — 2026-12-10
- **Creado por Claude.**
- La atribución del proyecto pasa a ser **"Creado por Claude"** en lugar de "Generado con Google Antigravity": en la firma de la app (`version.py`, que se ve en la ventana, en `--version` y en los resúmenes), en las cabeceras de los archivos `.py` y en el README. Las entradas anteriores de este historial quedan como se escribieron.
- Sin cambios de funcionamiento. El test de versión ahora verifica la nueva firma.

## V2.15 — 2026-12-09
- **Corregido con Claude.**
- **Fotos editadas (`-edited`, `-editado`, etc.)**: se copian siempre las dos, la original y la editada (son distintas por contenido, así que la deduplicación no las junta y cada una conserva su nombre). Si la editada no tiene una fecha confiable propia (sin EXIF ni JSON), toma la fecha de la original de la misma carpeta de Takeout, aunque esté en otra parte del backup o se haya copiado en una corrida anterior. El CSV lo anota y el resumen lo cuenta como "Fecha de la foto original (versión editada)". En JPEG, esa fecha también se escribe en el EXIF de la copia.
- **Reanudar con opciones cambiadas**: el estado del destino (`_estado_takeout.jsonl`) ahora guarda las opciones que afectan a las copias (formato de carpetas, zona horaria, duplicados, etc.). Si se vuelve a correr sobre el mismo destino con otras, se avisa qué cambió y se pide confirmación antes de tocar nada: en la interfaz con un diálogo Sí/No, en consola con una pregunta, y sin consola interactiva se cancela salvo que se pase `--forzar-reanudar`. Los archivos ya copiados quedan como estaban. Los estados creados con versiones anteriores siguen funcionando (no avisan la primera vez y desde ahí guardan las opciones). La simulación solo lo avisa en el log.
- Tests nuevos: `test_edited_and_original_both_kept_and_edited_takes_original_date`, `test_resume_with_changed_options_requires_confirmation`, `test_cli_resume_with_changed_options`.

## V2.14 — 2026-12-06
- **Corregido con Claude.**
- En Windows, la **fecha de creación** de cada copia con fecha detectada ahora es la fecha de captura, igual que la de modificación (antes era el día en que se copió). Usa `SetFileTime` de Windows vía `ctypes`, sin instalar nada. En otros sistemas no hace nada. Lo controla la misma casilla/opción que la fecha de modificación (`--no-fechar`). Las copias sin fecha y los originales no se tocan.
- Nuevo test `test_creation_time_matches_capture_date_on_copies`.

## V2.13 — 2026-12-06
- **Corregido con Claude.**
- Las **copias** JPEG que no tienen ninguna fecha interna reciben la fecha detectada (`DateTimeOriginal` y `CreateDate` en EXIF) cuando esa fecha salió del JSON de Google o del nombre del archivo. No se recomprime la imagen. Los originales y las copias que ya tenían fecha no se tocan. Los PNG, HEIC y videos quedan como estaban.
- La deduplicación y la reanudación siguen usando el hash del original. Con `--verificar`, la copia se verifica antes de escribirle la fecha.
- Nueva casilla en la interfaz y opción `--no-escribir-fecha` para desactivarlo. El resumen cuenta cuántas copias recibieron fecha y el CSV lo anota en cada archivo.
- Nuevo test `test_writes_date_only_into_copies_without_embedded_date`.

## V2.12 — 2026-12-06
- **Corregido con Claude.**
- Fechas en UTC (JSON de Google y `mvhd` de videos) ahora se pasan a la hora local **del lugar** usando `geoData`/`geoDataExif` del JSON (`timezonefinder`). Antes se usaba siempre la zona de la PC, y fotos de viajes sin EXIF podían caer en el día equivocado. Cuando eso cambia el día, queda anotado en el CSV.
- Nueva opción `--zona-horaria` (nombre IANA, respeta horarios de verano históricos) y `--sin-zona-por-ubicacion` para volver al comportamiento anterior.
- Si falta `timezonefinder`/`tzdata` sigue funcionando como antes y lo avisa en el log.
- Tests nuevos: `test_json_date_uses_local_time_of_photo_location`, `test_named_time_zone_respects_historical_dst`.

## V2.11 — 2026-12-05
- **Corregido con Claude.**
- Los `.tgz` / `.tar.gz` ya no se descomprimen desde el principio por cada archivo: en la fase de copia se respeta el orden físico dentro del comprimido y cada archivo se lee una sola vez (el mismo `.part` sirve para el hash de duplicados y para la copia final). En una prueba con 300 fotos se pasó de 452 re-descompresiones a 2.
- Nuevo test `test_tgz_is_read_sequentially_without_restarting_gzip`.

## V2.1 — 2026-11-27
- **Generado con Google Antigravity.**
- Auditoría detallada de duplicados (`audit_duplicates_from_csv`): genera automáticamente `duplicados_pares_*.csv` (ordenado de más pesado a más liviano con origen omitido vs origen conservado y SHA-256) y `duplicados_detalle_*.txt` (desglose por tipo de archivo, carpetas origen, relación `.zip`/carpeta y top 30 más pesados), además de un resumen integrado en `resumen_*.txt`.
- Nuevo botón **"Auditar duplicados (CSV)..."** en `app.py` y parámetro `--auditar-csv RUTA_CSV` en `organizer.py` para analizar en segundos un `simulacion_*.csv` o `registro_*.csv` ya generado sin volver a escanear el disco.

## V2 — 2026-11-19
- **Generado con Google Antigravity** (cambio estructural mayor).
- Deduplicación global por contenido (`size + SHA-256`) en todo el backup, priorizando archivos con fecha frente a copias sin fecha.
- Índice global de `.json` (`SidecarIndex`) que empareja metadatos entre múltiples partes de Takeout (`Takeout`, `Takeout 2`, `-001`..`-005`), Live Photos (`aproximado` por stem) y nombres largos truncados usando `title`.
- Estado reanudable en destino (`_estado_takeout.jsonl`) y copia atómica segura vía `_tmp_copias/*.part` -> `os.replace`, con verificación opcional por relectura SHA-256 (`--verificar`), control de espacio libre (`ENOSPC`) y corte ordenado ante 25 errores consecutivos.
- Soporte `com.apple.quicktime.creationdate` (hora local en videos iPhone), separación entre EXIF confiable (`DateTimeOriginal`/`CreateDate`) y `EXIF DateTime (0x0132)` por debajo del JSON, y detección de formato por cabecera binaria (`_sniff_magic`).
- Filtrado de archivos basura (`._*`, `.DS_Store`, `Thumbs.db`, `desktop.ini`, `.picasa.ini`, `.trashed-*`, `__MACOSX`, 0 bytes) con conteo por motivo.
- Carpetas separadas `_SIN_FECHA/<ruta_relativa>` y `_OTROS/<ext>`, barra de progreso porcentual real en la interfaz y reporte `.csv` + resumen `.txt`, manteniendo soporte directo para `.zip`/`.tgz`/`.tar.gz`, RAW/HEIC, hora completa en nombres y diagnóstico Windows/OneDrive.

## V1.12 — 2026-11-17
- Soporte automático para rutas largas en Windows (`\\?\`) al abrir, leer y copiar archivos.
- Diagnóstico detallado ante errores `OSError` / `[Errno 22] Invalid argument` (indica la etapa exacta y detecta atributos de archivos solo en la nube / OneDrive / reparse point).
- Se muestra el resumen de los errores al finalizar en la interfaz gráfica (`app.py`).

## V1.11 — 2026-11-17
- Se agrega control centralizado de versión y fecha en `version.py` con la atribución `"Generado con Google Antigravity"`.
- Se muestra versión, fecha y atribución en la interfaz gráfica (`app.py`), encabezados de módulos, log de ejecución y mediante `--version` en consola (`organizer.py`).
- Se crea este `CHANGELOG.md` para registrar cada cambio con su versión y fecha.

## V1.1 — 2026-11-13
- Los archivos sin fecha válida ahora van por defecto a `Sin_Fecha/` en lugar de usar la fecha de modificación (`mtime`) en disco.
- En los `.json` de Google Takeout se lee únicamente `photoTakenTime` (se ignora `creationTime`).
- Validación estricta de rango de fechas (`>= 1980` y `<= hoy + 1 día`), rechazando valores como `1970-01-01` o `2099`.
- Soporte de lectura EXIF para archivos RAW (`.dng`, `.cr2`, `.cr3`, `.nef`, `.nrw`, `.arw`, `.srf`, `.sr2`, `.pef`, `.orf`, `.rw2`, `.srw`, `.raf`).

## V1.0 — 2026-11-13
- Versión inicial: interfaz gráfica Tkinter (`app.py`), motor recursivo y CLI (`organizer.py`), extracción EXIF / MP4 `mvhd` / JSON Takeout / nombre de archivo (`metadata.py`), lectura de `.zip`/`.tgz`, deduplicación por tamaño + SHA-256 y modo simulación.
