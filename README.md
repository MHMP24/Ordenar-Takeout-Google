# Organizador de Backup Google Takeout por Fecha

> **Creado por Claude** · Versión actual e historial en [CHANGELOG.md](CHANGELOG.md).

Aplicación de escritorio (y consola) pensada para recorrer recursivamente backups de **Google Takeout** (carpetas con múltiples subcarpetas, backups partidos en varias partes o archivos `.zip` / `.tgz` / `.tar.gz`), detectar la **fecha real de captura** de cada foto y video y copiarlo de forma atómica y reanudable a una carpeta nueva organizada por fecha, **sin borrar ni modificar los archivos originales**.

## Instalación

Solo hace falta **Python 3.9 o más nuevo**. Hacé doble clic en `Iniciar Organizador.bat`: si no encuentra Python, te ofrece instalarlo (con `winget`) o abre la página de descarga.

Las librerías (`Pillow`, `timezonefinder`, `tzdata`) **se instalan solas** la primera vez que se abre la app, con una ventanita de progreso. `Pillow` es obligatoria. `timezonefinder` y `tzdata` sirven para pasar la hora del JSON de Google a la hora **del lugar** donde se sacó cada foto; si no se pueden instalar (por ejemplo, sin internet), la app funciona igual con la hora de esta PC, avisa una sola vez y lo reintenta sola otro día.

Si preferís instalarlas a mano, o desactivar la instalación automática (`ORDENAR_TAKEOUT_SIN_AUTOINSTALAR=1`):

```powershell
pip install -r requirements.txt
```

Si algún día se empaqueta con PyInstaller, la instalación automática se apaga sola y las librerías tienen que ir dentro del paquete: `pyinstaller --collect-all timezonefinder --collect-data tzdata ...`.

## Cómo usar (modo visual)

1. Hacé doble clic en `Iniciar Organizador.bat` (o ejecutá `python app.py`).
2. En **Origen**, elegí la carpeta de tu disco Lexar (o directamente el archivo `.zip` / `.tgz`).
3. En **Carpeta Destino**, elegí una carpeta **fuera** del origen.
4. Elegí el formato de carpetas (por defecto `AAAA / AAAA-MM-DD`, o `AAAA-MM-DD`, `AAAA / MM`, etc.).
5. Recomendado: probá primero con **Simular (Vista previa sin copiar)** (genera `simulacion_*.csv` y `resumen_simulacion_*.txt` sin copiar archivos) y luego presioná **Copiar y organizar archivos**.
6. Durante el proceso podés tocar **Pausar** (no copia nada hasta que toques **Reanudar**) o **Cancelar** (corta enseguida, aunque esté copiando un video grande). Cerrar la ventana con la X en plena copia pregunta y cancela de la misma forma.

### ¿Qué pasa si cancelo y después borro lo que ya se copió?

Nada malo: la próxima corrida sobre el mismo destino **vuelve a copiar lo que falte**. El estado (`_estado_takeout.jsonl`) nunca da un archivo por hecho sin comprobar que la copia sigue existiendo en el destino, y lo mismo pasa con la deduplicación: si la copia "ganadora" de un grupo de duplicados ya no está, se copia otra vez. Cancelar nunca deja archivos a medio copiar en el destino (cada copia se arma en `_tmp_copias/*.part` y recién al final se mueve a su lugar) y los originales no se tocan. Si querés empezar de cero, borrá la carpeta destino entera (incluido `_estado_takeout.jsonl`).

## Novedades clave (V2)

