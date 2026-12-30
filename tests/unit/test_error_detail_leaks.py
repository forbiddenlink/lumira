"""A failed request must not show the caller the raw exception text.

Exception text can hold file paths, SQL and connection details. It belongs in the log.
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ai_artist.web import app as app_module
from ai_artist.web import dependencies, health, prompt_routes

SECRET = "/srv/private/db.sqlite: no such table"
PNG = b"\x89PNG\r\n\x1a\n"


def _boom(*_args, **_kwargs):
    raise RuntimeError(SECRET)


@pytest.fixture
def client(monkeypatch, tmp_path):
    app_module.app.dependency_overrides[dependencies.get_gallery_path] = lambda: str(
        tmp_path
    )
    monkeypatch.setattr(prompt_routes.limiter, "enabled", False)
    monkeypatch.setattr(app_module.limiter, "enabled", False)
    yield TestClient(app_module.app, raise_server_exceptions=False)
    app_module.app.dependency_overrides.pop(dependencies.get_gallery_path, None)


def test_preset_list_failure_hides_exception_text(client, monkeypatch):
    monkeypatch.setattr(prompt_routes.style_presets, "list_presets", _boom)
    response = client.get("/api/prompt/styles")
    assert response.status_code == 500
    assert SECRET not in response.text


def _upload(client):
    app_module.app.dependency_overrides[app_module.require_api_key] = lambda: "ok"
    try:
        return client.post(
            "/api/admin/upload-batch", files={"image0": ("a.png", PNG, "image/png")}
        )
    finally:
        app_module.app.dependency_overrides.pop(app_module.require_api_key, None)


def test_batch_upload_hides_unexpected_exception_text(client, monkeypatch):
    monkeypatch.setattr(app_module, "_read_validated_image_upload", _boom)
    response = _upload(client)
    assert response.status_code == 200, response.text
    assert response.json()["errors"] == [{"index": 0, "error": "Upload failed"}]


def test_batch_upload_keeps_the_validation_reason(client, monkeypatch):
    async def reject(_file):
        raise app_module.HTTPException(status_code=400, detail="Image is too large")

    monkeypatch.setattr(app_module, "_read_validated_image_upload", reject)
    errors = _upload(client).json()["errors"]
    assert errors == [{"index": 0, "error": "Image is too large"}]


@pytest.mark.asyncio
async def test_health_check_hides_exception_text(monkeypatch):
    monkeypatch.setattr(Path, "mkdir", _boom)
    result = await health._check_gallery_writable()
    assert result == {"ok": False, "error": "Gallery is not writable"}


def test_no_web_module_broadcasts_or_returns_raw_exception_text():
    """Guard the whole package, so a new route cannot bring the leak back."""
    web = Path(app_module.__file__).parent
    server_error = re.compile(
        r"status_code=50[02],\s*detail=(str\(e\)|f\"[^\"]*\{(str\()?e\b)"
        r"|send_generation_error\([^)]*error=(str\(e\)|f\"[^\"]*\{(str\()?e\b)"
    )
    leaks = [
        f"{path.name}:{text.count(chr(10), 0, match.start()) + 1}"
        for path in sorted(web.glob("*.py"))
        for text in [path.read_text()]
        for match in server_error.finditer(text)
    ]
    assert leaks == []
