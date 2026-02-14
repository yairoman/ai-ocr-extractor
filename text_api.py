#!/usr/bin/env python3

import base64
import copy
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shutil
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Optional
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, Form, HTTPException, Security, UploadFile, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

try:
    from text_extractor import (
        build_text_output,
        build_text_output_from_image_path,
        detect_language,
        detect_input_type_from_bytes,
        normalize_text,
        validate_input_path,
        validate_pdf_path,
    )
    from worker import build_output as build_full_output
except ModuleNotFoundError:
    # Backward compatibility with previous package layout under ./extract
    from extract.text_extractor import (
        build_text_output,
        build_text_output_from_image_path,
        detect_language,
        detect_input_type_from_bytes,
        normalize_text,
        validate_input_path,
        validate_pdf_path,
    )
    from extract.worker import build_output as build_full_output

try:
    from pymongo import MongoClient
    MONGOCLIENT_IMPORT_ERROR = None
except Exception as exc:
    MongoClient = None
    MONGOCLIENT_IMPORT_ERROR = str(exc)


load_dotenv(dotenv_path=Path(__file__).with_name(".env"), override=False)


def to_bool(value, default):
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    return default


def to_int(value, default, min_value=None):
    try:
        parsed = int(str(value))
    except Exception:
        parsed = default
    if min_value is not None:
        return max(min_value, parsed)
    return parsed


def to_float(value, default):
    try:
        return float(str(value))
    except Exception:
        return default


def resolve_storage_base_dir(raw_value):
    base = Path(raw_value or "runtime").expanduser()
    if base.is_absolute():
        return base
    return (Path(__file__).resolve().parent / base).resolve()


def sanitize_filename(name):
    raw_name = Path(name or "document.bin").name
    sanitized = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw_name).strip("._")
    if not sanitized:
        sanitized = "document.bin"

    stem, ext = os.path.splitext(sanitized)
    if not stem:
        stem = "document"
    ext = ext.lower() if ext else ".bin"
    return f"{stem}{ext}"


DEFAULT_MAX_PAGES = to_int(os.getenv("EXTRACT_API_MAX_PAGES_DEFAULT"), 0, 0)
DEFAULT_OCR_FALLBACK = to_bool(os.getenv("EXTRACT_API_OCR_FALLBACK_DEFAULT"), True)
MAX_FILE_SIZE_MB = to_int(os.getenv("EXTRACT_API_MAX_FILE_SIZE_MB"), 25, 1)
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024

STORAGE_BASE_DIR = resolve_storage_base_dir(os.getenv("EXTRACT_STORAGE_BASE_DIR", "runtime"))
UPLOADS_DIR = STORAGE_BASE_DIR / os.getenv("EXTRACT_UPLOADS_SUBDIR", "uploads")
ASSETS_DIR = STORAGE_BASE_DIR / os.getenv("EXTRACT_ASSETS_SUBDIR", "assets")
RESULTS_DIR = STORAGE_BASE_DIR / os.getenv("EXTRACT_RESULTS_SUBDIR", "results")

RETENTION_ENABLED = to_bool(os.getenv("EXTRACT_RETENTION_ENABLED"), True)
RETENTION_DAYS = to_int(os.getenv("EXTRACT_RETENTION_DAYS"), 7, 1)
CLEANUP_ON_REQUEST = to_bool(os.getenv("EXTRACT_CLEANUP_ON_REQUEST"), True)

KEEP_UPLOADS = to_bool(os.getenv("EXTRACT_KEEP_UPLOADS"), True)
SAVE_RESULT_JSON = to_bool(os.getenv("EXTRACT_SAVE_RESULT_JSON"), True)
UNIFIED_MARKDOWN_ENABLED = to_bool(os.getenv("EXTRACT_UNIFIED_MARKDOWN_ENABLED"), True)
CACHE_BY_HASH_ENABLED = to_bool(os.getenv("EXTRACT_CACHE_BY_HASH_ENABLED"), True)

MONGODB_ENABLED = to_bool(os.getenv("EXTRACT_MONGODB_ENABLED"), False)
MONGODB_URI = os.getenv("EXTRACT_MONGODB_URI", "mongodb://localhost:27017")
MONGODB_DATABASE = os.getenv("EXTRACT_MONGODB_DATABASE", "qa_pipeline_db")
MONGODB_COLLECTION = os.getenv("EXTRACT_MONGODB_COLLECTION", "extract_results")
MONGODB_TIMEOUT_MS = to_int(os.getenv("EXTRACT_MONGODB_TIMEOUT_MS"), 5000, 1000)

