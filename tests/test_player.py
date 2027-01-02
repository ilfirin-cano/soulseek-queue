import time

import pytest
import requests

from soulqueue import autofill, navidrome, portions, routes_player, wave
from soulqueue.db import connect, init_db
from soulqueue.playlists import store_recommendation_playlist, queue_recommendations


@pytest.fixture(autouse=True)
def clean():
    wave.forget_navidrome()
    wave.running.clear()


@pytest.fixture
def key(client):
    return {"X-API-Key": client.post("/api/access-key").json["key"]}


@pytest.fixture
def portion(client):
    """Порция из двух треков, уже стоящих в очереди."""
    def make(portion_id="p", titles=("Штиль", "Осколок льда")):
        items = store_recommendation_playlist([{"artist": "Ария", "title": title} for title in titles], "my_wave", "Моя волна", "wave")
        portions.begin(portion_id)
        queue_recommendations(items)
        portions.add(portion_id, items)
        portions.finish(portion_id)
        return portion_id
    return make


def change(title, **values):
    with connect() as db:
        db.execute(f"UPDATE tracks SET {','.join(f'{name}=?' for name in values)} WHERE title=?", [*values.values(), f"Ария - {title}"])


def put_file(base, name):
    path = base / "playlists" / "Моя волна" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"x")
    return f"Моя волна/{name}"


@pytest.fixture
def library(monkeypatch):
    """Navidrome с заданными песнями: [(номер, путь)]. Считает входы."""
    songs, calls = [], []
    monkeypatch.setattr(navidrome, "configured", lambda: True)
    monkeypatch.setattr(navidrome, "connection", lambda: ("http://music", "me", "secret"))
    good = {"token": "t1"}

    def request(method, url, json=None, params=None, headers=None, **kwargs):
        calls.append((method, params))
        response = requests.Response()
        response.status_code, answer = 200, [{"id": song, "path": path} for song, path in songs]
        if url.endswith("/auth/login"):
            answer = {"token": good["token"]}
        elif headers["X-ND-Authorization"] != f"Bearer {good['token']}":
            response.status_code = 401
        response._content = requests.compat.json.dumps(answer).encode()
        return response
    monkeypatch.setattr(requests, "request", request)
    return songs, calls, good


def test_player_api_needs_key_but_web_does_not(client):
    assert client.get("/api/v1/status").status_code == 401  # Ключ ещё не создан.
    key = client.post("/api/access-key").json["key"]
    for path, method in (("/api/v1/status", "get"), ("/api/v1/wave", "post"), ("/api/v1/wave/x", "get")):
        assert getattr(client, method)(path).status_code == 401
        assert getattr(client, method)(path, headers={"X-API-Key": "нет".encode().decode("latin1")}).status_code == 401
    assert client.get("/api/v1/status", headers={"X-API-Key": key}).json["ok"]
    assert client.get("/api/tracks").status_code == 200
    with connect() as db:
        assert key not in str([tuple(row) for row in db.execute("SELECT * FROM settings")])
    assert "api_access_key_hash" not in client.get("/api/settings").json
    new = client.post("/api/access-key").json["key"]
    assert client.get("/api/v1/status", headers={"X-API-Key": key}).status_code == 401
    client.delete("/api/access-key")
    assert client.get("/api/v1/status", headers={"X-API-Key": new}).status_code == 401
    assert client.get("/api/v1/status", headers={"X-API-Key": ""}).status_code == 401


def test_key_from_environment(client, monkeypatch):
    monkeypatch.setattr(routes_player, "API_ACCESS_KEY", "из env")
    assert client.get("/api/access-key").json == {"set": True, "from_env": True}
    assert client.post("/api/access-key").status_code == 409 and client.delete("/api/access-key").status_code == 409


def test_portion_is_ordered_picked_and_queued(client, liked, key, monkeypatch):
    monkeypatch.setattr(wave.wave_sources, "similar", lambda source, artist, title, pick: [
        {"artist": f"Группа {n}", "title": "Песня", "popularity": None, "url": ""} for n in range(9)])
    answer = client.post("/api/v1/wave", headers=key, json={"limit": 4})
    assert answer.status_code == 202 and answer.json["started"]
    until = time.time() + 10
    while (result := client.get(f"/api/v1/wave/{answer.json['id']}", headers=key).json)["picking"] and time.time() < until:
        time.sleep(.02)
    assert [item["position"] for item in result["items"]] == [1, 2, 3, 4]
    assert {item["state"] for item in result["items"]} == {"waiting"} and not result["done"] and result["error"] is None
    assert client.post("/api/v1/wave", headers=key, json={"limit": "x"}).status_code == 400
    assert client.get("/api/v1/wave/нет", headers=key).status_code == 404


