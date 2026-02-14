#!/usr/bin/env python3

import argparse
import hashlib
import io
import json
import os
import re
import sys
from datetime import datetime, timezone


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
        "camelot": None,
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
        import camelot as camelot_module  # type: ignore

        modules["camelot"] = camelot_module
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


def build_sections(pages):
    sections = []
    section_idx = 1

    for page in pages:
        content = normalize_text(page.get("text_merged", ""))
        if not content:
            continue

        lines = [line.strip() for line in content.split("\n") if line.strip()]
        title = lines[0][:180] if lines else f"Page {page['page_number']}"

        sections.append(
            {
                "id": f"S-{section_idx:03d}",
                "title": title,
                "page_from": page["page_number"],
                "page_to": page["page_number"],
                "text": content,
                "md": f"## {title}\n\n{content}",
                "confidence": 0.96 if page.get("text_native") else 0.78,
            }
        )
        section_idx += 1

    return sections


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


def classify_asset(ocr_text, width, height):
    text = (ocr_text or "").lower()
    diagram_terms = [
        "inicio",
        "fin",
        "proceso",
        "decision",
        "flujo",
        "workflow",
        "start",
        "end",
        "actor",
        "gateway",
    ]

    if any(term in text for term in diagram_terms):
        if "flujo" in text or "workflow" in text or "decision" in text:
            return "flowchart", 0.9
        return "diagram", 0.82

    if text and len(text) > 20:
        return "diagram", 0.65

    if width >= 1200 and height >= 700:
        return "image", 0.6

    return "other", 0.5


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
        except Exception as exc:
            print(f"WARN: PyMuPDF fallo en texto: {exc}", file=sys.stderr)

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
        except Exception as exc:
            print(f"WARN: pypdf fallo en texto: {exc}", file=sys.stderr)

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
        except Exception as exc:
            print(f"WARN: pdfplumber fallo en texto: {exc}", file=sys.stderr)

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


def clean_table_cell(value):
    if value is None:
        return ""
    return normalize_text(str(value))


def normalize_table_rows(raw_rows):
    rows = []
    for row in raw_rows:
        if not isinstance(row, (list, tuple)):
            continue
        cleaned = [clean_table_cell(cell) for cell in row]
        if not any(cleaned):
            continue
        rows.append(cleaned)
    return rows


def table_record(table_id, page_number, title, header, rows, confidence, source):
    return {
        "id": table_id,
        "page": page_number,
        "title": title,
        "columns": header,
        "rows": rows,
        "confidence": confidence,
        "source_engine": source,
    }


def extract_tables_with_camelot(pdf_path, max_pages, modules):
    camelot_module = modules.get("camelot")
    if camelot_module is None:
        return [], [
            {
                "code": "TABLE_CAMLOT_NOT_AVAILABLE",
                "message": "camelot no esta disponible en el entorno.",
            }
        ]

    total_tables = []
    warnings = []

    page_spec = "1-end"
    if max_pages and max_pages > 0:
        page_spec = f"1-{max_pages}"

    best_tables = []

    for flavor in ("lattice", "stream"):
        try:
            parsed = camelot_module.read_pdf(pdf_path, pages=page_spec, flavor=flavor)
            extracted = []
            for idx, item in enumerate(parsed, start=1):
                try:
                    raw_rows = item.df.values.tolist()
                except Exception:
                    continue

                rows = normalize_table_rows(raw_rows)
                if len(rows) < 2:
                    continue

                header = rows[0]
                body = rows[1:]
                if len(header) < 2:
                    continue

                page_number = int(getattr(item, "page", 1))
                parsing_report = getattr(item, "parsing_report", {}) or {}
                accuracy = parsing_report.get("accuracy")
                confidence = round(float(accuracy) / 100.0, 4) if accuracy is not None else 0.72

                extracted.append(
                    table_record(
                        table_id=f"T-{idx:03d}",
                        page_number=page_number,
                        title=f"Table page {page_number}",
                        header=header,
                        rows=body,
                        confidence=confidence,
                        source=f"camelot-{flavor}",
                    )
                )

            if len(extracted) > len(best_tables):
                best_tables = extracted
        except Exception as exc:
            warnings.append(
                {
                    "code": "TABLE_CAMLOT_FAILED",
                    "message": f"camelot ({flavor}) fallo: {exc}",
                }
            )

    total_tables.extend(best_tables)
    return total_tables, warnings