GEMINI_ENABLED = to_bool(os.getenv("EXTRACT_GEMINI_ENABLED"), True)
GEMINI_API_KEY = (os.getenv("EXTRACT_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
GEMINI_MODEL = os.getenv("EXTRACT_GEMINI_MODEL") or os.getenv("GEMINI_MODEL") or "gemini-2.0-flash"
GEMINI_BASE_URL = (
    os.getenv("EXTRACT_GEMINI_BASE_URL")
    or os.getenv("GEMINI_BASE_URL")
    or "https://generativelanguage.googleapis.com/v1beta"
).rstrip("/")
GEMINI_TEMPERATURE = to_float(os.getenv("EXTRACT_GEMINI_TEMPERATURE"), 0.0)
GEMINI_REQUEST_TIMEOUT_MS = to_int(os.getenv("EXTRACT_GEMINI_REQUEST_TIMEOUT_MS"), 120000, 1000)
GEMINI_MAX_OUTPUT_TOKENS = to_int(os.getenv("EXTRACT_GEMINI_MAX_OUTPUT_TOKENS"), 8192, 1)
GEMINI_IMAGE_PROMPT_DEFAULT = (
    os.getenv("EXTRACT_GEMINI_IMAGE_PROMPT")
    or "Extrae todo el texto visible de la imagen y devuelvelo en texto plano, respetando lineas y orden de lectura."
).strip()

AUTH_ENABLED = to_bool(os.getenv("EXTRACT_API_AUTH_ENABLED"), True)
AUTH_PROTECT_HEALTH = to_bool(os.getenv("EXTRACT_API_AUTH_PROTECT_HEALTH"), False)
API_BEARER_TOKEN = (os.getenv("EXTRACT_API_BEARER_TOKEN") or "").strip()

_MONGO_CLIENT = None
_MONGO_COLLECTION = None
_MONGO_ERROR = None
_BEARER_SCHEME = HTTPBearer(auto_error=False)


app = FastAPI(
    title="Extraction API",
    description="API para extraccion de texto/tablas/imagenes/diagramas desde PDF.",
    version="2.0.0",
)


class ExtractPathRequest(BaseModel):
    pdf_path: str = Field(..., description="Ruta absoluta o relativa del archivo (PDF o imagen)")
    max_pages: int = Field(default=DEFAULT_MAX_PAGES, ge=0)
    ocr_fallback: bool = DEFAULT_OCR_FALLBACK


def _validate_token(credentials):
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )

    scheme = (credentials.scheme or "").lower()
    token = (credentials.credentials or "").strip()
    if scheme != "bearer" or not secrets.compare_digest(token, API_BEARER_TOKEN):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


def require_auth(credentials: HTTPAuthorizationCredentials = Security(_BEARER_SCHEME)):
    if not AUTH_ENABLED:
        return
    if not API_BEARER_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Auth enabled but EXTRACT_API_BEARER_TOKEN is not configured",
        )
    _validate_token(credentials)


def require_auth_for_health(credentials: HTTPAuthorizationCredentials = Security(_BEARER_SCHEME)):
    if not AUTH_PROTECT_HEALTH:
        return
    require_auth(credentials)


def ensure_storage_dirs():
    for path in (STORAGE_BASE_DIR, UPLOADS_DIR, ASSETS_DIR, RESULTS_DIR):
        path.mkdir(parents=True, exist_ok=True)


def remove_path(path):
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
        return
    path.unlink(missing_ok=True)


def cleanup_directory(path, cutoff_ts):
    stats = {"scanned_entries": 0, "removed_entries": 0}
    if not path.exists():
        return stats

    for entry in path.iterdir():
        stats["scanned_entries"] += 1
        try:
            modified = entry.stat().st_mtime
        except FileNotFoundError:
            continue
        if modified >= cutoff_ts:
            continue
        remove_path(entry)
        stats["removed_entries"] += 1

    return stats


