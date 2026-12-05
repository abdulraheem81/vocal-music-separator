import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

WORK_DIR = Path(os.getenv("WORK_DIR", "/tmp/stem_separator_jobs"))
DEMUCS_MODEL = os.getenv("DEMUCS_MODEL", "htdemucs")
MAX_CONCURRENT_JOBS = int(os.getenv("MAX_CONCURRENT_JOBS", "1"))
JOB_TTL_MINUTES = int(os.getenv("JOB_TTL_MINUTES", "60"))

PROGRESS_RE = re.compile(r"(\d{1,3})%\|")


@dataclass
class StemFile:
    key: str
    label: str
    filename: str
    path: Path
    size_bytes: int


@dataclass
class SeparationJob:
    job_id: str
    original_filename: str
    mode: str  # "2stems" or "4stems"
    output_format: str  # "mp3" or "wav"
    status: str = "queued"  # queued | processing | completed | failed
    progress: int = 0
    message: str = "Queued for processing"
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    completed_at: Optional[float] = None
    job_dir: Path = field(default_factory=Path)
    input_path: Path = field(default_factory=Path)
    stems: Dict[str, StemFile] = field(default_factory=dict)
    zip_path: Optional[Path] = None


STEM_LABELS = {
    "vocals": "Vocals",
    "no_vocals": "Music (Instrumental)",
    "drums": "Drums",
    "bass": "Bass",
    "other": "Other Instruments",
}


class SeparationManager:
    def __init__(self) -> None:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        self._jobs: Dict[str, SeparationJob] = {}
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=MAX_CONCURRENT_JOBS)
        self._start_cleanup_thread()

    def _start_cleanup_thread(self) -> None:
        def cleanup_loop() -> None:
            while True:
                time.sleep(300)
                self.cleanup_expired_jobs()

        t = threading.Thread(target=cleanup_loop, daemon=True)
        t.start()

    def cleanup_expired_jobs(self) -> None:
        cutoff = time.time() - (JOB_TTL_MINUTES * 60)
        expired_ids: List[str] = []
        with self._lock:
            for job_id, job in self._jobs.items():
                if job.status in ("completed", "failed") and job.created_at < cutoff:
                    expired_ids.append(job_id)
            for job_id in expired_ids:
                job = self._jobs.pop(job_id)
                if job.job_dir.exists():
                    shutil.rmtree(job.job_dir, ignore_errors=True)
        if expired_ids:
            logger.info("Cleaned up %d expired jobs", len(expired_ids))

    def create_job(
        self,
        original_filename: str,
        mode: str,
        output_format: str,
    ) -> SeparationJob:
        job_id = uuid.uuid4().hex[:12]
        job_dir = WORK_DIR / job_id
        job_dir.mkdir(parents=True, exist_ok=True)

        safe_name = Path(original_filename).name or "audio"
        input_path = job_dir / f"input_{safe_name}"

        job = SeparationJob(
            job_id=job_id,
            original_filename=safe_name,
            mode=mode,
            output_format=output_format,
            job_dir=job_dir,
            input_path=input_path,
        )
        with self._lock:
            self._jobs[job_id] = job
        return job

    def submit_job(self, job_id: str) -> None:
        self._executor.submit(self._run_job, job_id)

    def get_job(self, job_id: str) -> Optional[SeparationJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def _update_job(
        self,
        job_id: str,
        *,
        status: Optional[str] = None,
        progress: Optional[int] = None,
        message: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            if status is not None:
                job.status = status
            if progress is not None:
                job.progress = progress
            if message is not None:
                job.message = message
            if error is not None:
                job.error = error

    def _run_job(self, job_id: str) -> None:
        job = self.get_job(job_id)
        if not job:
            return

        self._update_job(
            job_id,
            status="processing",
            progress=5,
            message="Loading separation model...",
        )

        out_dir = job.job_dir / "separated"
        out_dir.mkdir(parents=True, exist_ok=True)

        source_path = job.input_path
        if source_path.suffix.lower() == ".mp4":
            self._update_job(
                job_id,
                status="processing",
                progress=3,
                message="Extracting audio from MP4...",
            )
            extracted_wav = job.job_dir / f"{source_path.stem}_extracted.wav"
            extract_proc = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(source_path),
                    "-vn",
                    "-acodec",
                    "pcm_s16le",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                    str(extracted_wav),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if extract_proc.returncode != 0 or not extracted_wav.exists():
                self._update_job(
                    job_id,
                    status="failed",
                    progress=0,
                    message="Failed to extract audio from MP4",
                    error=extract_proc.stderr.strip() or "ffmpeg could not extract audio from MP4.",
                )
                return
            source_path = extracted_wav

        cmd = [
            sys.executable,
            "-m",
            "demucs.separate",
            "-n",
            DEMUCS_MODEL,
            "-o",
            str(out_dir),
        ]

        if job.mode == "2stems":
            cmd.append("--two-stems=vocals")

        if job.output_format == "mp3":
            cmd.extend(["--mp3", "--mp3-bitrate=320"])

        cmd.append(str(source_path))

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )

            output_lines: List[str] = []
            if proc.stdout:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if line:
                        output_lines.append(line)
                    match = PROGRESS_RE.search(line)
                    if match:
                        pct = min(95, max(10, int(match.group(1))))
                        self._update_job(
                            job_id,
                            progress=pct,
                            message=f"Separating audio stems ({pct}%)...",
                        )

            return_code = proc.wait()
            if return_code != 0:
                tail = "\n".join(output_lines[-10:])
                raise RuntimeError(f"Demucs exited with code {return_code}: {tail}")

            model_dir = out_dir / DEMUCS_MODEL
            track_dirs = [p for p in model_dir.iterdir() if p.is_dir()] if model_dir.exists() else []
            if not track_dirs:
                raise RuntimeError("Separated output directory was not created.")

            stem_dir = track_dirs[0]
            ext = "mp3" if job.output_format == "mp3" else "wav"

            stems: Dict[str, StemFile] = {}
            for stem_path in sorted(stem_dir.glob(f"*.{ext}")):
                key = stem_path.stem
                label = STEM_LABELS.get(key, key.replace("_", " ").title())
                stems[key] = StemFile(
                    key=key,
                    label=label,
                    filename=stem_path.name,
                    path=stem_path,
                    size_bytes=stem_path.stat().st_size,
                )

            if not stems:
                raise RuntimeError("No separated stem files were generated.")

            base_name = Path(job.original_filename).stem
            zip_path = job.job_dir / f"{base_name}_stems.zip"
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for stem in stems.values():
                    zf.write(stem.path, arcname=f"{base_name}_{stem.key}.{ext}")

            with self._lock:
                job.stems = stems
                job.zip_path = zip_path
                job.status = "completed"
                job.progress = 100
                job.message = "Separation complete"
                job.completed_at = time.time()

        except Exception as exc:
            logger.exception("Separation job %s failed", job_id)
            self._update_job(
                job_id,
                status="failed",
                progress=0,
                message="Separation failed",
                error=str(exc),
            )
