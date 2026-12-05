FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    WORK_DIR=/tmp/stem_separator_jobs \
    DEMUCS_MODEL=htdemucs \
    MAX_UPLOAD_MB=100 \
    MAX_CONCURRENT_JOBS=1 \
    JOB_TTL_MINUTES=60

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libsndfile1 \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install CPU-only PyTorch first to keep the VPS image compact
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu \
    torch torchaudio

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Pre-cache the default htdemucs model weights during image build
RUN python -c "import demucs.pretrained; demucs.pretrained.get_model('htdemucs')"

COPY app ./app

RUN mkdir -p /tmp/stem_separator_jobs

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -f http://localhost:${PORT}/health || exit 1

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