def cleanup_expired_storage():
    if not RETENTION_ENABLED:
        return {"enabled": False, "retention_days": RETENTION_DAYS}

    cutoff_ts = datetime.now(timezone.utc).timestamp() - (RETENTION_DAYS * 86400)
    ensure_storage_dirs()
    uploads = cleanup_directory(UPLOADS_DIR, cutoff_ts)
    assets = cleanup_directory(ASSETS_DIR, cutoff_ts)
    results = cleanup_directory(RESULTS_DIR, cutoff_ts)
    return {
        "enabled": True,
        "retention_days": RETENTION_DAYS,
        "uploads": uploads,
        "assets": assets,
        "results": results,
        "removed_total": uploads["removed_entries"] + assets["removed_entries"] + results["removed_entries"],
    }


def maybe_cleanup_expired_storage():
    if not CLEANUP_ON_REQUEST:
        return {"cleanup_on_request": False}
    stats = cleanup_expired_storage()
    stats["cleanup_on_request"] = True
    return stats


def write_uploaded_pdf(file_name, pdf_bytes):
    ensure_storage_dirs()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_name = sanitize_filename(file_name)
    target = UPLOADS_DIR / f"{timestamp}_{uuid4().hex}_{safe_name}"
    with open(target, "wb") as handle:
        handle.write(pdf_bytes)
    return target


def save_result_json(kind, result):
    if not SAVE_RESULT_JSON:
        return None
    ensure_storage_dirs()
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = RESULTS_DIR / f"{timestamp}_{uuid4().hex}_{kind}.json"
    with open(target, "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False)
    return str(target)


def parse_pdf_upload(pdf_file_name, pdf_bytes, content_type=None):
    parsed = parse_input_upload(pdf_file_name, pdf_bytes, content_type=content_type)
    if parsed["input_type"] != "pdf":
        raise HTTPException(
            status_code=400,
            detail="El endpoint /extract/full solo soporta PDF. Para imagenes usa /extract/text.",
        )
    return parsed


def parse_input_upload(file_name, file_bytes, content_type=None):
    filename = file_name or "input"
    if not file_bytes:
        raise HTTPException(status_code=400, detail="El archivo esta vacio")
    if len(file_bytes) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"El archivo excede el maximo permitido ({MAX_FILE_SIZE_MB} MB)",
        )

    input_type = detect_input_type_from_bytes(filename, file_bytes, content_type=content_type)
    if input_type is None:
        raise HTTPException(status_code=400, detail="Tipo de archivo no soportado. Usa PDF o imagen.")

    return {"filename": filename, "input_type": input_type}


def normalize_max_pages(max_pages):
    return max_pages if max_pages and max_pages > 0 else None


def elapsed_seconds(started_at):
    if started_at is None:
        return None
    elapsed = perf_counter() - started_at
    if elapsed < 0:
        elapsed = 0.0
    return round(elapsed, 6)


def sha256_bytes(pdf_bytes):
    return hashlib.sha256(pdf_bytes).hexdigest()


