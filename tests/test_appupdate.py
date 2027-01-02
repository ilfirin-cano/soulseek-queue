import hashlib
import io
import time

import pytest
import requests

from soulqueue import appupdate

APK = b"apk" * 1000


def name(build, arch="arm64-v8a"):
    return f"wavio-f-1.6.0-{build}-{arch}.apk"


def release(build, arch="arm64-v8a", digest=None, draft=False):
    return {"draft": draft, "prerelease": True, "assets": [{
        "name": name(build, arch), "size": len(APK), "state": "uploaded", "browser_download_url": "https://github.test/apk",
        "digest": digest or "sha256:" + hashlib.sha256(APK).hexdigest()}]}


@pytest.fixture
def github(client, monkeypatch, tmp_path):
    """Релизы на GitHub: тест меняет список, status и содержимое файла."""
    fake = {"releases": [], "status": 200, "asked": 0, "body": APK}

    def get(url, **_):
        reply = requests.Response()
        reply.status_code = 200
        if url.endswith("/releases"):
            fake["asked"] += 1
            reply.status_code = fake["status"]
            reply._content = requests.compat.json.dumps(fake["releases"]).encode()
        else:
            reply.raw = io.BytesIO(fake["body"])
        return reply
    monkeypatch.setattr(appupdate.requests, "get", get)
    monkeypatch.setattr(appupdate, "FOLDER", tmp_path / "app")
    for field, value in {"checked_at": 0.0, "problem": None, "download": None}.items():
        monkeypatch.setattr(appupdate, field, value)
    return fake


@pytest.fixture
def ask(client):
    headers = {"X-API-Key": client.post("/api/access-key").json["key"]}

    def get(path="/app", again=True):
        if again:
            appupdate.checked_at = 0.0
        reply = client.get(f"/api/v1{path}", headers=headers)
        if path == "/app" and appupdate.download:
            appupdate.download.join(5)
            reply = client.get(f"/api/v1{path}", headers=headers)
        return reply
    return get


def test_newest_build_is_fetched_and_served(client, github, ask):
    github["releases"] = [release(9), release(19), release(30, "x86_64"), release(31, draft=True)]
    latest = ask().json["latest"]
    assert (latest["build"], latest["version"], latest["size"]) == (19, "1.6.0", len(APK))
    assert latest["page"].endswith("/wavio-f/releases/tag/wavio-f-1.6.0-19-arm64-v8a")
    reply = ask("/app/19.apk")
    assert reply.data == APK and reply.mimetype == "application/vnd.android.package-archive"
    assert client.get("/api/v1/app/19.apk").status_code == 401

    github["releases"].append(release(20))
    assert ask().json["latest"]["build"] == 20
    assert ask("/app/19.apk").status_code == 404
    assert [path.name for path in appupdate.FOLDER.iterdir()] == [name(20)]


def test_damaged_file_is_not_offered(github, ask):
    github["releases"] = [release(18)]
    ask()
    github["releases"] = [release(19, digest="sha256:0")]
    answer = ask().json
    assert answer["latest"]["build"] == 18 and "скачать" in answer["problem"]
    assert [path.name for path in appupdate.FOLDER.iterdir()] == [name(18)]


def test_github_is_asked_once_a_minute_and_its_refusal_is_told(github, ask):
    ask()
    ask(again=False)
    assert github["asked"] == 1
    github["status"] = 403
    answer = ask().json
    assert answer["latest"] is None and not answer["downloading"] and "GitHub" in answer["problem"]
    assert time.time() - appupdate.checked_at > 60  # Неудача не мешает сразу попробовать снова.


def test_settings_show_the_build_without_asking_github(client, github):
    assert client.get("/api/app").json["latest"] is None and github["asked"] == 0
    github["releases"] = [release(19)]
    client.post("/api/app/check")
    appupdate.download.join(5)
    answer = client.get("/api/app").json
    assert answer["enabled"] and answer["latest"]["build"] == 19 and answer["checked"] and answer["percent"] is None
    assert client.get("/api/app/19.apk").data == APK
    client.post("/api/app/check")
    assert github["asked"] == 2
