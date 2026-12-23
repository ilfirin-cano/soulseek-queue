import json
import time

import pytest
import requests

from soulqueue import wave, wave_sources as sources
from soulqueue.db import connect


@pytest.fixture(autouse=True)
def clean():
    for store in (sources.cache, wave.down, wave.failures):
        store.clear()
    wave.navidrome_cache.update(at=0.0, songs=[])


def song(artist, title, popularity=None, **extra):
    return {"artist": artist, "title": title, "popularity": popularity, "url": "", **extra}


@pytest.fixture
def answers(monkeypatch):
    """Подменить источники: имя -> список треков или исключение. Запоминает обращения."""
    table, calls = {}, []

    def similar(source, artist, title, pick):
        calls.append(source)
        value = table.get(source, [])
        if isinstance(value, Exception):
            raise value
        return [dict(item) for item in value]
    monkeypatch.setattr(sources, "similar", similar)
    monkeypatch.setattr(sources, "deezer_has", lambda artist, title: artist != "Мусор")
    table["calls"] = calls
    return table


def ask(client, **body):
    return client.post("/api/wave/recommendations", json=body)


def test_names_are_compared_across_spelling():
    assert sources.norm("Ногу Свело!") == sources.norm("Nogu Svelo")
    assert sources.norm("Teräsbetoni") == sources.norm("TERASBETONI")
    assert sources.track_key("Чёрный Обелиск", "Я остаюсь (Live)") == sources.track_key("Черный обелиск", "Я остаюсь")
    both = [{"name": "Master"}, {"name": "Мастер"}]
    assert sources.same_name(both, "мастер") == [{"name": "Мастер"}]
    assert sources.same_name(both[:1], "Мастер") == both[:1]


@pytest.mark.parametrize("title,ok", [("Кресты", True), ("Alive", True), ("Кресты (кавер)", False), ("Battle Hymn - Live", False),
                                      ("Минус один", False), ("Jingle Bells", False), ("", False)])
def test_unwanted_versions(title, ok):
    assert sources.wanted("Мастер", title) is ok


def test_recommendations_do_not_touch_queue(client, answers):
    answers["yandex"] = [song(f"Группа {n}", f"Песня {n}", n) for n in range(30)]
    result = ask(client, limit=10).get_json()
    assert len(result["items"]) == 10
    assert set(answers["calls"]) == {"yandex"}  # Яндекса хватило, запасные источники не нужны.
    assert client.get("/api/tracks").get_json() == []
    assert client.get("/api/playlists").get_json()["playlists"] == []


def test_reserves_replace_refused_yandex(client, answers):
    answers["yandex"] = sources.SourceError("Яндекс недоступен", refused=True)
    answers["deezer"] = [song("Louna", "Мама", 5), song("Кипелов", "Я свободен", 9)]
    answers["listenbrainz"] = [song("Кипелов", "Я свободен")]
    answers["youtube"] = [song("Мусор", "Ролик", check=True), song("Эпидемия", "Дорога домой", check=True)]
    result = ask(client).get_json()
    found = {item["artist"]: item["source"] for item in result["items"]}
    assert set(found) == {"Louna", "Кипелов", "Эпидемия"}
    assert "Deezer" in found["Кипелов"] and "ListenBrainz" in found["Кипелов"]
    assert result["sources"][0]["error"] == "Яндекс недоступен"
    answers["calls"].clear()
    ask(client)
    assert "yandex" not in answers["calls"]  # Отказавший источник временно пропускается.
    ask(client, source="yandex")
    assert "yandex" in answers["calls"]  # Явный выбор проверяет его снова.


def test_single_failure_does_not_disable_source(client, answers):
    client.put("/api/wave/config", json={"artists": ["Ария"]})
    answers["deezer"] = sources.SourceError("обрыв")
    ask(client, source="deezer")
    assert not wave.down


def test_known_heard_and_shown_tracks_are_skipped(client, answers, add_track):
    add_track(title="Louna - Мама")
    client.post("/api/wave/history", json={"text": "Кипелов - Я свободен"})
    answers["yandex"] = [song("Louna", "Мама"), song("Кипелов", "Я свободен"),
                         *[song(f"Группа {n}", "Песня") for n in range(8)]]
    first = {item["artist"] for item in ask(client, limit=4).get_json()["items"]}
    second = {item["artist"] for item in ask(client, limit=4).get_json()["items"]}
    assert len(first | second) == 8 and not {"Louna", "Кипелов"} & (first | second)
    # Свежее кончилось: повторяется показанное, но не прослушанное.
    assert len(ask(client, limit=20).get_json()["items"]) == 8


