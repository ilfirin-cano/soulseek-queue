"""Непрослушанные песни библиотеки в «Моей волне»."""
import time

import pytest

from soulqueue import autofill, library, navidrome, playlists, prefs, wave
from soulqueue.db import connect, save_settings
from test_autofill import clean as quiet, fill, listed, orders, plays  # noqa: F401
from test_wave import answers, ask, clean, finished, song  # noqa: F401
from test_wave_request import starred


@pytest.fixture
def shelf(monkeypatch):
    """Библиотека Navidrome: папка плейлистов сервиса лежит внутри неё рядом с остальной музыкой."""
    songs = [{"id": f"n{n}", "artist": f"Библиотека {n}", "title": "Песня", "libraryPath": "/music", "path": f"Рок/{n}.mp3", "playCount": 0}
             for n in range(20)]

    def read(access=None, **params):
        return [one for one in songs if one["id"] in params["id"]] if "id" in params else list(songs)
    starred(monkeypatch, {"song": [{"artist": "Кино", "title": "Ночь"}]})
    monkeypatch.setattr(navidrome, "native_songs", read)
    monkeypatch.setattr(navidrome, "native_call", lambda *args, **kwargs: [{"path": "/music/Плейлисты/Моя волна.m3u"}])
    monkeypatch.setattr(navidrome, "last_played", lambda count: [])
    return songs


@pytest.fixture
def known_home():
    with connect() as db:
        db.execute("INSERT OR IGNORE INTO recommendation_playlists VALUES('my_wave','Моя волна','wave',1)")


def texts(result):
    return "\n".join(line["text"] for line in result["log"])


def mine(items):
    return [place for place, item in enumerate(items) if item.get("library_path")]


@pytest.mark.parametrize("percent,places", [(25, [0, 4, 8, 12]), (0, []), (100, list(range(15)))])
def test_share_of_my_wave_is_unheard(client, answers, shelf, known_home, percent, places):  # noqa: F811
    shelf[0]["playCount"] = 3
    shelf[1]["missing"] = True
    answers["yandex"] = [song(f"Группа {n}", "Песня") for n in range(40)]
    assert client.put("/api/wave/config", json={"unheard_share": percent}).json["unheard_share"] == percent
    result = ask(client, limit=15, source="yandex").json
    assert len(result["items"]) == 15 and mine(result["items"]) == places
    for place in places:
        item = result["items"][place]
        assert item["navidrome_id"] not in ("n0", "n1") and item["library_path"] == f"../Рок/{item['navidrome_id'][1:]}.mp3"
        assert item["source"] == "Из библиотеки, ещё не прослушано"
    assert ("Из библиотеки, ещё не прослушано: Библиотека" in texts(result)) is bool(places)
    assert bool(answers["calls"]) is (percent < 100)


def test_trouble_with_the_library_does_not_stop_the_wave(client, answers, shelf, known_home, monkeypatch):  # noqa: F811
    answers["yandex"] = [song(f"Группа {n}", "Песня") for n in range(40)]

    def broken(**params):
        raise RuntimeError("Navidrome не отвечает")
    monkeypatch.setattr(navidrome, "native_songs", broken)
    result = ask(client, limit=8, source="yandex").json
    assert len(result["items"]) == 8 and "взять не удалось: Navidrome не отвечает" in texts(result)
    shelf.clear()
    monkeypatch.setattr(navidrome, "native_songs", lambda **params: [])
    assert "в библиотеке нет" in texts(ask(client, limit=8, source="yandex").json)


def test_recent_ones_rest(client, shelf, known_home):
    memory = wave.Memory({wave.track_key(f"Библиотека {n}", "Песня") for n in range(5)},
                         {wave.track_key(f"Библиотека {n}", "Песня"): 1 for n in range(5, 10)}, {}, {wave.track_key("Библиотека 10", "Песня")})
    assert {item["navidrome_id"] for _, item in library.unheard(20, memory)} == {f"n{n}" for n in range(11, 20)}