def sha256_file(pdf_path):
    digest = hashlib.sha256()
    with open(pdf_path, "rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def build_options_signature(options):
    normalized = options or {}
    serialized = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return digest, normalized


def build_unified_markdown(result):
    metadata = result.get("metadata") or {}
    pages = result.get("pages") or []
    sections = result.get("sections") or []

    lines = []
    lines.append("# Documento extraido")
    lines.append("")
    lines.append("## Metadata")
    lines.append(f"- doc_id: {result.get('doc_id', 'unknown')}")
    lines.append(f"- source_file: {result.get('source_file', 'unknown')}")
    lines.append(f"- pages: {metadata.get('pages', len(pages))}")
    lines.append(f"- language: {metadata.get('language', 'mixed')}")
    lines.append("")

    if sections:
        lines.append("## Secciones")
        lines.append("")
        for section in sections:
            title = section.get("title") or section.get("id") or "Seccion"
            page_from = section.get("page_from")
            page_to = section.get("page_to")
            if page_from is not None:
                lines.append(f"### {title} (pag {page_from}-{page_to or page_from})")
            else:
                lines.append(f"### {title}")
            lines.append("")
            section_text = (section.get("text") or "").strip()
            if section_text:
                lines.append(section_text)
                lines.append("")
    else:
        lines.append("## Paginas")
        lines.append("")
        for page in pages:
            page_num = page.get("page_number", "?")
            lines.append(f"### Pagina {page_num}")
            lines.append("")
            merged_text = (page.get("text_merged") or "").strip()
            if merged_text:
                lines.append(merged_text)
                lines.append("")

    return "\n".join(lines).strip()


def attach_unified_markdown(result):
    if not UNIFIED_MARKDOWN_ENABLED:
        return None
    markdown = build_unified_markdown(result)
    result["markdown_unificado"] = markdown
    result.setdefault("metadata", {})
    result["metadata"]["markdown_unificado_chars"] = len(markdown)
    return markdown


def get_mongo_collection():
    global _MONGO_CLIENT, _MONGO_COLLECTION, _MONGO_ERROR

    if not MONGODB_ENABLED:
        return None, "mongodb deshabilitado por configuracion"

    if MongoClient is None:
        if MONGOCLIENT_IMPORT_ERROR:
            return None, f"pymongo no disponible en runtime: {MONGOCLIENT_IMPORT_ERROR}"
        return None, "pymongo no esta instalado en runtime"

    if _MONGO_COLLECTION is not None:
        return _MONGO_COLLECTION, None

    if _MONGO_ERROR:
        return None, _MONGO_ERROR

    try:
        _MONGO_CLIENT = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=MONGODB_TIMEOUT_MS)
        _MONGO_CLIENT.admin.command("ping")
        _MONGO_COLLECTION = _MONGO_CLIENT[MONGODB_DATABASE][MONGODB_COLLECTION]
        return _MONGO_COLLECTION, None
    except Exception as exc:
        _MONGO_ERROR = str(exc)
        return None, _MONGO_ERROR


def save_result_mongodb(
    kind,
    result,
    source_hash=None,
    options=None,
    options_signature=None,
    request_duration_seconds=None,
):
    if not MONGODB_ENABLED:
        return {"enabled": False, "saved": False}

    collection, error = get_mongo_collection()
    if collection is None:
        return {
            "enabled": True,
            "saved": False,
            "database": MONGODB_DATABASE,
            "collection": MONGODB_COLLECTION,
            "error": error,
        }

    doc = {
        "kind": kind,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "doc_id": result.get("doc_id"),
        "source_file": result.get("source_file"),
        "source_hash": source_hash,
        "source_hash_algorithm": "sha256" if source_hash else None,
        "options": options or {},
        "options_signature": options_signature,
        "request_duration_seconds": request_duration_seconds,
        "result": result,
    }

    try:
        inserted = collection.insert_one(doc)
        return {
            "enabled": True,
            "saved": True,
            "database": MONGODB_DATABASE,
            "collection": MONGODB_COLLECTION,
            "inserted_id": str(inserted.inserted_id),
            "source_hash": source_hash,
            "options_signature": options_signature,
            "request_duration_seconds": request_duration_seconds,
        }
    except Exception as exc:
        return {
            "enabled": True,
            "saved": False,
            "database": MONGODB_DATABASE,
            "collection": MONGODB_COLLECTION,
            "error": str(exc),
        }


def find_cached_result_by_hash(kind, source_hash, options_signature):
    if not CACHE_BY_HASH_ENABLED:
        return None, {"enabled": False, "hit": False, "reason": "cache por hash deshabilitado"}

    if not MONGODB_ENABLED:
        return None, {"enabled": True, "hit": False, "reason": "mongodb deshabilitado"}

    collection, error = get_mongo_collection()
    if collection is None:
        return None, {"enabled": True, "hit": False, "error": error}

    try:
        cached = collection.find_one(
            {
                "kind": kind,
                "source_hash": source_hash,
                "options_signature": options_signature,
                "result": {"$exists": True},
            },
            sort=[("_id", -1)],
        )
        if not cached:
            return None, {"enabled": True, "hit": False}

        result = cached.get("result")
        if not isinstance(result, dict):
            return None, {"enabled": True, "hit": False, "reason": "resultado cache invalido"}

        return copy.deepcopy(result), {
            "enabled": True,
            "hit": True,
            "source_hash": source_hash,
            "options_signature": options_signature,
            "mongodb_document_id": str(cached.get("_id")),
            "cached_created_at": cached.get("created_at"),
        }
    except Exception as exc:
        return None, {"enabled": True, "hit": False, "error": str(exc)}


