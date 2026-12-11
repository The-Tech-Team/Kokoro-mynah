"""Long-form job API: queue, status, download, runner, and the opt-in gate."""

import time
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from api.src.core.config import settings
from api.src.main import app
from api.src.services import job_runner

client = TestClient(app)


@pytest.fixture
def jobs_env(tmp_path):
    saved = (
        settings.enable_job_api,
        settings.job_max_chars,
        settings.job_ttl_hours,
        settings.jobs_dir,
        settings.usage_db_path,
        settings.enable_usage_gate,
    )
    settings.enable_job_api = True
    settings.jobs_dir = str(tmp_path / "jobs")
    settings.usage_db_path = str(tmp_path / "usage.db")
    settings.job_ttl_hours = 24
    yield settings
    (
        settings.enable_job_api,
        settings.job_max_chars,
        settings.job_ttl_hours,
        settings.jobs_dir,
        settings.usage_db_path,
        settings.enable_usage_gate,
    ) = saved


def _mocks():
    """Patch out TTS synthesis + principal resolution for route-level tests."""
    return (
        patch("api.src.routers.jobs.get_tts_service", new=AsyncMock()),
        patch(
            "api.src.routers.jobs.process_and_validate_voices",
            new=AsyncMock(side_effect=lambda v, s: v),
        ),
        patch("api.src.services.job_runner.run_job", new=AsyncMock()),
    )


def test_jobs_403_when_disabled():
    settings.enable_job_api = False
    try:
        assert client.post("/v1/audio/jobs", json={"input": "hi"}).status_code == 403
        assert client.get("/v1/audio/jobs/abc").status_code == 403
        assert client.get("/v1/audio/jobs/abc/download").status_code == 403
    finally:
        settings.enable_job_api = True


def test_create_job_202(jobs_env):
    with _mocks()[0], _mocks()[1], _mocks()[2]:
        r = client.post(
            "/v1/audio/jobs",
            json={
                "input": [
                    {"title": "Ch 1", "text": "one"},
                    {"title": "Ch 2", "text": "two"},
                ],
                "voice": "af_heart",
                "response_format": "mp3",
            },
        )
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "queued" and body["parts"] == 2 and body["chars"] == 6
    job = job_runner.get_job(body["id"])
    assert job["voice"] == "af_heart" and job["status"] == "queued"


def test_string_input_is_one_part(jobs_env):
    with _mocks()[0], _mocks()[1], _mocks()[2]:
        r = client.post("/v1/audio/jobs", json={"input": "a whole thing"})
    assert r.status_code == 202 and r.json()["parts"] == 1


def test_job_too_large_400(jobs_env):
    settings.job_max_chars = 5
    with _mocks()[0], _mocks()[1], _mocks()[2]:
        r = client.post("/v1/audio/jobs", json={"input": "more than five chars"})
    assert r.status_code == 400 and r.json()["detail"]["error"] == "job_too_large"


def test_bad_voice_400(jobs_env):
    bad = AsyncMock(side_effect=ValueError("nope"))
    with (
        _mocks()[0],
        patch("api.src.routers.jobs.process_and_validate_voices", new=bad),
        _mocks()[2],
    ):
        r = client.post("/v1/audio/jobs", json={"input": "hi", "voice": "bad_voice"})
    assert r.status_code == 400


def test_unknown_job_404(jobs_env):
    assert client.get("/v1/audio/jobs/deadbeef").status_code == 404


def test_status_ownership_404(jobs_env):
    """A job owned by a different principal is hidden, not 403d."""
    settings.enable_usage_gate = True
    job_id = job_runner.create_job(
        "user:owner", "af_heart", 1.0, "mp3", [{"text": "x"}]
    )
    with patch(
        "api.src.routers.jobs.resolve_principal",
        new=AsyncMock(return_value=("user:other", "free")),
    ):
        assert client.get(f"/v1/audio/jobs/{job_id}").status_code == 404


def test_download_not_done_409(jobs_env):
    job_id = job_runner.create_job("", "af_heart", 1.0, "mp3", [{"text": "x"}])
    r = client.get(f"/v1/audio/jobs/{job_id}/download")
    assert r.status_code == 409


def test_download_zip(jobs_env):
    job_id = job_runner.create_job("", "af_heart", 1.0, "mp3", [{"text": "x"}])
    (job_runner._job_dir(job_id) / "part-001.mp3").write_bytes(b"audio")
    job_runner._set(job_id, status="done")
    r = client.get(f"/v1/audio/jobs/{job_id}/download")
    assert r.status_code == 200
    zip_path = job_runner._job_dir(job_id) / "job.zip"
    with zipfile.ZipFile(zip_path) as zf:
        assert zf.namelist() == ["part-001.mp3"]
        assert zf.read("part-001.mp3") == b"audio"


async def test_run_job_writes_part_files(jobs_env):
    parts = [{"title": "Intro", "text": "one"}, {"title": "", "text": "two"}]
    job_id = job_runner.create_job("", "af_heart", 1.0, "mp3", parts)
    tts = AsyncMock()
    tts.generate_audio = AsyncMock(return_value=MagicMock(output=b"data"))
    with patch(
        "api.src.routers.openai_compatible.get_tts_service",
        new=AsyncMock(return_value=tts),
    ):
        await job_runner.run_job(job_id)
    job = job_runner.get_job(job_id)
    assert job["status"] == "done" and job["parts_done"] == 2
    names = [f["name"] for f in job["files"]]
    assert names == ["part-001-intro.mp3", "part-002.mp3"]


async def test_run_job_failure_marks_failed(jobs_env):
    job_id = job_runner.create_job("", "af_heart", 1.0, "mp3", [{"text": "x"}])
    tts = AsyncMock()
    tts.generate_audio = AsyncMock(side_effect=RuntimeError("gpu gone"))
    with patch(
        "api.src.routers.openai_compatible.get_tts_service",
        new=AsyncMock(return_value=tts),
    ):
        await job_runner.run_job(job_id)
    job = job_runner.get_job(job_id)
    assert job["status"] == "failed" and "gpu gone" in job["error"]


def test_sweep_removes_stale(jobs_env):
    job_id = job_runner.create_job("", "af_heart", 1.0, "mp3", [{"text": "x"}])
    (job_runner._job_dir(job_id) / "part-001.mp3").write_bytes(b"audio")
    job_runner._set(job_id, created_at=time.time() - 25 * 3600)
    job_runner.sweep_jobs()
    assert job_runner.get_job(job_id) is None
    assert not job_runner._job_dir(job_id).exists()
