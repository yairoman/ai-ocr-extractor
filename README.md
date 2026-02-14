# ai-ocr-extractor

`ai-ocr-extractor` es una API en FastAPI para extraer informacion de PDFs e imagenes con OCR, con integracion de IA de **Google Gemini** para lectura avanzada de imagenes, salida estructurada y trazabilidad de ejecucion.

## Para que sirve

Esta aplicacion esta pensada para pipelines documentales donde necesitas:

- extraer texto de PDFs (nativo + OCR fallback);
- extraer texto de imagenes;
- usar IA de Gemini para OCR/lectura avanzada de imagenes complejas;
- obtener una salida completa con texto, tablas e imagenes clasificadas;
- guardar resultados y reutilizarlos por hash para evitar reprocesar.

## Que hace

Expone endpoints HTTP para:

- `GET /health`: estado del servicio y conectividad de MongoDB.
- `POST /extract/text`: extrae texto desde PDF o imagen.
- `POST /extract/text/path`: extrae texto desde una ruta local.
- `POST /extract/ai`: OCR de imagen usando Gemini.
- `POST /extract/full`: extraccion completa desde PDF (texto + tablas + imagenes).
- `POST /extract/full/path`: extraccion completa desde una ruta local.
- `POST /maintenance/cleanup`: limpieza manual de artefactos por vigencia.

## Mejoras implementadas

- Soporte dual de extraccion: texto nativo y OCR fallback con Tesseract.
- Cache por hash SHA-256 + firma de opciones para reutilizar resultados previos.
- Persistencia opcional en MongoDB del JSON completo.
- Integracion AI con Google Gemini para endpoint especializado de extraccion en imagenes.
- `markdown_unificado` para consolidar el contenido en una sola salida legible.
- Trazabilidad por request:
  - duracion;
  - advertencias de extraccion;
  - estado de cache;
  - estado de guardado en MongoDB;
  - ubicacion de archivos generados.
- Politica de retencion para limpiar `runtime/uploads`, `runtime/assets` y `runtime/results`.
- Autenticacion Bearer configurable para endpoints de extraccion.

## Explicacion tecnica

### Estructura principal

- `text_api.py`: capa HTTP (FastAPI), validaciones, auth, cache, MongoDB, retencion.
- `text_extractor.py`: extraccion de texto (PDF/imagen), OCR fallback, utilidades de validacion.
- `worker.py`: extraccion completa (texto, tablas, assets e inferencia basica de tipo de imagen).
- Gemini API: motor AI para `POST /extract/ai` (OCR/lectura multimodal sobre imagen).
- `runtime/`:
  - `uploads/`: archivos de entrada;
  - `assets/`: imagenes extraidas;
  - `results/`: JSON de salida.

### Flujo de alto nivel

1. Carga de configuracion desde `.env`.
2. Validacion de autenticacion (si esta habilitada).
3. Limpieza por vigencia (si esta habilitada).
4. Validacion del input (PDF o imagen) y limites de tamano.
5. Calculo de hash + firma de opciones.
6. Busqueda de resultado en cache (MongoDB) si aplica.
7. Ejecucion de extraccion (`text`, `ai` o `full`).
8. Generacion de `markdown_unificado`.
9. Guardado opcional en MongoDB y JSON local.
10. Respuesta con trazabilidad completa.

Documentacion extendida del flujo: `PROCESO_EXTRACCION_API.md`.

## Configuracion

1. Crear el archivo de entorno:

```bash
cp .env.sample .env
```

2. Ajustar variables clave:

- `EXTRACT_API_BEARER_TOKEN`
- `EXTRACT_MONGODB_ENABLED`
- `EXTRACT_MONGODB_URI`
- `EXTRACT_GEMINI_ENABLED`
- `EXTRACT_GEMINI_API_KEY`
- `EXTRACT_GEMINI_MODEL` (ejemplo: `gemini-flash-lite-latest`)

### Enfasis AI: Gemini

La capacidad AI del proyecto se implementa con **Google Gemini** y se usa en el endpoint:

- `POST /extract/ai`

Este flujo permite:

- OCR/lectura de imagenes con contexto multimodal;
- mejor respuesta en imagenes con estructuras complejas;
- control de `prompt` y `temperature` por request.

## Ejecucion local

### Requisitos

- Python 3.11+.
- Tesseract instalado en el sistema (para OCR local).

### Instalacion

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-api.txt
```

### Levantar servidor

```bash
.venv/bin/python -m uvicorn text_api:app --host ${EXTRACT_API_HOST:-0.0.0.0} --port ${EXTRACT_API_PORT:-8000} --reload
```

Swagger UI:

- [http://localhost:8000/docs](http://localhost:8000/docs)

### Verificacion rapida

```bash
curl -s http://127.0.0.1:8000/health
```

## Ejecucion con Docker

### Build + run

```bash
docker build -t ai-ocr-extractor:local .
docker run --rm -p 8000:8000 --env-file .env ai-ocr-extractor:local
```

### Docker Compose

```bash
docker compose up -d --build
docker compose logs -f text-extractor-api
```

## Ejemplos de uso

### Texto desde PDF o imagen

```bash
curl -X POST "http://localhost:8000/extract/text" \
  -H "Authorization: Bearer <tu_token>" \
  -F "file=@/ruta/archivo.pdf" \
  -F "max_pages=20" \
  -F "ocr_fallback=true"
```

### Extraccion completa de PDF

```bash
curl -X POST "http://localhost:8000/extract/full" \
  -H "Authorization: Bearer <tu_token>" \
  -F "file=@/ruta/archivo.pdf" \
  -F "max_pages=20"
```

### OCR con Gemini (imagen)

```bash
curl -X POST "http://localhost:8000/extract/ai" \
  -H "Authorization: Bearer <tu_token>" \
  -F "file=@/ruta/imagen.png" \
  -F "prompt=Extrae todo el texto tal como aparece en la imagen" \
  -F "temperature=0"
```

## Notas operativas

- Si ves `pymongo no disponible en runtime`, el servidor no esta corriendo con el entorno correcto.
- Levanta la API con `.venv/bin/python -m uvicorn ...` para asegurar dependencias.
- `.env` esta excluido de git por `.gitignore`.

## Nota final

Este proyecto fue generado utilizando vibe coding con Codex.
