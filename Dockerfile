FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    EXTRACT_API_HOST=0.0.0.0 \
    EXTRACT_API_PORT=8000 \
    EXTRACT_API_AUTH_ENABLED=true \
    EXTRACT_API_AUTH_PROTECT_HEALTH=false \
    EXTRACT_API_BEARER_TOKEN=replace_with_strong_token \
    EXTRACT_STORAGE_BASE_DIR=runtime \
    EXTRACT_UPLOADS_SUBDIR=uploads \
    EXTRACT_ASSETS_SUBDIR=assets \
    EXTRACT_RESULTS_SUBDIR=results \
    EXTRACT_KEEP_UPLOADS=true \
    EXTRACT_SAVE_RESULT_JSON=true \
    EXTRACT_UNIFIED_MARKDOWN_ENABLED=true \
    EXTRACT_CACHE_BY_HASH_ENABLED=true \
    EXTRACT_RETENTION_ENABLED=true \
    EXTRACT_RETENTION_DAYS=7 \
    EXTRACT_CLEANUP_ON_REQUEST=true \
    EXTRACT_MONGODB_ENABLED=false \
    EXTRACT_MONGODB_URI=mongodb://localhost:27017 \
    EXTRACT_MONGODB_DATABASE=qa_pipeline_db \
    EXTRACT_MONGODB_COLLECTION=extract_results \
    EXTRACT_MONGODB_TIMEOUT_MS=5000 \
    EXTRACT_GEMINI_ENABLED=true \
    EXTRACT_GEMINI_API_KEY=replace_with_real_gemini_key \
    EXTRACT_GEMINI_MODEL=gemini-2.0-flash \
    EXTRACT_GEMINI_BASE_URL=https://generativelanguage.googleapis.com/v1beta \
    EXTRACT_GEMINI_TEMPERATURE=0.0 \
    EXTRACT_GEMINI_REQUEST_TIMEOUT_MS=120000 \
    EXTRACT_GEMINI_MAX_OUTPUT_TOKENS=8192 \
    EXTRACT_GEMINI_IMAGE_PROMPT="Extrae todo el texto visible de la imagen y devuelvelo en texto plano, respetando lineas y orden de lectura."

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-spa \
    tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-api.txt /app/requirements-api.txt
RUN pip install -r /app/requirements-api.txt

COPY text_api.py text_extractor.py worker.py __init__.py /app/

EXPOSE 8000

CMD ["sh", "-c", "uvicorn text_api:app --host ${EXTRACT_API_HOST:-0.0.0.0} --port ${EXTRACT_API_PORT:-8000}"]