def build_cache_hit_response(result, cleanup_stats, cache_meta, request_started_at=None):
    response = copy.deepcopy(result)
    response.pop("_source_hash", None)
    request_duration = elapsed_seconds(request_started_at)
    response.setdefault("traceability", {})
    response["traceability"]["cleanup"] = cleanup_stats
    response["traceability"]["execution"] = {"duration_seconds": request_duration}
    response["traceability"]["cache"] = cache_meta
    response["traceability"]["cache"]["reused_previous_result"] = True
    response["traceability"]["mongodb"] = {
        "enabled": MONGODB_ENABLED,
        "saved": False,
        "database": MONGODB_DATABASE,
        "collection": MONGODB_COLLECTION,
        "reused_previous_result": True,
        "source": "cache_lookup",
        "mongodb_document_id": cache_meta.get("mongodb_document_id"),
        "request_duration_seconds": request_duration,
    }
    return response


def build_kind_for_text(input_type):
    if input_type == "image":
        return "text_image"
    return "text"


def resolve_image_mime_type(filename, content_type=None):
    normalized = str(content_type or "").strip().lower()
    if normalized.startswith("image/"):
        return normalized

    guessed, _ = mimetypes.guess_type(filename or "")
    guessed = str(guessed or "").strip().lower()
    if guessed.startswith("image/"):
        return guessed

    return "image/png"


def parse_gemini_text_from_response(payload):
    candidates = payload.get("candidates") or []
    chunks = []
    for candidate in candidates:
        content = (candidate or {}).get("content") or {}
        parts = content.get("parts") or []
        for part in parts:
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                chunks.append(text.strip())
    return normalize_text("\n".join(chunks))


