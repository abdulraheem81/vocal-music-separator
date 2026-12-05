FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    WORK_DIR=/var/tmp/stem_separator_jobs \
    DEMUCS_MODEL=htdemucs \
    DEMUCS_SEGMENT=4 \
    DEMUCS_CHUNK_SECONDS=90 \
    DEMUCS_OVERLAP=0.1 \
    MAX_UPLOAD_MB=100 \
    MAX_CONCURRENT_JOBS=1 \
    JOB_TTL_MINUTES=60 \
    MALLOC_ARENA_MAX=2 \
    OMP_NUM_THREADS=2 \
    MKL_NUM_THREADS=2

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libsndfile1 \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install CPU-only PyTorch 2.5.1 (compatible with demucs 4.0.1) to keep the VPS image compact
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
    torch==2.5.1 torchaudio==2.5.1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Verify demucs imports cleanly without failing build on external model download
RUN python -c "import demucs.separate"

COPY app ./app

RUN mkdir -p /var/tmp/stem_separator_jobs

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -f http://localhost:${PORT}/health || exit 1

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
