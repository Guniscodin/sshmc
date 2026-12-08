"""Description updates through the installed form parser and a temporary database."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from mcpanel import db
from mcpanel.api import profiles
from mcpanel.core import mod_storage
from mcpanel.models import BuildType, Profile


@pytest.mark.parametrize("encoding", ["urlencoded", "multipart"])
@pytest.mark.parametrize(
    ("description", "expected"),
    [
        (None, "Saved MOTD"),
        ("", ""),
        ("   ", ""),
        ("  Replacement MOTD  ", "Replacement MOTD"),
    ],
    ids=["omitted", "empty", "whitespace", "replacement"],
)
def test_profile_description_form_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    encoding: str, description: str | None, expected: str,
) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "panel.db")
    monkeypatch.setattr(mod_storage, "PROFILES_DIR", tmp_path / "profiles")
    monkeypatch.setattr(profiles, "PROFILES_DIR", tmp_path / "profiles")
    db.init_db()
    profile = Profile(
        name="Fixture", build=BuildType.VANILLA, mc_version="1.21.1", description="Saved MOTD",
        rcon_password="fixture-password", port=25565, rcon_port=25575,
    )
    db.create_profile(profile)
    app = FastAPI()
    app.include_router(profiles.router)
    form = {
        "name": profile.name, "build": profile.build.value,
        "mc_version": profile.mc_version, "ram_mb": "3072",
    }
    if description is not None:
        form["description"] = description
    client = TestClient(app)
    url = f"/api/profiles/{profile.id}"
    if encoding == "multipart":
        response = client.put(url, files={key: (None, value) for key, value in form.items()})
        assert response.request.headers["content-type"].startswith("multipart/form-data;")
    else:
        response = client.put(url, data=form)
        assert response.request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert response.status_code == 200, response.text
    assert response.json()["description"] == expected
    stored = db.get_profile(profile.id)
    assert stored is not None
    assert stored.description == expected
    assert stored.ram_mb == 3072