def test_states_until_ready(client, key, portion, base, library):
    songs, calls, _ = library
    portion()

    def states():
        portions.lookup["next"] = 0
        result = client.get("/api/v1/wave/p", headers=key).json
        return [item["state"] for item in result["items"]], result
    change("Штиль", status="downloading", download_percent=40)
    change("Осколок льда", status="not_found", result="Ничего нет")
    shown, result = states()
    assert shown == ["downloading", "not_found"] and result["items"][0]["percent"] == 40 and not result["done"]
    change("Штиль", status="downloaded")
    assert states()[0][0] == "downloading"  # Файл ещё не перенесён.
    change("Штиль", local_path=put_file(base, "01 й.mp3"))
    songs.append(("чужая", "Плейлисты/Другая волна/01 й.mp3"))
    assert states()[0][0] == "indexing"
    songs.append(("song", "Плейлисты/Моя волна/01 и\u0306.mp3"))  # Та же буква, записанная двумя знаками.
    shown, result = states()
    assert shown[0] == "ready" and result["items"][0]["navidrome_id"] == "song" and result["done"] and result["ready"] == 1
    assert sum(method == "POST" for method, _ in calls) == 1  # Navidrome ограничивает число входов.
    client.delete("/api/tracks")  # Очистка очереди не отнимает у плеера готовый трек.
    shown, _ = states()
    assert shown == ["ready", "removed"]
    (base / "playlists" / "Моя волна" / "01 й.mp3").unlink()
    assert states()[0][0] == "removed"


def test_expired_token_is_renewed(client, library):
    songs, calls, good = library
    songs.append(("s", "a/b.mp3"))
    assert navidrome.songs_by_path({"a/b.mp3": "b"}) == {"a/b.mp3": "s"}
    good["token"] = "t2"
    assert navidrome.songs_by_path({"a/b.mp3": "b"}) == {"a/b.mp3": "s"}


def test_file_unseen_by_navidrome_does_not_block_portion(client, key, portion, base):
    portion(titles=("Штиль",))
    change("Штиль", status="downloaded", local_path=put_file(base, "a.mp3"))
    result = client.get("/api/v1/wave/p", headers=key).json
    assert result["items"][0]["state"] == "indexing" and result["navidrome_error"] == "Navidrome не подключён"
    with connect() as db:
        db.execute("UPDATE wave_portion_items SET file_at=1")
    result = client.get("/api/v1/wave/p", headers=key).json
    assert result["items"][0]["state"] == "failed" and result["done"]


def test_restart_ends_interrupted_portion_and_old_ones_are_dropped(client, key, monkeypatch):
    portions.begin("a")
    init_db()
    result = client.get("/api/v1/wave/a", headers=key).json
    assert result["done"] and "перезапуском" in result["error"]
    monkeypatch.setattr(portions, "KEEP", 2)
    for name in "bc":
        portions.begin(name)
    assert portions.payload("a") is None and portions.payload("b")


def test_held_track_is_still_on_its_way(client, add_track):
    """Найденный трек ждёт, пока докачаются первые: из списка он пропадать не должен."""
    add_track("held", title="Кино - Ночь", status="found", download_enabled=1, playlist_id="my_wave")
    add_track("only", title="Кино - Печаль", status="found", download_enabled=0, playlist_id="my_wave")
    with connect() as db:
        db.execute("INSERT INTO wave_portions(id,created,finished) VALUES('held',1,1)")
        db.executemany("INSERT INTO wave_portion_items(portion_id,artist,title,source,track_id) VALUES('held','Кино',?,'',?)",
                       [("Ночь", "held"), ("Печаль", "only")])
    result = portions.payload("held")
    assert [item["state"] for item in result["items"]] == ["waiting", "found"] and not result["done"]
    assert [item["title"] for item in autofill.mine()["pending"]] == ["Ночь"]
