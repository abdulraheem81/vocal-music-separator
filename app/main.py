import logging
import os
import shutil
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.separator import DEMUCS_MODEL, SeparationManager

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "100"))
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
ALLOWED_EXTENSIONS = {
    ".mp3",
    ".wav",
    ".flac",
    ".ogg",
    ".m4a",
    ".aac",
    ".wma",
    ".opus",
    ".webm",
    ".mp4",
}

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(
    title="Vocal & Music Separator",
    description="Separate vocals and instrumental music from a single audio file using Demucs.",
    version="1.0.0",
)

manager = SeparationManager()

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "model": DEMUCS_MODEL}


@app.get("/", response_class=HTMLResponse)
def index() -> FileResponse:
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="UI not found")
    return FileResponse(index_file)


@app.post("/api/separate")
async def create_separation_job(
    file: UploadFile = File(...),
    mode: str = Form("2stems"),
    output_format: str = Form("mp3"),
) -> dict:
    if mode not in ("2stems", "4stems"):
        raise HTTPException(status_code=400, detail="Invalid mode. Use '2stems' or '4stems'.")
    if output_format not in ("mp3", "wav"):
        raise HTTPException(status_code=400, detail="Invalid output_format. Use 'mp3' or 'wav'.")

    filename = file.filename or "audio.mp3"
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file format '{ext}'. Supported: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
        )

    job = manager.create_job(
        original_filename=filename,
        mode=mode,
        output_format=output_format,
    )

    total_bytes = 0
    chunk_size = 1024 * 1024  # 1 MB
    try:
        with open(job.input_path, "wb") as out_f:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File exceeds maximum allowed size of {MAX_UPLOAD_MB} MB.",
                    )
                out_f.write(chunk)
    except HTTPException:
        if job.job_dir.exists():
            shutil.rmtree(job.job_dir, ignore_errors=True)
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save upload: {exc}") from exc
    finally:
        await file.close()

    if total_bytes == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    manager.submit_job(job.job_id)

    return {
        "job_id": job.job_id,
        "status": job.status,
        "filename": job.original_filename,
        "mode": job.mode,
        "output_format": job.output_format,
    }


@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: str) -> dict:
    job = manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or expired.")

    stems_payload = []
    preferred_order = ["vocals", "no_vocals", "drums", "bass", "other"]
    ordered_keys = [k for k in preferred_order if k in job.stems] + [
        k for k in job.stems if k not in preferred_order
    ]

    for key in ordered_keys:
        stem = job.stems[key]
        stems_payload.append(
            {
                "key": stem.key,
                "label": stem.label,
                "filename": stem.filename,
                "size_bytes": stem.size_bytes,
                "url": f"/api/jobs/{job.job_id}/stems/{stem.key}",
            }
        )

    return {
        "job_id": job.job_id,
        "original_filename": job.original_filename,
        "mode": job.mode,
        "output_format": job.output_format,
        "status": job.status,
        "progress": job.progress,
        "message": job.message,
        "error": job.error,
        "stems": stems_payload,
        "zip_url": f"/api/jobs/{job.job_id}/zip" if job.zip_path and job.zip_path.exists() else None,
    }


@app.get("/api/jobs/{job_id}/stems/{stem_key}")
def get_stem_file(job_id: str, stem_key: str, download: bool = False) -> FileResponse:
    job = manager.get_job(job_id)
    if not job or job.status != "completed":
        raise HTTPException(status_code=404, detail="Stem not available.")

    stem = job.stems.get(stem_key)
    if not stem or not stem.path.exists():
        raise HTTPException(status_code=404, detail="Stem file not found.")

    base_name = Path(job.original_filename).stem
    ext = stem.path.suffix.lstrip(".")
    download_name = f"{base_name}_{stem.key}.{ext}"
    media_type = "audio/mpeg" if ext == "mp3" else "audio/wav"

    headers = {}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{download_name}"'

    return FileResponse(
        path=stem.path,
        media_type=media_type,
        headers=headers,
    )


@app.get("/api/jobs/{job_id}/zip")
def download_zip(job_id: str) -> FileResponse:
    job = manager.get_job(job_id)
    if not job or job.status != "completed" or not job.zip_path or not job.zip_path.exists():
        raise HTTPException(status_code=404, detail="ZIP archive not available.")

    return FileResponse(
        path=job.zip_path,
        media_type="application/zip",
        filename=job.zip_path.name,
    )
