#!/usr/bin/env python3

import io
import os
import re
import tempfile
from datetime import datetime, timezone

SUPPORTED_IMAGE_EXTENSIONS = {
    ".bmp",
    ".dib",
    ".gif",
    ".heic",
    ".heif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}


def _to_bool_env(value, default=True):
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    return default


def configure_fitz_runtime(fitz_module):
    # Silencia warnings/errores de parsing de MuPDF en consola (ej: wrong pointing object).
    if not _to_bool_env(os.getenv("EXTRACT_PYMUPDF_SILENCE_WARNINGS"), True):
        return

    tools = getattr(fitz_module, "TOOLS", None)
    if tools is None:
        return

    for method_name in ("mupdf_display_errors", "mupdf_display_warnings"):
        method = getattr(tools, method_name, None)
        if callable(method):
            try:
                method(False)
            except Exception:
                pass


def optional_imports():
    modules = {
        "fitz": None,
        "pypdf_reader": None,
        "pdfplumber": None,
        "pytesseract": None,
        "pil_image": None,
    }

    try:
        import fitz as fitz_module  # type: ignore

        configure_fitz_runtime(fitz_module)
        modules["fitz"] = fitz_module
    except Exception:
        pass

    try:
        from pypdf import PdfReader as pypdf_reader  # type: ignore

        modules["pypdf_reader"] = pypdf_reader
    except Exception:
        pass

    try:
        import pdfplumber as pdfplumber_module  # type: ignore

        modules["pdfplumber"] = pdfplumber_module
    except Exception:
        pass

    try:
        import pytesseract as pytesseract_module  # type: ignore

        tesseract_cmd = os.getenv("TESSERACT_CMD")
        if tesseract_cmd:
            pytesseract_module.pytesseract.tesseract_cmd = tesseract_cmd

        modules["pytesseract"] = pytesseract_module
    except Exception:
        pass

    try:
        from PIL import Image as pil_image  # type: ignore

        modules["pil_image"] = pil_image
    except Exception:
        pass

    return modules


def normalize_text(text):
    if not text:
        return ""
    text = str(text).replace("\x00", "")
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def limit_pages(total_pages, max_pages):
    if max_pages and max_pages > 0:
        return min(total_pages, max_pages)
    return total_pages


def detect_input_type_from_filename(filename):
    ext = os.path.splitext(str(filename or ""))[1].lower()
    if ext == ".pdf":
        return "pdf"
    if ext in SUPPORTED_IMAGE_EXTENSIONS:
        return "image"
    return None


def detect_image_from_bytes(image_bytes, modules):
    pil_image = modules.get("pil_image")
    if pil_image is None:
        return False
    try:
        img = pil_image.open(io.BytesIO(image_bytes))
        img.verify()
        return True
    except Exception:
        return False


def detect_input_type_from_bytes(filename, file_bytes, content_type=None):
    detected = detect_input_type_from_filename(filename)
    if detected:
        return detected

    if file_bytes.startswith(b"%PDF"):
        return "pdf"

    normalized_content_type = str(content_type or "").strip().lower()
    if normalized_content_type == "application/pdf":
        return "pdf"
    if normalized_content_type.startswith("image/"):
        return "image"

    modules = optional_imports()
    if detect_image_from_bytes(file_bytes, modules):
        return "image"
    return None


def detect_input_type_from_path(file_path):
    detected = detect_input_type_from_filename(file_path)
    if detected:
        return detected

    try:
        with open(file_path, "rb") as handle:
            head = handle.read(32)
    except Exception:
        return None

    if head.startswith(b"%PDF"):
        return "pdf"

    modules = optional_imports()
    try:
        with open(file_path, "rb") as handle:
            data = handle.read()
    except Exception:
        return None

    if detect_image_from_bytes(data, modules):
        return "image"

    return None


def detect_language(pages):
    corpus = "\n".join([page.get("text_merged", "") for page in pages])[:10000].lower()
    if not corpus:
        return "mixed"

    es_tokens = [" el ", " la ", " de ", " y ", " para ", " con ", " que "]
    en_tokens = [" the ", " and ", " for ", " with ", " from ", " this "]

    es_score = sum(1 for token in es_tokens if token in corpus)
    en_score = sum(1 for token in en_tokens if token in corpus)

    if es_score > en_score:
        return "es"
    if en_score > es_score:
        return "en"
    return "mixed"


def ocr_from_image_bytes(image_bytes, modules):
    pytesseract = modules.get("pytesseract")
    pil_image = modules.get("pil_image")
    if pytesseract is None or pil_image is None:
        return "", None

    try:
        img = pil_image.open(io.BytesIO(image_bytes)).convert("L")
        img = img.point(lambda x: 0 if x < 180 else 255, mode="1")

        try:
            text = pytesseract.image_to_string(img, lang="spa+eng")
        except Exception:
            text = pytesseract.image_to_string(img)

        text = normalize_text(text)
        confidence = None
        return text, confidence
    except Exception:
        return "", None


def resolve_ocr_availability(modules):
    pytesseract = modules.get("pytesseract")
    pil_image = modules.get("pil_image")
    if pytesseract is None or pil_image is None:
        return False, "pytesseract o Pillow no estan disponibles."

    try:
        pytesseract.get_tesseract_version()
        return True, None
    except Exception as exc:
        return False, f"Tesseract OCR no disponible en runtime: {exc}"


def extract_pages(pdf_path, max_pages, modules):
    fitz_module = modules.get("fitz")
    pypdf_reader = modules.get("pypdf_reader")
    pdfplumber_module = modules.get("pdfplumber")

    if fitz_module is not None:
        try:
            pages = []
            with fitz_module.open(pdf_path) as doc:
                limit = limit_pages(len(doc), max_pages)
                for i in range(limit):
                    page = doc[i]
                    native = normalize_text(page.get_text("text"))
                    pages.append(
                        {
                            "page_number": i + 1,
                            "text_native": native or None,
                            "text_ocr": None,
                            "text_merged": native,
                            "ocr_confidence": None,
                            "layout_json": {
                                "extractor": "pymupdf",
                                "char_count": len(native),
                                "blocks": len(page.get_text("blocks") or []),
                            },
                        }
                    )
            return pages, "pymupdf"
        except Exception:
            pass

    if pypdf_reader is not None:
        try:
            reader = pypdf_reader(pdf_path)
            pages = []
            limit = limit_pages(len(reader.pages), max_pages)
            for i in range(limit):
                text = normalize_text(reader.pages[i].extract_text() or "")
                pages.append(
                    {
                        "page_number": i + 1,
                        "text_native": text or None,
                        "text_ocr": None,
                        "text_merged": text,
                        "ocr_confidence": None,
                        "layout_json": {"extractor": "pypdf", "char_count": len(text)},
                    }
                )
            return pages, "pypdf"
        except Exception:
            pass

    if pdfplumber_module is not None:
        try:
            pages = []
            with pdfplumber_module.open(pdf_path) as pdf:
                limit = limit_pages(len(pdf.pages), max_pages)
                for i in range(limit):
                    text = normalize_text(pdf.pages[i].extract_text() or "")
                    pages.append(
                        {
                            "page_number": i + 1,
                            "text_native": text or None,
                            "text_ocr": None,
                            "text_merged": text,
                            "ocr_confidence": None,
                            "layout_json": {"extractor": "pdfplumber", "char_count": len(text)},
                        }
                    )
            return pages, "pdfplumber"
        except Exception:
            pass

    raise RuntimeError(
        "No hay extractor disponible para texto. Instala al menos uno: pymupdf, pypdf o pdfplumber."
    )


def apply_page_ocr_when_empty(pdf_path, pages, max_pages, modules):
    fitz_module = modules.get("fitz")
    if fitz_module is None:
        return 0

    ocr_available, _ = resolve_ocr_availability(modules)
    if not ocr_available:
        return 0

    updated = 0
    with fitz_module.open(pdf_path) as doc:
        limit = limit_pages(len(doc), max_pages)
        for idx in range(limit):
            page_data = pages[idx]
            if normalize_text(page_data.get("text_merged", "")):
                continue

            pix = doc[idx].get_pixmap(alpha=False, matrix=fitz_module.Matrix(2, 2))
            img_bytes = pix.tobytes("png")
            text, conf = ocr_from_image_bytes(img_bytes, modules)
            if not text:
                continue

            page_data["text_ocr"] = text
            page_data["text_merged"] = text
            page_data["ocr_confidence"] = conf if conf is not None else 0.7
            page_data.setdefault("layout_json", {})["ocr_fallback"] = True
            updated += 1

    return updated


def validate_pdf_path(pdf_path):
    input_type = validate_input_path(pdf_path, allow_pdf=True, allow_image=False)
    if input_type != "pdf":
        raise ValueError(f"El archivo debe tener extension .pdf: {pdf_path}")


def validate_input_path(file_path, allow_pdf=True, allow_image=True):
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"Archivo no existe: {file_path}")
    if not os.path.isfile(file_path):
        raise ValueError(f"La ruta no es un archivo: {file_path}")

    input_type = detect_input_type_from_path(file_path)
    if input_type is None:
        raise ValueError(f"Tipo de archivo no soportado: {file_path}")
    if input_type == "pdf" and not allow_pdf:
        raise ValueError(f"Tipo de archivo no permitido para esta operacion: {file_path}")
    if input_type == "image" and not allow_image:
        raise ValueError(f"Tipo de archivo no permitido para esta operacion: {file_path}")
    return input_type