def test_they_stand_between_downloaded_ones(client, answers, shelf, known_home, base):  # noqa: F811
    answers["yandex"] = [song(f"Группа {n}", "Песня") for n in range(40)]
    state = finished(client, client.post("/api/wave/start", json={"limit": 15, "source": "yandex"}).json["job"])
    chosen = [item["navidrome_id"][1:] for item in state["items"] if item.get("library_path")]
    assert len(chosen) == 4 and "Взято из библиотеки: Библиотека" in texts(state)
    with connect() as db:
        tracks = [dict(row) for row in db.execute("SELECT * FROM tracks ORDER BY created,rowid")]
    assert len(tracks) == 11 and not any("Библиотека" in row["title"] for row in tracks)   # Ничего лишнего не качается.
    assert listed(base) == chosen[:1] and library.waiting("my_wave") == 3   # Слушать нечего, поэтому первая встала сразу.
    (base / "playlists" / "Моя волна").mkdir()
    for n, row in enumerate(tracks):
        (base / "playlists" / "Моя волна" / f"d{n}.mp3").write_bytes(b"x")
        playlists.append_navidrome_playlist_entry(row, f"Моя волна/d{n}.mp3")
        with connect() as db:
            db.execute("UPDATE tracks SET status='downloaded',local_path=? WHERE id=?", (f"Моя волна/d{n}.mp3", row["id"]))
        library.release("my_wave")
    assert listed(base) == [chosen[0], "d0", "d1", "d2", chosen[1], "d3", "d4", "d5", chosen[2], "d6", "d7", "d8", chosen[3], "d9", "d10"]
    assert "../Рок/" in (base / "playlists" / "Моя волна.m3u").read_text(encoding="utf-8-sig")
    headers = {"X-API-Key": client.post("/api/access-key").json["key"]}
    assert {f"n{n}" for n in chosen} <= {item["navidrome_id"] for item in client.get("/api/v1/wave/mine", headers=headers).json["tracks"]}


def test_the_rest_follow_when_nothing_is_on_the_way(client, answers, shelf, known_home, base):  # noqa: F811
    answers["yandex"] = [song(f"Группа {n}", "Песня") for n in range(40)]
    finished(client, client.post("/api/wave/start", json={"limit": 15, "source": "yandex"}).json["job"])
    with connect() as db:
        db.execute("UPDATE tracks SET status='not_found'")
    autofill.check()
    assert len(listed(base)) == 4 and library.waiting("my_wave") == 0


def test_heard_and_removed_library_songs_leave(client, shelf, known_home, base, monkeypatch, orders):  # noqa: F811
    items = [{"artist": one["artist"], "title": one["title"], "library_path": f"../{one['path']}", "navidrome_id": one["id"]} for one in shelf[:12]]
    library.put("my_wave", items)
    assert len(listed(base)) == 12 and set(listed(base)) == {str(n) for n in range(12)}
    first = listed(base)[0]
    played = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    monkeypatch.setattr(navidrome, "last_played", lambda count: [{"id": f"n{first}", "path": "где-то/иначе.mp3", "playDate": played}])
    gone = listed(base)[1]
    shelf[:] = [one for one in shelf if one["id"] != f"n{gone}"]
    autofill.check()
    assert gone not in listed(base)
    with connect() as db:
        assert [row["navidrome_id"] for row in db.execute("SELECT * FROM playlist_entries WHERE heard_at IS NOT NULL")] == [f"n{first}"]


def test_chosen_in_the_web_interface(client, answers, shelf, known_home, base):  # noqa: F811
    answers["yandex"] = [song(f"Группа {n}", "Песня") for n in range(40)]
    result = ask(client, limit=8, source="yandex").json
    items = [{name: value for name, value in item.items() if name != "library_path"} for item in result["items"]]
    saved = client.post("/api/playlists", json={**result["playlist"], "items": items, "queue": True}).json
    assert saved["queue"]["added"] == 6 and saved["queue"]["skipped"] == 2 and len(listed(base)) == 2


def test_waiting_ones_of_the_previous_wave_are_forgotten(client, shelf, known_home, base):
    with connect() as db:
        db.execute("""INSERT INTO wave_portion_items(portion_id,artist,title,source,file_at,navidrome_id,library_path,library_playlist)
            VALUES('p','А','Б','',1,'n1','../Рок/1.mp3','my_wave')""")
    save_settings({"wave_from": time.time()})
    library.release("my_wave")
    assert library.waiting("my_wave") == 0 and not (base / "playlists" / "Моя волна.m3u").exists()


def test_setting_is_offered_to_the_player():
    assert prefs.NUMBERS["unheard"].type == "percent"
