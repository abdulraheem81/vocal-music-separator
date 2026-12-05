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

WORK_DIR = Path(os.getenv("WORK_DIR", "/var/tmp/stem_separator_jobs"))
DEMUCS_MODEL = os.getenv("DEMUCS_MODEL", "htdemucs")
DEMUCS_SEGMENT = os.getenv("DEMUCS_SEGMENT", "7").strip()
DEMUCS_CHUNK_SECONDS = int(os.getenv("DEMUCS_CHUNK_SECONDS", "300"))
DEMUCS_OVERLAP = os.getenv("DEMUCS_OVERLAP", "0.2").strip()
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

    def _get_audio_duration(self, input_path: Path) -> Optional[float]:
        """Return audio duration in seconds using ffprobe, or None if unavailable."""
        try:
            result = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(input_path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if result.returncode == 0 and result.stdout.strip():
                return float(result.stdout.strip())
        except Exception:
            logger.debug("ffprobe duration check failed for %s", input_path, exc_info=True)
        return None

    def _split_audio_chunks(
        self, input_path: Path, chunks_dir: Path, chunk_seconds: int
    ) -> List[Path]:
        """Split a long audio file into fixed-duration WAV chunks for bounded RAM usage."""
        chunks_dir.mkdir(parents=True, exist_ok=True)
        pattern = str(chunks_dir / "chunk_%03d.wav")
        result = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(input_path),
                "-f",
                "segment",
                "-segment_time",
                str(chunk_seconds),
                "-c:a",
                "pcm_s16le",
                pattern,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        chunks = sorted(chunks_dir.glob("chunk_*.wav"))
        if result.returncode != 0 or not chunks:
            tail = "\n".join((result.stdout or "").strip().splitlines()[-10:])
            raise RuntimeError(f"Failed to split audio into chunks: {tail}")
        return chunks

    def _run_demucs_once(
        self,
        job_id: str,
        input_path: Path,
        out_dir: Path,
        mode: str,
        output_format: str,
        progress_start: int = 10,
        progress_end: int = 95,
        status_prefix: str = "Separating audio stems",
    ) -> Path:
        """Run demucs.separate on a single audio file and return its stem directory."""
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            sys.executable,
            "-m",
            "demucs.separate",
            "-n",
            DEMUCS_MODEL,
            "-j",
            "1",
            "--shifts",
            "0",
            "-o",
            str(out_dir),
        ]

        if DEMUCS_OVERLAP:
            cmd.extend(["--overlap", DEMUCS_OVERLAP])

        if DEMUCS_SEGMENT:
            cmd.extend(["--segment", DEMUCS_SEGMENT])

        if mode == "2stems":
            cmd.append("--two-stems=vocals")

        if output_format == "mp3":
            cmd.extend(["--mp3", "--mp3-bitrate=320"])

        cmd.append(str(input_path))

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
                    raw_pct = int(match.group(1))
                    scaled = progress_start + int(
                        (progress_end - progress_start) * (raw_pct / 100.0)
                    )
                    pct = min(progress_end, max(progress_start, scaled))
                    self._update_job(
                        job_id,
                        progress=pct,
                        message=f"{status_prefix} ({pct}%)...",
                    )

        return_code = proc.wait()
        if return_code != 0:
            tail = "\n".join(output_lines[-10:])
            raise RuntimeError(f"Demucs exited with code {return_code}: {tail}")

        model_dir = out_dir / DEMUCS_MODEL
        track_dirs = (
            [p for p in model_dir.iterdir() if p.is_dir()] if model_dir.exists() else []
        )
        if not track_dirs:
            raise RuntimeError("Separated output directory was not created.")
        return track_dirs[0]

    def _concat_stems(
        self,
        chunk_stem_dirs: List[Path],
        final_dir: Path,
        output_format: str,
    ) -> None:
        """Concatenate per-chunk WAV stems into final MP3 or WAV files."""
        final_dir.mkdir(parents=True, exist_ok=True)
        first_wavs = sorted(chunk_stem_dirs[0].glob("*.wav"))
        if not first_wavs:
            raise RuntimeError("No separated stem chunks were generated.")

        ext = "mp3" if output_format == "mp3" else "wav"
        for stem_file in first_wavs:
            stem_name = stem_file.stem
            list_file = final_dir / f"{stem_name}_concat.txt"
            with open(list_file, "w", encoding="utf-8") as f:
                for d in chunk_stem_dirs:
                    part = d / f"{stem_name}.wav"
                    escaped = str(part).replace("'", "'\\''")
                    f.write(f"file '{escaped}'\n")

            out_file = final_dir / f"{stem_name}.{ext}"
            cmd = [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
            ]
            if ext == "mp3":
                cmd.extend(["-c:a", "libmp3lame", "-b:a", "320k"])
            else:
                cmd.extend(["-c:a", "copy"])
            cmd.append(str(out_file))

            result = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            list_file.unlink(missing_ok=True)
            if result.returncode != 0 or not out_file.exists():
                tail = "\n".join((result.stdout or "").strip().splitlines()[-10:])
                raise RuntimeError(f"Failed to concatenate stem '{stem_name}': {tail}")

    def _run_job(self, job_id: str) -> None:
        job = self.get_job(job_id)
        if not job:
            return

        extracted_wav: Optional[Path] = None
        chunks_dir: Optional[Path] = None
        try:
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
                    raise RuntimeError(
                        extract_proc.stderr.strip() or "ffmpeg could not extract audio from MP4."
                    )
                source_path = extracted_wav
                # Original MP4 is no longer needed once audio is extracted
                job.input_path.unlink(missing_ok=True)

            self._update_job(
                job_id,
                status="processing",
                progress=5,
                message="Loading separation model...",
            )

            out_dir = job.job_dir / "separated"
            duration = self._get_audio_duration(source_path)

            if (
                DEMUCS_CHUNK_SECONDS > 0
                and duration is not None
                and duration > DEMUCS_CHUNK_SECONDS
            ):
                self._update_job(
                    job_id,
                    progress=7,
                    message="Splitting long audio into memory-safe chunks...",
                )
                chunks_dir = job.job_dir / "chunks"
                chunks = self._split_audio_chunks(
                    source_path, chunks_dir, DEMUCS_CHUNK_SECONDS
                )
                if extracted_wav and extracted_wav.exists():
                    extracted_wav.unlink(missing_ok=True)

                chunk_stem_dirs: List[Path] = []
                total_chunks = len(chunks)
                for idx, chunk_path in enumerate(chunks):
                    p_start = 10 + int(80 * (idx / total_chunks))
                    p_end = 10 + int(80 * ((idx + 1) / total_chunks))
                    chunk_out = out_dir / f"chunk_{idx:03d}"
                    stem_subdir = self._run_demucs_once(
                        job_id=job_id,
                        input_path=chunk_path,
                        out_dir=chunk_out,
                        mode=job.mode,
                        output_format="wav",
                        progress_start=p_start,
                        progress_end=p_end,
                        status_prefix=f"Separating chunk {idx + 1}/{total_chunks}",
                    )
                    chunk_stem_dirs.append(stem_subdir)
                    chunk_path.unlink(missing_ok=True)

                self._update_job(
                    job_id,
                    progress=92,
                    message="Merging separated chunks...",
                )
                stem_dir = out_dir / "merged"
                self._concat_stems(chunk_stem_dirs, stem_dir, job.output_format)
                for idx in range(total_chunks):
                    shutil.rmtree(out_dir / f"chunk_{idx:03d}", ignore_errors=True)
            else:
                stem_dir = self._run_demucs_once(
                    job_id=job_id,
                    input_path=source_path,
                    out_dir=out_dir,
                    mode=job.mode,
                    output_format=job.output_format,
                )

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
        finally:
            if extracted_wav and extracted_wav.exists():
                extracted_wav.unlink(missing_ok=True)
            if chunks_dir and chunks_dir.exists():
                shutil.rmtree(chunks_dir, ignore_errors=True)
