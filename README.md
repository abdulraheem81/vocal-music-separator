# StemSplit — Vocal & Music Separator (Coolify Ready)

A self-hosted web application that separates **vocals** and **instrumental music** (or 4 stems: vocals, drums, bass, other) from a single audio file using Meta's **Demucs (`htdemucs`)** model, packaged for one-click deployment on **Coolify**.

## Features

- **2-Stem Separation**: Isolate **Vocals** and **Music (Instrumental)** from any song or recording.
- **4-Stem Separation**: Optionally split into **Vocals**, **Drums**, **Bass**, and **Other**.
- **MP3 (320 kbps) or Lossless WAV** output.
- **Background Job Queue & Progress Polling**: Prevents HTTP timeouts behind Coolify's Traefik reverse proxy.
- **Built-in Audio Preview & ZIP Download**: Listen to each stem in the browser or download individually / as a ZIP archive.
- **Auto Cleanup**: Temporary job files are automatically deleted after `JOB_TTL_MINUTES` (default 60 minutes).

## Deploying to Coolify (VPS)

### Option 1: Git Repository + Dockerfile (Recommended)

1. Push this project to a GitHub, GitLab, or Gitea repository.
2. In **Coolify**, click **+ New Resource** → **Application** → select your repository.
3. Set **Build Pack** to **Dockerfile**.
4. Under **Network / Ports**:
   - **Ports Exposes**: `8000`
5. Under **Health Check**:
   - **Path**: `/health`
   - **Port**: `8000`
6. Click **Deploy**.

### Option 2: Docker Compose

1. In **Coolify**, choose **Docker Compose** as the build pack (or paste `docker-compose.yml`).
2. Set your domain under the `stem-separator` service (port `8000`).
3. Click **Deploy**.

### VPS Resource Recommendations

- **RAM**: At least **4 GB RAM** (2 GB minimum with swap enabled; `htdemucs` uses ~1.5–2.5 GB RAM during separation).
- **CPU**: 2+ vCPUs recommended. Keep `MAX_CONCURRENT_JOBS=1` on smaller VPS instances so concurrent uploads queue safely without running out of memory.
- **Reverse Proxy Upload Limit**: If you upload large audio files (>10–20 MB), ensure your Coolify/Traefik or Cloudflare proxy allows the upload size.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `PORT` | `8000` | HTTP server port |
| `DEMUCS_MODEL` | `htdemucs` | Demucs model name (`htdemucs`, `htdemucs_ft`, `mdx_extra`) |
| `DEMUCS_SEGMENT` | `7` | Demucs segment size in seconds (up to `7` for `htdemucs`; larger improves accuracy & speed) |
| `DEMUCS_CHUNK_SECONDS` | `300` | Split audio longer than this (seconds) into sequential chunks (`0` to disable) |
| `DEMUCS_OVERLAP` | `0.2` | Segment overlap ratio (higher improves boundary smoothness; lower is faster) |
| `MAX_UPLOAD_MB` | `100` | Maximum upload file size in MB |
| `MAX_CONCURRENT_JOBS` | `1` | Number of simultaneous separation jobs |
| `JOB_TTL_MINUTES` | `60` | Minutes before completed/failed job files are deleted |
| `WORK_DIR` | `/var/tmp/stem_separator_jobs` | Temporary directory for uploads and stems |

## Local Development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Then open `http://localhost:8000`. Note: `ffmpeg` must be installed on your system for MP3/M4A/AAC support.