def build_text_output(pdf_path, max_pages=None, ocr_fallback=True):
    validate_pdf_path(pdf_path)
    modules = optional_imports()
    warnings = []

    pages, extractor_name = extract_pages(pdf_path, max_pages, modules)
    ocr_applied = 0
    if ocr_fallback:
        ocr_available, ocr_error = resolve_ocr_availability(modules)
        if not ocr_available:
            warnings.append(
                {
                    "code": "PAGE_OCR_NOT_AVAILABLE",
                    "message": ocr_error or "OCR no disponible en el entorno.",
                }
            )
        ocr_applied = apply_page_ocr_when_empty(pdf_path, pages, max_pages, modules)
    else:
        warnings.append(
            {
                "code": "PAGE_OCR_DISABLED",
                "message": "OCR fallback deshabilitado por configuracion.",
            }
        )

    empty_pages = [p["page_number"] for p in pages if not normalize_text(p.get("text_merged", ""))]
    if empty_pages:
        warnings.append(
            {
                "code": "EMPTY_PAGE_TEXT",
                "message": "Algunas paginas no contienen texto extraible.",
                "pages": empty_pages,
            }
        )

    if ocr_applied > 0:
        warnings.append(
            {
                "code": "PAGE_OCR_FALLBACK_APPLIED",
                "message": f"OCR fallback aplicado en {ocr_applied} pagina(s).",
            }
        )

    return {
        "doc_id": os.path.basename(pdf_path),
        "source_file": os.path.abspath(pdf_path),
        "metadata": {
            "pages": len(pages),
            "language": detect_language(pages),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "extractor": extractor_name,
            "ocr_fallback_applied": ocr_applied,
            "source_type": "pdf",
        },
        "pages": pages,
        "traceability": {
            "extraction_warnings": warnings,
            "missing_sections": [],
        },
    }