def call_gemini_image_ocr(image_bytes, mime_type, prompt, temperature):
    if not GEMINI_ENABLED:
        raise RuntimeError("Gemini esta deshabilitado por configuracion (EXTRACT_GEMINI_ENABLED=false).")
    if not GEMINI_API_KEY or GEMINI_API_KEY.startswith("replace_with_"):
        raise RuntimeError(
            "Gemini API key no configurada. Define EXTRACT_GEMINI_API_KEY (o GEMINI_API_KEY) en .env."
        )

    model_path = GEMINI_MODEL if str(GEMINI_MODEL).startswith("models/") else f"models/{GEMINI_MODEL}"
    endpoint = f"{GEMINI_BASE_URL}/{model_path}:generateContent?key={urllib.parse.quote(GEMINI_API_KEY)}"
    payload = {
        "systemInstruction": {
            "parts": [
                {
                    "text": (
                        "Eres un motor OCR. Extrae texto fiel de imagenes. "
                        "No inventes contenido y conserva orden de lectura."
                    )
                }
            ]
        },
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt or GEMINI_IMAGE_PROMPT_DEFAULT},
                    {
                        "inlineData": {
                            "mimeType": mime_type,
                            "data": base64.b64encode(image_bytes).decode("utf-8"),
                        }
                    },
                ],
            }
        ],
        "generationConfig": {
            "temperature": float(temperature),
            "maxOutputTokens": GEMINI_MAX_OUTPUT_TOKENS,
        },
    }

    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=GEMINI_REQUEST_TIMEOUT_MS / 1000.0) as response:
            raw_body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raw_error = ""
        try:
            raw_error = exc.read().decode("utf-8")
        except Exception:
            raw_error = str(exc)
        raise RuntimeError(f"Gemini request fallo ({exc.code}): {raw_error[:700]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"No se pudo conectar con Gemini: {exc}") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"Timeout llamando Gemini ({GEMINI_REQUEST_TIMEOUT_MS} ms).") from exc

    try:
        response_payload = json.loads(raw_body)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Gemini devolvio JSON invalido.") from exc

    extracted_text = parse_gemini_text_from_response(response_payload)
    if not extracted_text:
        prompt_feedback = response_payload.get("promptFeedback")
        feedback_hint = f" promptFeedback={prompt_feedback}" if prompt_feedback else ""
        raise RuntimeError(f"Gemini devolvio contenido vacio para OCR de imagen.{feedback_hint}")

    usage = response_payload.get("usageMetadata") or {}
    return extracted_text, usage, response_payload


def build_ai_image_output(source_name, source_file, text, usage, prompt, mime_type, temperature):
    page = {
        "page_number": 1,
        "text_native": None,
        "text_ocr": text,
        "text_merged": text,
        "ocr_confidence": None,
        "layout_json": {
            "extractor": "gemini-image-ocr",
            "char_count": len(text),
            "source_kind": "image",
        },
    }

    warnings = []
    if not text:
        warnings.append({"code": "EMPTY_IMAGE_TEXT", "message": "Gemini no detecto texto en la imagen."})

    return {
        "doc_id": source_name,
        "source_file": source_file,
        "metadata": {
            "pages": 1,
            "language": detect_language([page]),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "extractor": "gemini-image-ocr",
            "source_type": "image",
            "ai_provider": "gemini",
            "ai_model": GEMINI_MODEL,
            "ai_temperature": float(temperature),
            "ai_prompt": prompt,
            "token_input": usage.get("promptTokenCount"),
            "token_output": usage.get("candidatesTokenCount"),
            "token_total": usage.get("totalTokenCount"),
        },
        "pages": [page],
        "traceability": {
            "extraction_warnings": warnings,
            "missing_sections": [],
            "ai": {
                "provider": "gemini",
                "model": GEMINI_MODEL,
                "mime_type": mime_type,
                "usage": usage,
            },
        },
    }


def finalize_result(
    kind,
    result,
    cleanup_stats,
    source_hash=None,
    options=None,
    options_signature=None,
    stored_upload_pdf=None,
    request_started_at=None,
):
    request_duration = elapsed_seconds(request_started_at)
    result.setdefault("traceability", {})
    result["traceability"]["cleanup"] = cleanup_stats
    result["traceability"]["execution"] = {"duration_seconds": request_duration}
    result["traceability"]["cache"] = {
        "enabled": CACHE_BY_HASH_ENABLED,
        "hit": False,
        "source_hash": source_hash,
        "options_signature": options_signature,
        "reused_previous_result": False,
    }

    if stored_upload_pdf:
        result["traceability"]["stored_upload_pdf"] = str(stored_upload_pdf)

    attach_unified_markdown(result)
    result["traceability"]["mongodb"] = save_result_mongodb(
        kind,
        result,
        source_hash=source_hash,
        options=options,
        options_signature=options_signature,
        request_duration_seconds=request_duration,
    )

    result_json_path = save_result_json(kind, result)
    result["traceability"]["stored_result_json"] = result_json_path
    return result


@app.get("/health")
def health(_=Depends(require_auth_for_health)):
    ensure_storage_dirs()
    mongo_status = {
        "enabled": MONGODB_ENABLED,
        "database": MONGODB_DATABASE,
        "collection": MONGODB_COLLECTION,
    }
    if MONGODB_ENABLED:
        _, mongo_error = get_mongo_collection()
        mongo_status["ready"] = mongo_error is None
        if mongo_error:
            mongo_status["error"] = mongo_error

    return {
        "status": "ok",
        "config": {
            "max_pages_default": DEFAULT_MAX_PAGES,
            "ocr_fallback_default": DEFAULT_OCR_FALLBACK,
            "max_file_size_mb": MAX_FILE_SIZE_MB,
            "retention_enabled": RETENTION_ENABLED,
            "retention_days": RETENTION_DAYS,
            "cleanup_on_request": CLEANUP_ON_REQUEST,
            "unified_markdown_enabled": UNIFIED_MARKDOWN_ENABLED,
            "cache_by_hash_enabled": CACHE_BY_HASH_ENABLED,
            "gemini_enabled": GEMINI_ENABLED,
            "gemini_model": GEMINI_MODEL,
            "gemini_key_configured": bool(GEMINI_API_KEY),
            "auth_enabled": AUTH_ENABLED,
            "auth_protect_health": AUTH_PROTECT_HEALTH,
            "auth_token_configured": bool(API_BEARER_TOKEN),
        },
        "storage": {
            "base_dir": str(STORAGE_BASE_DIR),
            "uploads_dir": str(UPLOADS_DIR),
            "assets_dir": str(ASSETS_DIR),
            "results_dir": str(RESULTS_DIR),
        },
        "mongodb": mongo_status,
    }


@app.post("/maintenance/cleanup", dependencies=[Depends(require_auth)])
def maintenance_cleanup():
    stats = cleanup_expired_storage()
    return {"status": "ok", "cleanup": stats}


@app.post("/extract/text", dependencies=[Depends(require_auth)])
async def extract_text_from_upload(
    file: UploadFile = File(...),
    max_pages: int = Form(default=DEFAULT_MAX_PAGES, ge=0),
    ocr_fallback: bool = Form(default=DEFAULT_OCR_FALLBACK),
):
    request_started_at = perf_counter()
    cleanup_stats = maybe_cleanup_expired_storage()
    pdf_bytes = await file.read()
    parsed = parse_input_upload(file.filename, pdf_bytes, content_type=file.content_type)
    filename = parsed["filename"]
    input_type = parsed["input_type"]
    kind = build_kind_for_text(input_type)
    normalized_max_pages = normalize_max_pages(max_pages)
    source_hash = sha256_bytes(pdf_bytes)
    options_signature, options = build_options_signature(
        {
            "input_type": input_type,
            "max_pages": normalized_max_pages,
            "ocr_fallback": bool(ocr_fallback),
        }
    )

    cached_result, cache_meta = find_cached_result_by_hash(kind, source_hash, options_signature)
    if cached_result is not None:
        return build_cache_hit_response(
            cached_result,
            cleanup_stats,
            cache_meta,
            request_started_at=request_started_at,
        )

    stored_pdf_path = write_uploaded_pdf(filename, pdf_bytes)
    try:
        if input_type == "pdf":
            result = build_text_output(
                pdf_path=str(stored_pdf_path),
                max_pages=normalized_max_pages,
                ocr_fallback=ocr_fallback,
            )
        else:
            result = build_text_output_from_image_path(str(stored_pdf_path))

        return finalize_result(
            kind,
            result,
            cleanup_stats,
            source_hash=source_hash,
            options=options,
            options_signature=options_signature,
            stored_upload_pdf=stored_pdf_path,
            request_started_at=request_started_at,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Fallo en extraccion de texto: {exc}") from exc
    finally:
        if not KEEP_UPLOADS and stored_pdf_path.exists():
            remove_path(stored_pdf_path)


@app.post("/extract/text/path", dependencies=[Depends(require_auth)])
def extract_text_from_path(payload: ExtractPathRequest):
    request_started_at = perf_counter()
    cleanup_stats = maybe_cleanup_expired_storage()
    try:
        input_type = validate_input_path(payload.pdf_path, allow_pdf=True, allow_image=True)
        kind = build_kind_for_text(input_type)
        source_hash = sha256_file(payload.pdf_path)
        normalized_max_pages = normalize_max_pages(payload.max_pages)
        options_signature, options = build_options_signature(
            {
                "input_type": input_type,
                "max_pages": normalized_max_pages,
                "ocr_fallback": bool(payload.ocr_fallback),
            }
        )

        cached_result, cache_meta = find_cached_result_by_hash(kind, source_hash, options_signature)
        if cached_result is not None:
            return build_cache_hit_response(
                cached_result,
                cleanup_stats,
                cache_meta,
                request_started_at=request_started_at,
            )

        if input_type == "pdf":
            result = build_text_output(
                pdf_path=payload.pdf_path,
                max_pages=normalized_max_pages,
                ocr_fallback=payload.ocr_fallback,
            )
        else:
            result = build_text_output_from_image_path(payload.pdf_path)

        return finalize_result(
            kind,
            result,
            cleanup_stats,
            source_hash=source_hash,
            options=options,
            options_signature=options_signature,
            request_started_at=request_started_at,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Fallo en extraccion de texto: {exc}") from exc


@app.post("/extract/ai", dependencies=[Depends(require_auth)])
async def extract_text_with_gemini_from_image(
    file: UploadFile = File(...),
    prompt: str = Form(default=GEMINI_IMAGE_PROMPT_DEFAULT),
    temperature: Optional[float] = Form(default=None),
):
    request_started_at = perf_counter()
    cleanup_stats = maybe_cleanup_expired_storage()
    file_bytes = await file.read()
    parsed = parse_input_upload(file.filename, file_bytes, content_type=file.content_type)
    filename = parsed["filename"]
    input_type = parsed["input_type"]
    if input_type != "image":
        raise HTTPException(status_code=400, detail="El endpoint /extract/ai solo soporta imagenes.")

    effective_temperature = GEMINI_TEMPERATURE if temperature is None else float(temperature)
    source_hash = sha256_bytes(file_bytes)
    options_signature, options = build_options_signature(
        {
            "provider": "gemini",
            "model": GEMINI_MODEL,
            "prompt": prompt,
            "temperature": effective_temperature,
            "mime_type": resolve_image_mime_type(filename, file.content_type),
        }
    )
    kind = "text_ai_image"

    cached_result, cache_meta = find_cached_result_by_hash(kind, source_hash, options_signature)
    if cached_result is not None:
        return build_cache_hit_response(
            cached_result,
            cleanup_stats,
            cache_meta,
            request_started_at=request_started_at,
        )

    stored_input_path = write_uploaded_pdf(filename, file_bytes)
    try:
        mime_type = resolve_image_mime_type(filename, file.content_type)
        extracted_text, usage, _raw = call_gemini_image_ocr(
            image_bytes=file_bytes,
            mime_type=mime_type,
            prompt=prompt,
            temperature=effective_temperature,
        )

        result = build_ai_image_output(
            source_name=filename,
            source_file=str(stored_input_path),
            text=extracted_text,
            usage=usage,
            prompt=prompt,
            mime_type=mime_type,
            temperature=effective_temperature,
        )

        return finalize_result(
            kind,
            result,
            cleanup_stats,
            source_hash=source_hash,
            options=options,
            options_signature=options_signature,
            stored_upload_pdf=stored_input_path,
            request_started_at=request_started_at,
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Fallo en extraccion AI (Gemini): {exc}") from exc
    finally:
        if not KEEP_UPLOADS and stored_input_path.exists():
            remove_path(stored_input_path)


@app.post("/extract/full", dependencies=[Depends(require_auth)])
async def extract_full_from_upload(
    file: UploadFile = File(...),
    max_pages: int = Form(default=DEFAULT_MAX_PAGES, ge=0),
):
    request_started_at = perf_counter()
    cleanup_stats = maybe_cleanup_expired_storage()
    pdf_bytes = await file.read()
    parsed = parse_pdf_upload(file.filename, pdf_bytes, content_type=file.content_type)
    filename = parsed["filename"]
    normalized_max_pages = normalize_max_pages(max_pages)
    source_hash = sha256_bytes(pdf_bytes)
    options_signature, options = build_options_signature({"max_pages": normalized_max_pages})

    cached_result, cache_meta = find_cached_result_by_hash("full", source_hash, options_signature)
    if cached_result is not None:
        return build_cache_hit_response(
            cached_result,
            cleanup_stats,
            cache_meta,
            request_started_at=request_started_at,
        )

    stored_pdf_path = write_uploaded_pdf(filename, pdf_bytes)
    try:
        result = build_full_output(
            pdf_path=str(stored_pdf_path),
            max_pages=normalized_max_pages,
            assets_dir=str(ASSETS_DIR),
        )
        return finalize_result(
            "full",
            result,
            cleanup_stats,
            source_hash=source_hash,
            options=options,
            options_signature=options_signature,
            stored_upload_pdf=stored_pdf_path,
            request_started_at=request_started_at,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Fallo en extraccion completa: {exc}") from exc
    finally:
        if not KEEP_UPLOADS and stored_pdf_path.exists():
            remove_path(stored_pdf_path)


@app.post("/extract/full/path", dependencies=[Depends(require_auth)])
def extract_full_from_path(payload: ExtractPathRequest):
    request_started_at = perf_counter()
    cleanup_stats = maybe_cleanup_expired_storage()
    try:
        validate_pdf_path(payload.pdf_path)
        source_hash = sha256_file(payload.pdf_path)
        normalized_max_pages = normalize_max_pages(payload.max_pages)
        options_signature, options = build_options_signature({"max_pages": normalized_max_pages})

        cached_result, cache_meta = find_cached_result_by_hash("full", source_hash, options_signature)
        if cached_result is not None:
            return build_cache_hit_response(
                cached_result,
                cleanup_stats,
                cache_meta,
                request_started_at=request_started_at,
            )

        result = build_full_output(
            pdf_path=payload.pdf_path,
            max_pages=normalized_max_pages,
            assets_dir=str(ASSETS_DIR),
        )
        return finalize_result(
            "full",
            result,
            cleanup_stats,
            source_hash=source_hash,
            options=options,
            options_signature=options_signature,
            request_started_at=request_started_at,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Fallo en extraccion completa: {exc}") from exc