def test_no_more_than_two_songs_per_artist(client, answers):
    answers["yandex"] = [song("Louna", f"Песня {n}") for n in range(10)]
    assert len(ask(client).get_json()["items"]) == 2


@pytest.mark.parametrize("level,first", [("known", "Известная"), ("rare", "Редкая")])
def test_level_prefers_popularity(level, first):
    merged = wave.rank([(("Ария", ""), {"yandex": [song("Известная", "Песня", 900), song("Редкая", "Песня", 1)]})], level)
    assert max(merged.values(), key=lambda item: item["score"])["artist"] == first


def test_bad_arguments_and_empty_start(client, answers):
    assert ask(client, level="x").status_code == 400
    assert ask(client, source="x").status_code == 400
    assert ask(client, limit="x").status_code == 400
    client.put("/api/wave/config", json={"artists": []})
    assert "исполнителей" in ask(client).get_json()["error"]


def test_artist_list(client):
    assert "Ария" in client.get("/api/wave/config").get_json()["artists"]
    saved = client.put("/api/wave/config", json={"artists": [" Ария ", "ария", "", "Queen"]}).get_json()
    assert saved["artists"] == ["Ария", "Queen"]
    assert "wave_artists" not in client.get("/api/settings").get_json()
    assert client.put("/api/wave/config", json={"artists": "Ария"}).status_code == 400


@pytest.mark.parametrize("text", [
    'Ария,Штиль,Штиль,"31 Dec 2025 12:00"\nАрия,Штиль,Штиль,"30 Dec 2025 12:00"\nQueen,Jazz,Mustapha,"01 Jan 2020 10:00"',
    'uts,utc_time,artist,artist_mbid,album,album_mbid,track,track_mbid\n'
    '1767182400,"31 Dec 2025, 12:00",Ария,,Штиль,,Штиль,\n1767096000,"30 Dec 2025, 12:00",Ария,,Штиль,,Штиль,\n1577872800,"",Queen,,Jazz,,Mustapha,',
    "\n".join(json.dumps({"listened_at": at, "track_metadata": {"artist_name": artist, "track_name": title}})
              for at, artist, title in ((1767182400, "Ария", "Штиль"), (1767096000, "Ария", "Штиль"), (1577872800, "Queen", "Mustapha"))),
    "Ария - Штиль\nАрия — Штиль\nQueen - Mustapha",
])
def test_history_formats(text):
    plays = wave.parse_history(text)
    aria = plays[sources.track_key("Ария", "Штиль")]
    assert len(plays) == 2 and aria[2] == 2
    assert not aria[3] or abs(aria[3] - 1767182400) < 86400


def test_history_is_replaced_and_deleted(client):
    for _ in range(2):
        assert client.post("/api/wave/history", json={"text": "Ария - Штиль"}).get_json()["history"] == 1
    assert client.get("/api/wave/config").get_json()["history"] == 1
    assert client.post("/api/wave/history", json={"text": "непонятно что"}).status_code == 400
    assert client.get("/api/wave/config").get_json()["history"] == 1  # Ошибка не стирает прежнюю историю.
    client.delete("/api/wave/history")
    assert client.get("/api/wave/config").get_json()["history"] == 0


def test_seeds_mix_history_and_artists():
    history = [(f"Из истории {n}", "Песня", n, n) for n in range(50)]
    seeds = wave.choose_seeds(history, [f"Из списка {n}" for n in range(20)])
    assert len(seeds) == 10 and sum(title == "Песня" for _, title in seeds) == 6
    assert len({artist for artist, _ in seeds}) == 10


def test_search_first_download_later(client, answers, slskd):
    answers["yandex"] = [song(f"Группа {n}", "Песня") for n in range(8)]
    items = ask(client, limit=3).get_json()["items"]
    body = {"playlist_id": "my_wave", "name": "Моя волна", "mode": "wave", "items": items, "queue": True, "download": False}
    assert client.post("/api/playlists", json=body).get_json()["queue"]["added"] == 3
    with connect() as db:
        assert {row[0] for row in db.execute("SELECT download_enabled FROM tracks")} == {0}
        db.execute("UPDATE tracks SET status='found',username='peer',filename='a\\b.mp3' WHERE rowid<=2")
    assert client.post("/api/playlists/other/download-found").get_json()["queued"] == 0
    assert client.post("/api/playlists/my_wave/download-found").get_json()["queued"] == 2
    assert sum(path == "/transfers/downloads/peer" for _, path in slskd.calls) == 2


