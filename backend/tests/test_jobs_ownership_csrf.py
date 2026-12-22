from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings, get_settings
from app.core.security import hash_client_token
from app.db.database import session_scope
from app.main import app
from app.models.job import MediaJob

VALID_MP4_BYTES = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 128
TRUSTED_ORIGIN = "http://127.0.0.1:5173"


def test_ownership_cookie_generation_and_hash_only_storage(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        resp = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("sample.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={
                "output_format": "MP4",
                "quality_preset": "High",
                "authorization_confirmed": "true",
            },
        )
        assert resp.status_code == 202
        raw_cookie = resp.cookies.get(settings.client_cookie_name)
        assert raw_cookie is not None
        assert len(raw_cookie) >= 32
        set_cookie_header = resp.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie_header
        assert "samesite=lax" in set_cookie_header

        job_id = resp.json()["id"]
        with session_scope(app.state.db_session_factory) as session:
            db_job = session.scalar(select(MediaJob).where(MediaJob.id == job_id))
            assert db_job is not None
            assert db_job.owner_token_hash == hash_client_token(raw_cookie)
            assert raw_cookie not in db_job.owner_token_hash


def test_owner_scoped_retrieval_and_cross_client_404(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as owner_client:
        create_resp = owner_client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("owner.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={
                "output_format": "MP4",
                "quality_preset": "High",
                "authorization_confirmed": "true",
            },
        )
        assert create_resp.status_code == 202
        owner_job_id = create_resp.json()["id"]
        owner_cookie = owner_client.cookies.get(settings.client_cookie_name)
        assert owner_cookie

        # Owner can read and list
        assert owner_client.get(f"/api/jobs/{owner_job_id}").status_code == 200
        owner_list = owner_client.get("/api/jobs").json()
        assert owner_list["summary"]["total"] == 1
        assert owner_list["items"][0]["id"] == owner_job_id

        # Second client sees 404 on get & cancel, and empty list
        with TestClient(app) as other_client:
            other_create = other_client.post(
                "/api/jobs",
                headers={"Origin": TRUSTED_ORIGIN},
                files={"file": ("other.mp4", VALID_MP4_BYTES, "video/mp4")},
                data={
                    "output_format": "MP4",
                    "quality_preset": "Medium",
                    "authorization_confirmed": "true",
                },
            )
            assert other_create.status_code == 202

            assert other_client.get(f"/api/jobs/{owner_job_id}").status_code == 404
            assert (
                other_client.post(
                    f"/api/jobs/{owner_job_id}/cancel",
                    headers={"Origin": TRUSTED_ORIGIN},
                ).status_code
                == 404
            )
            other_list = other_client.get("/api/jobs").json()
            assert all(item["id"] != owner_job_id for item in other_list["items"])

        # Tampered cookie variants also get 404 and empty list
        tampered_char = ("a" if owner_cookie[0] != "a" else "b") + owner_cookie[1:]
        for bad_cookie in [tampered_char, "tampered!@#short", ""]:
            with TestClient(app) as bad_client:
                bad_client.cookies.set(settings.client_cookie_name, bad_cookie)
                assert bad_client.get(f"/api/jobs/{owner_job_id}").status_code == 404
                assert (
                    bad_client.post(
                        f"/api/jobs/{owner_job_id}/cancel",
                        headers={"Origin": TRUSTED_ORIGIN},
                    ).status_code
                    == 404
                )
                assert bad_client.get("/api/jobs").json()["items"] == []


def test_csrf_origin_validation_blocks_untrusted_origins_and_missing_cookie_origin(tmp_path: Path):
    settings = Settings(storage_dir=tmp_path / "storage", rate_limit_enabled=False)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        # Untrusted Origin rejected
        r_evil = client.post(
            "/api/jobs",
            headers={"Origin": "https://evil.example"},
            files={"file": ("evil.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={
                "output_format": "MP4",
                "quality_preset": "High",
                "authorization_confirmed": "true",
            },
        )
        assert r_evil.status_code == 403

        # Null Origin rejected
        r_null = client.post(
            "/api/jobs",
            headers={"Origin": "null"},
            files={"file": ("null.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={
                "output_format": "MP4",
                "quality_preset": "High",
                "authorization_confirmed": "true",
            },
        )
        assert r_null.status_code == 403

        # Untrusted Referer rejected
        r_ref = client.post(
            "/api/jobs",
            headers={"Referer": "https://evil.example/attack.html"},
            files={"file": ("ref.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={
                "output_format": "MP4",
                "quality_preset": "High",
                "authorization_confirmed": "true",
            },
        )
        assert r_ref.status_code == 403

        # Establish valid session cookie via trusted Origin
        r_ok = client.post(
            "/api/jobs",
            headers={"Origin": TRUSTED_ORIGIN},
            files={"file": ("good.mp4", VALID_MP4_BYTES, "video/mp4")},
            data={
                "output_format": "MP4",
                "quality_preset": "High",
                "authorization_confirmed": "true",
            },
        )
        assert r_ok.status_code == 202
        job_id = r_ok.json()["id"]

        # Cookie-authenticated POST without Origin or Referer is rejected by CSRF guard
        r_no_origin = client.post(f"/api/jobs/{job_id}/cancel")
        assert r_no_origin.status_code == 403

        # Cross-site Sec-Fetch-Site rejected even without Origin
        r_sec_fetch = client.post(
            f"/api/jobs/{job_id}/cancel",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r_sec_fetch.status_code == 403
