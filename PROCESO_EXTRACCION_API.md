# Proceso de Extraccion API (Paso a Paso)

## 1. Objetivo

Documentar como funciona la API de extraccion de PDF:

- extraccion de texto
- extraccion completa (texto + tablas + imagenes + clasificacion basica de diagramas)
- generacion de `markdown_unificado`
- guardado opcional en MongoDB
- reutilizacion opcional de resultados previos por hash SHA-256
- limpieza automatica por vigencia de archivos

## 2. Endpoints principales

- `GET /health`
- `POST /extract/text` (PDF o imagen)
- `POST /extract/text/path` (PDF o imagen)
- `POST /extract/ai` (imagen, OCR con Google Gemini)
- `POST /extract/full` (solo PDF)
- `POST /extract/full/path` (solo PDF)
- `POST /maintenance/cleanup`

## 3. Flujo general de una solicitud

```mermaid
flowchart TD
    A["Request API"] --> B["Cargar config desde .env"]
    B --> B2["Validar Authorization Bearer (si auth habilitada)"]
    B2 --> C["Limpieza por vigencia si esta habilitada"]
    C --> D["Validar archivo PDF/imagen o ruta"]
    D --> E["Calcular hash SHA-256 del archivo de entrada"]
    E --> E2["Calcular firma de opciones de extraccion"]
    E2 --> F{"Existe resultado previo en Mongo para hash + opciones?"}
    F -- "Si" --> G["Reusar JSON previo"]
    F -- "No" --> H["Ejecutar extractor (text, ai o full)"]
    H --> I["Generar markdown_unificado"]
    I --> J["Guardar resultado en MongoDB (opcional)"]
    J --> K["Guardar JSON en disco (opcional)"]
    G --> L["Responder JSON al cliente"]
    K --> L
```

## 4. Paso a paso: `/extract/text` (upload)

1. La API recibe archivo multipart (`file`) y parametros (`max_pages`, `ocr_fallback`).
2. Valida token Bearer si `EXTRACT_API_AUTH_ENABLED=true`.
3. Ejecuta limpieza automatica si `EXTRACT_CLEANUP_ON_REQUEST=true`.
4. Valida tipo de archivo (PDF o imagen) y tamano maximo (`EXTRACT_API_MAX_FILE_SIZE_MB`).
5. Calcula hash SHA-256 del archivo de entrada.
6. Calcula firma de opciones de extraccion (`max_pages`, `ocr_fallback`).
7. Si `EXTRACT_CACHE_BY_HASH_ENABLED=true`, busca en MongoDB por `kind + hash + opciones`.
8. Si hay hit de cache, regresa el JSON previo sin reprocesar.
9. Si no hay hit, guarda temporalmente el archivo en `runtime/uploads`.
10. Ejecuta extraccion de texto:
- intenta texto nativo (PyMuPDF -> pypdf -> pdfplumber).
- aplica OCR por pagina vacia si `ocr_fallback=true` y Tesseract disponible.
- si la entrada es imagen, aplica OCR directo sobre la imagen.
11. Construye `markdown_unificado` del contenido extraido.
12. Guarda documento en MongoDB si `EXTRACT_MONGODB_ENABLED=true`.
13. Guarda JSON en `runtime/results` si `EXTRACT_SAVE_RESULT_JSON=true`.
14. Devuelve respuesta JSON.
15. Si `EXTRACT_KEEP_UPLOADS=false`, elimina el archivo subido al finalizar.

```mermaid
sequenceDiagram
    participant C as Cliente
    participant API as FastAPI
    participant EXT as Text Extractor
    participant FS as File Storage
    participant MDB as MongoDB

    C->>API: POST /extract/text (PDF o imagen)
    API->>API: Cleanup por vigencia (opcional)
    API->>API: Validar archivo y tamano
    API->>FS: Guardar upload en runtime/uploads
    API->>EXT: build_text_output()
    EXT-->>API: pages + metadata + warnings
    API->>API: Generar markdown_unificado
    API->>MDB: insertOne(result) (opcional)
    API->>FS: Guardar JSON result (opcional)
    API-->>C: JSON final
```

## 5. Paso a paso: `/extract/full` (upload)

1. Repite validaciones y almacenamiento inicial del flujo de texto.
2. Valida que el archivo sea PDF (si llega imagen, responde `400`).
3. Ejecuta extraccion completa desde `worker.py`:
- `pages`: texto nativo + OCR fallback en paginas vacias.
- `sections`: secciones derivadas desde texto.
- `tables`: Camelot y fallback pdfplumber.
- `images`: extraccion con PyMuPDF, OCR por imagen y clasificacion (`diagram`, `flowchart`, `image`, `other`).
4. Agrega `markdown_unificado`.
5. Calcula hash SHA-256 y firma de opciones (`max_pages`).
6. Si `EXTRACT_CACHE_BY_HASH_ENABLED=true`, puede reusar resultado previo por `hash + opciones`.
7. Si no hay cache hit, guarda JSON final en MongoDB (opcional) y en disco (opcional).
8. Retorna respuesta completa.

