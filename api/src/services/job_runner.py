"""Long-form synthesis jobs ("make a book").

Queued via POST /v1/audio/jobs, run serially on a single lock: the GPU
serves one job at a time while /audio/speech stays responsive between
parts. Each part is one generate_audio call (smart_split handles
internal chunking) -> one output file under JOBS_DIR/<id>/. Rows and
files are swept past JOB_TTL_HOURS.
"""

import asyncio
import json
import re
import sqlite3
import time
import uuid
import zipfile
from pathlib import Path

from loguru import logger

from ..core.config import settings
from .streaming_audio_writer import StreamingAudioWriter

_job_lock = asyncio.Lock()


def _db() -> sqlite3.Connection:
    path = Path(settings.usage_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS jobs ("
        "id TEXT PRIMARY KEY, principal TEXT, status TEXT, error TEXT, "
        "voice TEXT, speed REAL, format TEXT, chars INTEGER, "
        "parts_total INTEGER, parts_done INTEGER, "
        "created_at REAL, finished_at REAL)"
    )
    return conn


def _job_dir(job_id: str) -> Path:
    return Path(settings.jobs_dir) / job_id


def _slug(title: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", title.strip().lower()).strip("-")
    return s[:48]


def create_job(principal: str, voice: str, speed: float, fmt: str, parts: list) -> str:
    job_id = uuid.uuid4().hex
    chars = sum(len(p["text"]) for p in parts)
    with _db() as conn:
        conn.execute(
            "INSERT INTO jobs (id, principal, status, voice, speed, format, chars,"
            " parts_total, parts_done, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                job_id,
                principal,
                "queued",
                voice,
                speed,
                fmt,
                chars,
                len(parts),
                0,
                time.time(),
            ),
        )
    _job_dir(job_id).mkdir(parents=True, exist_ok=True)
    (_job_dir(job_id) / "manifest.json").write_text(json.dumps(parts))
    return job_id


def get_job(job_id: str) -> dict | None:
    with _db() as conn:
        row = conn.execute(
            "SELECT id, principal, status, error, voice, speed, format, chars,"
            " parts_total, parts_done, created_at, finished_at FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
    if not row:
        return None
    job = dict(
        zip(
            (
                "id",
                "principal",
                "status",
                "error",
                "voice",
                "speed",
                "format",
                "chars",
                "parts_total",
                "parts_done",
                "created_at",
                "finished_at",
            ),
            row,
        )
    )
    d = _job_dir(job_id)
    job["files"] = (
        [
            {"name": p.name, "bytes": p.stat().st_size}
            for p in sorted(d.iterdir())
            if p.suffix != ".json" and p.name != "job.zip"
        ]
        if d.is_dir()
        else []
    )
    return job


def _set(job_id: str, **fields) -> None:
    cols = ", ".join(f"{k}=?" for k in fields)
    with _db() as conn:
        conn.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))


def sweep_jobs() -> None:
    """Drop rows and output dirs past the TTL. Called at enqueue time."""
    cutoff = time.time() - settings.job_ttl_hours * 3600
    with _db() as conn:
        stale = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM jobs WHERE created_at<?", (cutoff,)
            ).fetchall()
        ]
        conn.execute("DELETE FROM jobs WHERE created_at<?", (cutoff,))
    for job_id in stale:
        d = _job_dir(job_id)
        if d.is_dir():
            for p in d.iterdir():
                p.unlink()
            d.rmdir()


def build_zip(job_id: str) -> Path | None:
    d = _job_dir(job_id)
    if not d.is_dir():
        return None
    zip_path = d / "job.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(d.iterdir()):
            if p.name in ("job.zip", "manifest.json"):
                continue
            zf.write(p, p.name)
    return zip_path


async def run_job(job_id: str) -> None:
    """Synthesize every part to its own file. Serial on _job_lock."""
    from ..routers.openai_compatible import (
        get_tts_service,
    )  # deferred: router->service cycle

    parts = json.loads((_job_dir(job_id) / "manifest.json").read_text())
    async with _job_lock:
        _set(job_id, status="running")
        try:
            tts_service = await get_tts_service()
            job = get_job(job_id)
            for i, part in enumerate(parts, 1):
                writer = StreamingAudioWriter(job["format"], sample_rate=24000)
                chunk = await tts_service.generate_audio(
                    part["text"],
                    job["voice"],
                    writer,
                    speed=job["speed"],
                    output_format=job["format"],
                )
                name = f"part-{i:03d}" + (
                    f"-{_slug(part.get('title', ''))}" if part.get("title") else ""
                )
                (_job_dir(job_id) / f"{name}.{job['format']}").write_bytes(chunk.output)
                _set(job_id, parts_done=i)
            _set(job_id, status="done", finished_at=time.time())
        except Exception as e:
            logger.error(f"Job {job_id} failed: {e}")
            _set(job_id, status="failed", error=str(e), finished_at=time.time())
