import os
import pathlib
import sys
import tempfile

import pytest
import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
BASE = pathlib.Path(tempfile.mkdtemp(prefix="soulqueue-tests-"))
for name in ("downloads", "playlists"):
    (BASE / name).mkdir()
# Пути читаются при импорте, поэтому задаются до него.
os.environ.update(
    DB_PATH=str(BASE / "tracks.db"), SLSKD_URL="http://slskd.test", SLSKD_API_KEY="key",
    SLSKD_DOWNLOADS_PATH=str(BASE / "downloads"), DOWNLOAD_DESTINATION_PATH=str(BASE / "playlists"),
    NAVIDROME_MUSIC_PATH=str(BASE / "playlists"), NAVIDROME_PLAYLIST_PATH=str(BASE / "playlists"),
    NAVIDROME_URL="", DOWNLOAD_STALL_SECONDS="5")


class FakeSlskd:
    """Заменяет requests.request: отвечает как slskd и запоминает вызовы."""

    def __init__(self):
        self.search = {"state": "Completed, TimedOut"}
        self.calls, self.transfers, self.responses = [], [], []
        self.enqueue_status, self.offline = 201, False

    def request(self, method, url, **kwargs):
        if "/api/v0" not in url:
            raise requests.ConnectionError("other server")
        path = url.split("/api/v0", 1)[1]
        self.calls.append((method, path))
        if self.offline:
            raise requests.ConnectionError("offline")
        response = requests.Response()
        response.status_code, response.url, payload = 200, url, None
        if path == "/transfers/downloads":
            payload = self.transfers
        elif method == "POST" and path.startswith("/transfers/downloads/"):
            response.status_code = self.enqueue_status
            payload = {"enqueued": [{"id": "new", "filename": kwargs["json"][0]["filename"], "state": "Queued"}], "failed": []}
        elif path.endswith("/responses"):
            payload = self.responses
        elif method == "GET" and path.startswith("/searches/"):
            payload = self.search() if callable(self.search) else self.search
        response._content = requests.compat.json.dumps(payload).encode() if payload is not None else b""
        return response


class Immediate:
    def submit(self, function, *args):
        function(*args)


@pytest.fixture
def slskd(monkeypatch):
    fake = FakeSlskd()
    monkeypatch.setattr(requests, "request", fake.request)
    return fake


@pytest.fixture
def client(slskd, monkeypatch):
    import shutil

    from soulqueue import create_app, downloads, slskd as slskd_client, state
    for path in BASE.glob("tracks.db*"):
        path.unlink()
    for name in ("downloads", "playlists"):
        shutil.rmtree(BASE / name)
        (BASE / name).mkdir()
    for pool in ("download_pool", "cleanup_pool"):
        monkeypatch.setattr(state, pool, Immediate())
    monkeypatch.setattr("soulqueue.slskd.time.sleep", lambda seconds: None)
    state.slskd_error = state.search_resume_at = None
    state.slskd_checked = True
    state.pause_event.clear()
    slskd_client.search_budget.times.clear()
    downloads.missing_since.clear()
    return create_app(start_workers=False).test_client()


@pytest.fixture
def add_track(client):
    from soulqueue.db import connect

    def add(track_id="t", **values):
        row = {"id": track_id, "title": "Nujabes - Feather", "query": "Nujabes - Feather", "status": "queued",
               "created": 1, "updated": 1, "batch_id": "b", **values}
        with connect() as db:
            db.execute(f"INSERT INTO tracks({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))
        return track_id
    return add


@pytest.fixture
def liked(client, monkeypatch):
    """Избранное в Navidrome: любимые исполнители — те, кого тест записал в список на вкладке «Волна»."""
    from soulqueue import wave
    monkeypatch.setattr(wave, "favourites", lambda: ([(name, "") for name in wave.artists()], set()))


@pytest.fixture
def base():
    return BASE