- **Deduplicación global por contenido (`tamaño + SHA-256`) y auditoría de duplicados**: detecta fotos repetidas entre distintos álbumes o carpetas aunque tengan distinto nombre o distinta fecha detectada, priorizando siempre los archivos con fecha real. Cuando hay duplicados, genera `duplicados_pares_*.csv` y `duplicados_detalle_*.txt` (desglose por carpeta origen, tipo de archivo, `.zip` vs carpeta y los 30 duplicados más pesados). También podés auditar en segundos un CSV ya generado con el botón **Auditar duplicados (CSV)...** o `--auditar-csv`.
- **Índice global de `.json` entre partes de Takeout**: empareja fotos y metadatos aunque estén en partes distintas (`takeout-...-001`, `takeout-...-005`, `Takeout 2`, etc.), soporta variantes `(1)`, `-edited`/`-editado`, nombres truncados usando `title`, y emparejamiento aproximado para Live Photos (`IMG_500.MOV` con `IMG_500.JPG.json`).
- **Reanudable y copia atómica**: guarda el avance en `_estado_takeout.jsonl` y copia vía `_tmp_copias/*.part` → `os.replace`. Si se corta la luz o desconectás el USB, volvés a ejecutar sobre el mismo destino y continúa donde quedó sin crear duplicados. Opcionalmente puede releer y verificar SHA-256 de cada copia.
- **Fotos editadas y reanudación segura (V2.15)**: las versiones `-edited`/`-editado` se copian junto a la original, y si la editada no tiene fecha propia usa la de la original. Si se reanuda sobre un destino con opciones distintas a las de la copia empezada, avisa qué cambió y pide confirmación antes de tocar nada (en consola, `--forzar-reanudar` para no preguntar).
- **Empezar de cero y marca de finalización (V2.21)**: si las opciones cambiaron, se puede empezar de cero: lo que había en el destino se mueve (instantáneo, mismo disco) a `_Ordenamiento_anterior_...` con un LEEME, y se copia todo de nuevo sin mezclar formatos (en consola, `--empezar-de-cero`). En la raíz del destino queda `!ORDENAMIENTO_COMPLETO.txt`, `!ORDENAMIENTO_COMPLETO_CON_ERRORES.txt` o `!ORDENAMIENTO_SIN_TERMINAR.txt`, así quien lo abra sabe si terminó bien o quedó cortado, pausado o cancelado.
- **Conciliación origen = resultado (V2.22)**: el resumen TXT, el diálogo final y un `conciliacion_*.csv` cuadran el origen contra lo que hizo la app. Arranca con la misma cuenta que Propiedades de Windows (cada `.zip`/`.tar`/`.tgz` cuenta como 1 archivo) y después reparte cada archivo analizado (los sueltos y cada uno de los que están adentro de los comprimidos) en una sola categoría: fotos/videos copiados (con los sin fecha incluidos), duplicados, JSON de Google usados / sin foto / otros, ignorados (detallados por extensión y motivo), errores. Cierra con "Diferencia 0 -> CUADRA" o lista lo que no cuadra.
- **Control de espacio y errores consecutivos**: advierte si falta espacio en disco, frena limpiamente ante `ENOSPC` o 25 errores seguidos, soporta rutas largas en Windows (`\\?\`) y diagnostica archivos bloqueados/en la nube de OneDrive.
- **Limpieza automática**: filtra archivos basura (`._*` de macOS, `.DS_Store`, `Thumbs.db`, `desktop.ini`, `.trashed-*` de Android, `__MACOSX`, 0 bytes). Los archivos sin fecha van a `_SIN_FECHA/<carpeta_original>` y los otros archivos (si activás incluirlos) a `_OTROS/<ext>`.

## Cómo detecta la fecha real de cada archivo

1. **Metadatos internos confiables**:
   - **Fotos** (`.jpg`, `.heic`, `.heif`, `.avif`, `.png`, `.webp`, `.jxl`, `.tiff`, y **RAW** `.dng`, `.cr2`, `.cr3`, `.nef`, `.arw`, `.pef`, `.raf`, `.orf`, `.rw2`, `.srw`): `EXIF DateTimeOriginal` / `CreateDate` detectando el formato real por cabecera binaria (también si la extensión está mal nombrada).
   - **Videos** (`.mp4`, `.mov`, `.m4v`, `.3gp`, `.mp`, etc.): `com.apple.quicktime.creationdate` (hora local en videos iPhone).
2. **Metadatos `.json` de Google Takeout**: lee únicamente `photoTakenTime` (ignora `creationTime` porque es la fecha de subida a Google).
3. **Metadatos internos secundarios**: `EXIF DateTime (0x0132)` en fotos y átomo `moov/mvhd` (UTC a hora local) en videos.
4. **Nombre del archivo**: patrones con fecha y hora como `IMG_20230514_153022.jpg`, `PXL_20230514_153022123.jpg`, `WhatsApp Image 2023-05-14 at 15.30.22.jpeg` o `IMG-20230514-WA0001.jpg`.
5. **Sin fecha válida (`_SIN_FECHA/`)**: fechas `< 1980` o futuras (`> hoy + 2 días`) se descartan y el archivo va a `_SIN_FECHA/` (usar `mtime` del disco es opcional y viene desactivado por defecto).

> **Fecha dentro de las copias (V2.13):** si una foto JPEG no tiene ninguna fecha interna y la fecha salió del JSON de Google o del nombre, la **copia** recibe esa fecha en su EXIF, así otros programas (Google Fotos, Windows) la ordenan bien. Los originales nunca se tocan y las copias que ya tenían fecha quedan idénticas. Se desactiva con la casilla de la interfaz o con `--no-escribir-fecha`.

> **Ubicación dentro de las copias (V2.18):** si una foto JPEG no tiene GPS propio y el JSON de Google trae la ubicación, la **copia** recibe latitud, longitud y altitud en su EXIF, así se ve en el mapa de otros programas. Nunca se pisa un GPS existente ni se toca la fecha por eso. Se desactiva con la casilla de la interfaz o con `--no-escribir-gps`.

> **Fecha de creación en Windows (V2.14):** las copias con fecha detectada quedan con creación y modificación iguales a la fecha de captura, así el Explorador y las subidas a la nube las ordenan bien.

> **Zona horaria (V2.12):** el JSON de Google y los videos guardan la hora en UTC. Si el JSON trae ubicación (`geoData`), la hora se pasa a la hora local **del lugar donde se sacó la foto** (así una foto de un viaje no cae en el día equivocado). Si no hay ubicación, se usa `--zona-horaria` (respeta horarios de verano viejos, ej. Argentina 2007-2009), luego `--utc-offset` y por último la zona de la PC. Necesita `pip install timezonefinder tzdata`; sin eso funciona como antes y lo avisa en el log.

## Uso opcional por consola

```powershell
python organizer.py --version
python organizer.py "E:\Takeout" "D:\Fotos_Ordenadas" --simular
python organizer.py "E:\Takeout" "D:\Fotos_Ordenadas" --formato "%Y/%Y-%m-%d" --verificar
python organizer.py "E:\Takeout" "D:\Fotos_Ordenadas" --incluir-otros --utc-offset -3
python organizer.py "E:\Takeout" "D:\Fotos_Ordenadas" --zona-horaria America/Argentina/Buenos_Aires
# En consola: el primer Ctrl+C cancela limpio y guarda el avance; un segundo Ctrl+C corta ya.
python organizer.py --auditar-csv "D:\Fotos_Ordenadas\simulacion_20261127_150000.csv"
```
