"""Long-form synthesis jobs: POST /audio/jobs queues input (one string or
a list of chapters) and 202s an id; parts render serially in the
background, one file each. GET the same path polls status, /download
returns a zip of the finished parts. Opt-in via enable_job_api; files
and rows are swept past job_ttl_hours.
"""

import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from ..core.config import settings
from ..core.usage_gate import enforce_quota, resolve_principal
from ..services import job_runner
from ..services.tts_service import TTSService
from ..structures.schemas import JobRequest
from .openai_compatible import get_tts_service, process_and_validate_voices

router = APIRouter(
    tags=["Long-form Jobs"],
    responses={404: {"description": "Not found"}},
)


def _require_enabled() -> None:
    if not settings.enable_job_api:
        raise HTTPException(status_code=403, detail="Job API is not enabled")


async def _job_for_caller(request: Request, job_id: str) -> dict:
    job = job_runner.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    principal, _ = await resolve_principal(request)
    if job["principal"] and job["principal"] != principal:
        # 404 rather than 403 so ids don't leak existence
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@router.post("/audio/jobs", status_code=202)
async def create_speech_job(request: Request, job_request: JobRequest):
    _require_enabled()
    if isinstance(job_request.input, str):
        parts = [{"title": "", "text": job_request.input}]
    else:
        parts = [c.model_dump() for c in job_request.input]
    chars = sum(len(p["text"]) for p in parts)
    if chars > settings.job_max_chars:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "job_too_large",
                "message": f"Job exceeds the {settings.job_max_chars} char limit",
                "chars": chars,
            },
        )

    tts_service: TTSService = await get_tts_service()
    try:
        voice = await process_and_validate_voices(job_request.voice, tts_service)
    except ValueError as e:
        raise HTTPException(
            status_code=400, detail={"error": "validation_error", "message": str(e)}
        )

    await enforce_quota(request, chars)
    principal, _ = await resolve_principal(request)
    job_runner.sweep_jobs()
    job_id = job_runner.create_job(
        principal, voice, job_request.speed, job_request.response_format, parts
    )
    asyncio.create_task(job_runner.run_job(job_id))
    return {"id": job_id, "status": "queued", "parts": len(parts), "chars": chars}


@router.get("/audio/jobs/{job_id}")
async def job_status(request: Request, job_id: str):
    _require_enabled()
    job = await _job_for_caller(request, job_id)
    job.pop("principal", None)
    return job


@router.get("/audio/jobs/{job_id}/download")
async def job_download(request: Request, job_id: str):
    _require_enabled()
    job = await _job_for_caller(request, job_id)
    if job["status"] != "done":
        raise HTTPException(status_code=409, detail=f"Job is {job['status']}, not done")
    zip_path = job_runner.build_zip(job_id)
    if zip_path is None:
        raise HTTPException(status_code=410, detail="Job output expired")
    return FileResponse(zip_path, filename=f"mynah-{job_id[:8]}.zip")