def extract_tables_with_pdfplumber(pdf_path, max_pages, modules):
    pdfplumber_module = modules.get("pdfplumber")
    if pdfplumber_module is None:
        return [], [
            {
                "code": "TABLE_PDFPLUMBER_NOT_AVAILABLE",
                "message": "pdfplumber no esta disponible para fallback de tablas.",
            }
        ]

    tables = []
    warnings = []
    table_counter = 1

    try:
        with pdfplumber_module.open(pdf_path) as pdf:
            limit = limit_pages(len(pdf.pages), max_pages)
            for i in range(limit):
                page = pdf.pages[i]
                raw_tables = page.extract_tables() or []
                for raw_table in raw_tables:
                    rows = normalize_table_rows(raw_table)
                    if len(rows) < 2:
                        continue

                    header = rows[0]
                    body = rows[1:]
                    if len(header) < 2:
                        continue

                    tables.append(
                        table_record(
                            table_id=f"T-{table_counter:03d}",
                            page_number=i + 1,
                            title=f"Table page {i + 1}",
                            header=header,
                            rows=body,
                            confidence=0.66,
                            source="pdfplumber",
                        )
                    )
                    table_counter += 1
    except Exception as exc:
        warnings.append(
            {
                "code": "TABLE_PDFPLUMBER_FAILED",
                "message": f"pdfplumber fallo en tablas: {exc}",
            }
        )

    return tables, warnings