```mermaid
flowchart TD
    A["/extract/full"] --> B["Validar PDF"]
    B --> C["Guardar upload"]
    C --> D["Extraer pages y OCR fallback"]
    D --> E["Construir sections"]
    E --> F["Extraer tables (camelot/pdfplumber)"]
    F --> G["Extraer images + OCR + clasificacion"]
    G --> H["Generar markdown_unificado"]
    H --> I["Persistir en MongoDB (opcional)"]
    I --> J["Persistir JSON local (opcional)"]
    J --> K["Retornar JSON final"]
```

## 6. Paso a paso: `/extract/ai` (upload imagen con Gemini)

1. Recibe imagen en `multipart/form-data` (`file`) y parametros opcionales (`prompt`, `temperature`).
2. Valida token Bearer si `EXTRACT_API_AUTH_ENABLED=true`.
3. Ejecuta limpieza por vigencia si `EXTRACT_CLEANUP_ON_REQUEST=true`.
4. Valida que el archivo sea imagen y tamano maximo.
5. Calcula hash SHA-256 del archivo y firma de opciones (`model`, `prompt`, `temperature`, `mime_type`).
6. Si hay cache hit por hash+opciones en MongoDB, regresa resultado previo.
7. Si no hay cache hit, llama a Gemini `generateContent` con `inlineData` (base64 imagen).
8. Construye salida estandar (`pages[0].text_merged`, `metadata.ai_model`, `traceability.ai`).
9. Genera `markdown_unificado`.
10. Guarda resultado en MongoDB y en `runtime/results` (segun configuracion).
11. Responde JSON final.

## 7. Paso a paso: endpoints por ruta (`/path`)

1. Reciben JSON con `pdf_path`.
2. No guardan upload nuevo (usan ruta existente).
3. Ejecutan extraccion `text` o `full`.
4. Agregan `markdown_unificado`.
5. Guardan en MongoDB (opcional) y JSON local (opcional).
6. Devuelven JSON final.

## 8. Politica de vigencia y limpieza

La API usa estas carpetas:

- `runtime/uploads`
- `runtime/assets`
- `runtime/results`

Control de vigencia por `.env`:

- `EXTRACT_RETENTION_ENABLED`
- `EXTRACT_RETENTION_DAYS`
- `EXTRACT_CLEANUP_ON_REQUEST`

Limpieza manual:

- `POST /maintenance/cleanup`

```mermaid
flowchart TD
    A["Inicio cleanup"] --> B{"Retention habilitada?"}
    B -- "No" --> C["Salir sin borrar"]
    B -- "Si" --> D["Calcular fecha limite"]
    D --> E["Escanear uploads/assets/results"]
    E --> F["Eliminar entradas vencidas"]
    F --> G["Retornar estadisticas de limpieza"]
```

## 9. Estructura del resultado final (resumen)

Campos base:

- `doc_id`
- `source_file`
- `metadata`
- `pages`
- `traceability`
- `markdown_unificado`
- `traceability.execution.duration_seconds`

Campos extra en `full`:

- `sections`
- `tables`
- `images`

Campos extra en `extract/ai`:

- `metadata.ai_provider`
- `metadata.ai_model`
- `metadata.token_input`, `metadata.token_output`, `metadata.token_total`
- `traceability.ai`

Trazabilidad de persistencia:

- `traceability.mongodb`
- `traceability.cache`
- `traceability.stored_result_json`
- `traceability.stored_upload_pdf` (cuando aplica)

## 10. Guardado en MongoDB como documento JSON

Si `EXTRACT_MONGODB_ENABLED=true`, se inserta un documento con esta forma:

```json
{
  "kind": "text|text_image|text_ai_image|full",
  "created_at": "2026-02-13T00:00:00Z",
  "doc_id": "archivo.pdf",
  "source_file": "/ruta/al/pdf",
  "request_duration_seconds": 1.234567,
  "result": { "...json completo de la API..." }
}
```

Configuracion recomendada:

```dotenv
EXTRACT_MONGODB_ENABLED=true
EXTRACT_MONGODB_URI=mongodb://usuario:password@host:27017
EXTRACT_MONGODB_DATABASE=qa_pipeline_db
EXTRACT_MONGODB_COLLECTION=extract_results
EXTRACT_MONGODB_TIMEOUT_MS=5000
```

## 11. Notas operativas

- `extract/text` soporta PDF e imagen (`png/jpg/jpeg/webp/tif/tiff/bmp/gif/heic/heif`).
- `extract/ai` soporta solo imagen y usa Gemini.
- `extract/full` soporta solo PDF.
- OCR requiere binario de Tesseract instalado en el servidor.
- `extract/ai` requiere `EXTRACT_GEMINI_API_KEY` (o `GEMINI_API_KEY`) en `.env`.
- Para Dokploy, usar volumen persistente para `runtime` y variables de entorno del archivo `.env.sample`.