def build_text_output_from_image_bytes(image_bytes, source_name=None):
    if not image_bytes:
        raise ValueError("El archivo de imagen esta vacio.")

    modules = optional_imports()
    warnings = []

    ocr_available, ocr_error = resolve_ocr_availability(modules)
    if not ocr_available:
        warnings.append(
            {
                "code": "IMAGE_OCR_NOT_AVAILABLE",
                "message": ocr_error or "OCR no disponible en el entorno para imagenes.",
            }
        )
        text, conf = "", None
    else:
        text, conf = ocr_from_image_bytes(image_bytes, modules)

    if not normalize_text(text):
        warnings.append(
            {
                "code": "EMPTY_IMAGE_TEXT",
                "message": "No se detecto texto en la imagen.",
            }
        )

    page = {
        "page_number": 1,
        "text_native": None,
        "text_ocr": normalize_text(text) or None,
        "text_merged": normalize_text(text),
        "ocr_confidence": conf if conf is not None else (0.7 if text else None),
        "layout_json": {
            "extractor": "pytesseract-image",
            "char_count": len(normalize_text(text)),
            "source_kind": "image",
        },
    }

    return {
        "doc_id": os.path.basename(source_name) if source_name else "image-input",
        "source_file": source_name or "memory://image",
        "metadata": {
            "pages": 1,
            "language": detect_language([page]),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "extractor": "pytesseract-image",
            "ocr_fallback_applied": 1 if text else 0,
            "source_type": "image",
        },
        "pages": [page],
        "traceability": {
            "extraction_warnings": warnings,
            "missing_sections": [],
        },
    }


def build_text_output_from_image_path(image_path):
    validate_input_path(image_path, allow_pdf=False, allow_image=True)
    with open(image_path, "rb") as handle:
        image_bytes = handle.read()
    return build_text_output_from_image_bytes(image_bytes, source_name=os.path.abspath(image_path))


def build_text_output_from_bytes(pdf_bytes, filename, max_pages=None, ocr_fallback=True):
    if not pdf_bytes:
        raise ValueError("El archivo PDF esta vacio.")

    suffix = ".pdf"
    if filename:
        _, ext = os.path.splitext(filename)
        if ext and ext.lower() == ".pdf":
            suffix = ext

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as handle:
            handle.write(pdf_bytes)
            temp_path = handle.name

        output = build_text_output(temp_path, max_pages=max_pages, ocr_fallback=ocr_fallback)
        if filename:
            output["doc_id"] = filename
        return output
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)