def test_previous_wave_is_not_downloaded_with_new_one(client, answers):
    body = {"playlist_id": "my_wave", "name": "Моя волна", "mode": "wave", "queue": True, "download": False}
    for artist in ("Прошлая", "Новая"):
        client.post("/api/playlists", json={**body, "items": [song(artist, "Песня")]})
    with connect() as db:
        db.execute("UPDATE tracks SET status='found',username='peer',filename='a.mp3'")
    assert client.post("/api/playlists/my_wave/download-found").get_json()["queued"] == 1
    with connect() as db:
        assert db.execute("SELECT status FROM tracks WHERE title LIKE 'Прошлая%'").fetchone()[0] == "found"


# Разбор настоящих ответов: поля взяты из ответов Яндекс.Музыки, полученных в браузере.

def yandex_track(track_id, title, artist, likes=0, **extra):
    return {"id": track_id, "title": title, "artists": [{"name": artist, "various": False}], "albums": [{"likesCount": likes}], **extra}


def test_yandex_answers_are_parsed(monkeypatch):
    replies = {
        "/search": {"tracks": {"results": [yandex_track(1, "Ария", "Josodo"), yandex_track(75427751, "Ария", "CRASH TEST")]}},
        "/tracks/75427751/similar": {"similarTracks": [
            yandex_track("143531020", "Человек", "Чёрный Обелиск", 1240), yandex_track("1", "Песня", "Кто-то", version="Extended Remix"),
            {**yandex_track("2", "Сборник", "x"), "artists": [{"name": "сборник", "various": True}]}]},
    }

    def get(url, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"result": replies[url.split("yandex.net")[1]]}).encode()
        return response
    monkeypatch.setattr(requests, "get", get)
    found = sources.yandex_similar("Crash Test", "Ария", lambda items: items[0])
    assert [(item["artist"], item["title"], item["popularity"]) for item in found] == [("Чёрный Обелиск", "Человек", 1240)]


def test_blocked_country_is_explained(monkeypatch):
    def get(url, **kwargs):
        response = requests.Response()
        response.status_code = 451
        return response
    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(sources.SourceError, match="в стране") as error:
        sources.yandex_similar("Ария", "", lambda items: items[0])
    assert error.value.refused


def test_connection_is_retried_once(monkeypatch):
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        raise requests.ConnectionError
    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(sources.SourceError) as error:
        sources.get_json("Deezer", "https://example.test")
    assert len(calls) == 2 and not error.value.refused


def test_youtube_titles():
    clip = {"artists": [{"name": "Navigator Records"}], "title": "Мельница — Любовь во время зимы (Аудио)", "videoType": "MUSIC_VIDEO_TYPE_UGC"}
    audio = {"artists": [{"name": "Мастер"}], "title": "Амстердам", "videoType": "MUSIC_VIDEO_TYPE_ATV"}
    assert sources.youtube_track(clip) == ("Мельница", "Любовь во время зимы")
    assert sources.youtube_track(audio) == ("Мастер", "Амстердам")


def test_navidrome_history(monkeypatch):
    monkeypatch.setattr(wave.navidrome, "configured", lambda: True)
    replies = {"getAlbumList2": {"albumList2": {"album": [{"id": "a"}]}},
               "getAlbum": {"album": {"song": [{"artist": "Ария", "title": "Штиль", "playCount": 3, "played": "2025-12-31T12:00:00.123Z"},
                                               {"artist": "Ария", "title": "Не слушал"}]}},
               "getStarred2": {"starred2": {"song": [{"artist": "Queen", "title": "Mustapha"}]}}}
    monkeypatch.setattr(wave.navidrome, "navidrome_call", lambda method, **params: replies[method])
    songs = {row[1]: row for row in wave.navidrome_history()}
    assert set(songs) == {"Штиль", "Mustapha"}
    assert songs["Штиль"][2] == 3 and abs(songs["Штиль"][3] - time.mktime((2025, 12, 31, 12, 0, 0, 0, 0, -1))) < 7200