def deduplicate_tables(tables):
    unique = []
    seen = set()

    for table in tables:
        header = table.get("columns") or []
        rows = table.get("rows") or []
        signature_payload = {
            "page": table.get("page"),
            "header": header,
            "rows": rows[:10],
        }
        signature = hashlib.sha1(
            json.dumps(signature_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

        if signature in seen:
            continue

        seen.add(signature)
        unique.append(table)

    for idx, table in enumerate(unique, start=1):
        table["id"] = f"T-{idx:03d}"

    return unique


def extract_tables(pdf_path, max_pages, modules):
    camelot_tables, camelot_warnings = extract_tables_with_camelot(pdf_path, max_pages, modules)

    if camelot_tables:
        return deduplicate_tables(camelot_tables), camelot_warnings

    plumber_tables, plumber_warnings = extract_tables_with_pdfplumber(pdf_path, max_pages, modules)
    return deduplicate_tables(plumber_tables), camelot_warnings + plumber_warnings


def extract_images(pdf_path, max_pages, modules, assets_base_dir):
    fitz_module = modules.get("fitz")
    if fitz_module is None:
        return [], [
            {
                "code": "ASSET_FITZ_NOT_AVAILABLE",
                "message": "PyMuPDF no esta disponible para extraer imagenes embebidas.",
            }
        ]

    run_tag = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    doc_stem = os.path.splitext(os.path.basename(pdf_path))[0]
    asset_folder_name = f"{doc_stem}-{run_tag}"
    absolute_asset_dir = os.path.join(assets_base_dir, asset_folder_name)
    os.makedirs(absolute_asset_dir, exist_ok=True)

    images = []
    warnings = []
    image_counter = 1
    ocr_available, ocr_error = resolve_ocr_availability(modules)
    if not ocr_available:
        warnings.append(
            {
                "code": "ASSET_OCR_NOT_AVAILABLE",
                "message": ocr_error or "OCR no disponible para imagenes.",
            }
        )

    try:
        with fitz_module.open(pdf_path) as doc:
            limit = limit_pages(len(doc), max_pages)
            for page_idx in range(limit):
                page = doc[page_idx]
                image_refs = page.get_images(full=True) or []
                seen_xrefs = set()

                for ref_idx, image_ref in enumerate(image_refs, start=1):
                    xref = image_ref[0]
                    if xref in seen_xrefs:
                        continue
                    seen_xrefs.add(xref)

                    try:
                        extracted = doc.extract_image(xref)
                        image_bytes = extracted.get("image")
                        if not image_bytes:
                            continue

                        ext = extracted.get("ext", "png").lower()
                        filename = f"p{page_idx + 1:03d}_img{ref_idx:03d}.{ext}"
                        abs_path = os.path.join(absolute_asset_dir, filename)
                        with open(abs_path, "wb") as handle:
                            handle.write(image_bytes)

                        if ocr_available:
                            ocr_text, ocr_conf = ocr_from_image_bytes(image_bytes, modules)
                        else:
                            ocr_text, ocr_conf = "", None

                        width = int(extracted.get("width") or 0)
                        height = int(extracted.get("height") or 0)
                        classification, class_conf = classify_asset(ocr_text, width, height)

                        rel_path = os.path.relpath(abs_path, start=os.getcwd()).replace("\\", "/")

                        images.append(
                            {
                                "id": f"IMG-{image_counter:03d}",
                                "page": page_idx + 1,
                                "file": rel_path,
                                "ocr_text": ocr_text or None,
                                "classification": classification,
                                "classification_confidence": class_conf,
                                "ocr_confidence": ocr_conf,
                            }
                        )
                        image_counter += 1
                    except Exception as exc:
                        warnings.append(
                            {
                                "code": "ASSET_EXTRACTION_FAILED",
                                "message": f"Fallo extrayendo imagen en pagina {page_idx + 1}: {exc}",
                            }
                        )
    except Exception as exc:
        warnings.append(
            {
                "code": "ASSET_FITZ_OPEN_FAILED",
                "message": f"No se pudo abrir PDF para imagenes: {exc}",
            }
        )

    return images, warnings


def build_output(pdf_path, max_pages, assets_dir):
    modules = optional_imports()
    warnings = []

    pages, extractor_name = extract_pages(pdf_path, max_pages, modules)
    ocr_applied = apply_page_ocr_when_empty(pdf_path, pages, max_pages, modules)

    empty_pages = [p["page_number"] for p in pages if not normalize_text(p.get("text_merged", ""))]
    if empty_pages:
        warnings.append(
            {
                "code": "EMPTY_PAGE_TEXT",
                "message": "Algunas paginas no contienen texto extraible incluso con OCR fallback.",
                "pages": empty_pages,
            }
        )

    if ocr_applied > 0:
        warnings.append(
            {
                "code": "PAGE_OCR_FALLBACK_APPLIED",
                "message": f"OCR fallback aplicado en {ocr_applied} pagina(s) sin texto nativo.",
            }
        )

    sections = build_sections(pages)

    tables, table_warnings = extract_tables(pdf_path, max_pages, modules)
    warnings.extend(table_warnings)

    images, image_warnings = extract_images(pdf_path, max_pages, modules, assets_dir)
    warnings.extend(image_warnings)

    missing = [] if sections else ["NO_SECTIONS_DETECTED"]
    if not tables:
        missing.append("NO_TABLES_DETECTED")
    if not images:
        missing.append("NO_IMAGES_DETECTED")

    return {
        "doc_id": os.path.basename(pdf_path),
        "source_file": pdf_path,
        "metadata": {
            "pages": len(pages),
            "language": detect_language(pages),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "extractor": extractor_name,
            "tables_detected": len(tables),
            "images_detected": len(images),
        },
        "pages": pages,
        "sections": sections,
        "tables": tables,
        "images": images,
        "traceability": {
            "extraction_warnings": warnings,
            "missing_sections": missing,
        },
    }


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Extract text/pages/tables/assets from PDF")
    parser.add_argument("--pdf", required=True, help="Path to input PDF")
    parser.add_argument("--max-pages", type=int, default=0, help="Optional max pages to process")
    parser.add_argument(
        "--assets-dir",
        default="assets",
        help="Directory where extracted assets are written (default: assets)",
    )
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    pdf_path = os.path.abspath(args.pdf)

    if not os.path.exists(pdf_path):
        print(f"ERROR: PDF no existe: {pdf_path}", file=sys.stderr)
        return 2

    if not os.path.isfile(pdf_path):
        print(f"ERROR: Ruta no es un archivo: {pdf_path}", file=sys.stderr)
        return 2

    if not pdf_path.lower().endswith(".pdf"):
        print(f"ERROR: El archivo no tiene extension .pdf: {pdf_path}", file=sys.stderr)
        return 2

    max_pages = args.max_pages if args.max_pages > 0 else None
    assets_dir = os.path.abspath(args.assets_dir)

    try:
        result = build_output(pdf_path, max_pages, assets_dir)
    except Exception as exc:
        print(f"ERROR: Fallo en extraccion: {exc}", file=sys.stderr)
        return 1

    json.dump(result, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
