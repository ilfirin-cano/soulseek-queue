import json
import threading
import time

import pytest
import requests

from soulqueue import navidrome, wave, wave_sources as sources
from soulqueue.db import connect


pytestmark = pytest.mark.usefixtures("liked")


@pytest.fixture(autouse=True)
def clean():
    for store in (sources.cache, wave.down, wave.failures):
        store.clear()
    wave.forget_navidrome()
    wave.running.clear()
    wave.latest = None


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
    answers["yandex"] = [song(f"Группа {n}", f"Песня {n}") for n in range(30)]
    result = ask(client, limit=10).get_json()
    assert len(result["items"]) == 10
    assert set(answers["calls"]) == {"yandex"}  # Яндекса хватило, запасные источники не нужны.
    assert client.get("/api/tracks").get_json() == []
    assert client.get("/api/playlists").get_json()["playlists"] == []


def test_reserves_replace_refused_yandex(client, answers):
    answers["yandex"] = sources.SourceError("Яндекс недоступен", refused=True)
    answers["deezer"] = [song("Louna", "Мама"), song("Кипелов", "Я свободен")]
    answers["listenbrainz"] = [song("Кипелов", "Я свободен")]
    answers["youtube"] = [song("Эпидемия", "Дорога домой")]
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
    client.post("/api/wave/history", json={"text": json.dumps([{"artist": "Кипелов", "track": "Я свободен", "listened_at": time.time() - 60}])})
    answers["yandex"] = [song("Louna", "Мама"), song("Кипелов", "Я свободен"),
                         *[song(f"Группа {n}", "Песня") for n in range(8)]]
    first = {item["artist"] for item in ask(client, limit=4).get_json()["items"]}
    second = {item["artist"] for item in ask(client, limit=4).get_json()["items"]}
    assert len(first | second) == 8 and not {"Louna", "Кипелов"} & (first | second)
    # Свежее кончилось: повторяется показанное, но не прослушанное.
    assert len(ask(client, limit=20).get_json()["items"]) == 8


def remembered(base_day, sql, *values):
    with connect() as db:
        db.execute("INSERT OR IGNORE INTO recommendation_playlists VALUES('my_wave','Моя волна','wave',1)")
        db.execute(sql, values)
    memory, key = wave.remember([]), sources.track_key("Louna", "Мама")
    return ("banned" if key in memory.banned else "early" if key in memory.early else "back"), memory.weights.get(key, 1)


@pytest.mark.parametrize("column,days,expected", [
    ("heard_at", .5, "banned"), ("heard_at", 4, "early"), ("heard_at", 6, "back"), ("heard_at", 15, "free"),
    ("skipped_at", 6, "early"), ("skipped_at", 8, "back"), ("removed_at", 2, "early"), ("removed_at", 4, "back")])
def test_tracks_return_after_a_while(client, column, days, expected):
    at = time.time() - days * 86400
    state, weight = remembered(at, f"""INSERT INTO playlist_entries(playlist_id,position,path,title,created,{column})
        VALUES('my_wave',1,'a','Louna - Мама',1,?)""", at)
    if column != "removed_at" and days < 14:
        # Пока трек в плейлисте, он не предлагается вовсе.
        assert state == "banned"
        state, weight = remembered(at, "UPDATE playlist_entries SET removed_at=?", at)
    assert state == ("back" if expected == "free" else expected) or column == "heard_at" and days == 15
    if expected == "back":
        assert wave.RETURN_WEIGHT <= weight < .5


def test_missing_track_returns_sooner_than_heard(client, add_track):
    key = sources.track_key("Louna", "Мама")
    for days, kind in ((2, "early"), (4, "weights")):
        add_track(f"t{days}", title="Louna - Мама", status="not_found", updated=time.time() - days * 86400, created=time.time() - 9 * 86400)
        memory = wave.remember([])
        assert key in getattr(memory, kind) and key not in memory.banned
        with connect() as db:
            db.execute("DELETE FROM tracks")
    add_track("now", title="Louna - Мама", status="searching", created=1)
    assert key in wave.remember([]).banned


def test_heard_tracks_take_at_most_a_third(client, answers):
    month = time.time() - 30 * 86400
    client.post("/api/wave/history", json={"text": json.dumps(
        [{"artist": f"Знакомый {n}", "track": "Песня", "listened_at": month} for n in range(20)])})
    old, new = [song(f"Знакомый {n}", "Песня") for n in range(20)], [song(f"Новый {n}", "Песня") for n in range(20)]
    for source in ("yandex", "all"):
        for name in sources.NAMES:
            answers[name] = old + new
        client.post("/api/wave/forget")
        found = [item["artist"] for item in ask(client, limit=15, source=source).json["items"]]
        assert len(found) == 15 and sum(name.startswith("Знакомый") for name in found) <= 5
        # Когда новых не хватает, знакомых может быть больше.
        for name in sources.NAMES:
            answers[name] = old + new[:2]
        client.post("/api/wave/forget")
        assert len(ask(client, limit=15, source=source).json["items"]) == 15


def test_returned_track_is_ordered_again(client, answers, add_track):
    client.put("/api/wave/config", json={"artists": ["Ария"]})
    answers["yandex"] = [song("Louna", "Мама")]
    finished(client, client.post("/api/wave/start", json={"source": "yandex"}).json["job"])
    with connect() as db:
        db.execute("UPDATE tracks SET status='not_found',updated=?", (time.time() - 4 * 86400,))
    finished(client, client.post("/api/wave/start", json={"source": "yandex"}).json["job"])
    assert sorted(row["status"] for row in client.get("/api/tracks").json) == ["not_found", "queued"]


def test_no_more_than_two_songs_per_artist(client, answers):
    answers["yandex"] = [song("Louna", f"Песня {n}") for n in range(10)]
    assert len(ask(client).get_json()["items"]) == 2


@pytest.mark.parametrize("level,first", [("known", "Известная"), ("rare", "Редкая")])
def test_level_prefers_popularity(level, first):
    merged = wave.rank([(("Ария", ""), {"deezer": [song("Известная", "Песня", 1), song("Редкая", "Песня", 0)]})], level)
    assert max(merged.values(), key=lambda item: item["score"])["artist"] == first


def test_bad_arguments_and_empty_start(client, answers):
    assert ask(client, level="x").status_code == 400
    assert ask(client, source="x").status_code == 400
    assert ask(client, limit="x").status_code == 400
    client.put("/api/wave/config", json={"artists": []})
    assert "Отметьте любимые песни" in ask(client).get_json()["error"]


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
    history = [(f"Из истории {n}", "Песня", n + 3, n) for n in range(50)]
    seeds = wave.choose_seeds(history, [(f"Из списка {n}", "") for n in range(20)])
    assert len(seeds) == wave.SEEDS and sum(title == "Песня" for _, title in seeds) == 18
    assert len({artist for artist, _ in seeds}) == wave.SEEDS == 30
    # Чего не хватает в одной части, добирается из другой.
    assert sum(title == "Песня" for _, title in wave.choose_seeds(history, [("Один", "")])) == 29
    assert sum(title == "Песня" for _, title in wave.choose_seeds(history[:3], [(f"Из списка {n}", "") for n in range(40)])) == 3
    assert not any(title for _, title in wave.choose_seeds(history, [(f"Из списка {n}", "") for n in range(30)], 0))
    assert sum(title == "Песня" for _, title in wave.choose_seeds(history, [("Один", "")], 0)) == 29


def test_rarely_played_songs_are_not_frequent():
    names = [(f"Из списка {n}", "") for n in range(40)]
    rare = [(f"Из истории {n}", "Песня", 2, n) for n in range(50)]
    # Места частых песен остаются пустыми, недавние и случайные из истории на месте.
    seeds = wave.choose_seeds(rare, names)
    assert sum(title == "Песня" for _, title in seeds) == 12 and len(seeds) == 24
    # Из трёх частых заняты три места, и хотя бы одну из них не взяли другие части.
    frequent = [(f"Частая {n}", "Песня", 3, 0) for n in range(3)]
    assert 24 <= len(wave.choose_seeds(rare + frequent, names)) <= 27


def test_first_tracks_come_early_and_rest_after_all_answers(client, monkeypatch):
    client.put("/api/wave/config", json={"artists": [f"Точка {n}" for n in range(12)]})
    release, asked = threading.Event(), []

    def similar(source, artist, title, pick):
        asked.append(artist)
        if len(asked) > 6:
            release.wait(10)
        return [song(f"{source} {artist} {n}", "Песня") for n in range(5)]
    monkeypatch.setattr(sources, "similar", similar)
    job = client.post("/api/wave/start", json={"limit": 15, "source": "deezer"}).json["job"]
    try:
        assert len(queued(client, wave.QUICK)) == wave.QUICK
        threading.Event().wait(.1)
        assert len(client.get("/api/tracks").json) == wave.QUICK
    finally:
        release.set()
    items = finished(client, job)["items"]
    # Остальные треки сначала берутся от точек, которых в списке ещё нет.
    assert len(items) == 15 and len({item["source"] for item in items}) == 12


def test_refill_waits_for_all_answers(client, monkeypatch):
    client.put("/api/wave/config", json={"artists": [f"Точка {n}" for n in range(9)]})
    release, calls = threading.Event(), []

    def similar(source, artist, title, pick):
        calls.append(artist)
        if len(calls) > 4:
            release.wait(10)
        return [song(f"{artist} {n}", "Песня") for n in range(5)]
    monkeypatch.setattr(sources, "similar", similar)
    job, _ = wave.start(6, "known", "deezer", quick=0)
    threading.Event().wait(.2)
    assert client.get("/api/tracks").json == []
    release.set()
    assert len(finished(client, job)["items"]) == 6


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
    assert [(item["artist"], item["title"]) for item in found] == [("Чёрный Обелиск", "Человек")]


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


@pytest.mark.parametrize("channel,title,expected", [
    ("Мельница", "Мельница: Дорога сна", ("Мельница", "Дорога сна")),
    ("Канал", "Ария - Беспечный ангел | Official Video 2012", ("Ария", "Беспечный ангел")),
    ("My Chemical Romance", "Mama / OFFICIAL VIDEO / 2012", ("My Chemical Romance", "Mama")),
    ("Канал", "Йорш – Анархия feat. Кто-то #панк", ("Йорш", "Анархия")),
    ("Канал", "Manntra - Heathens (Official Lyric Video (HD))", ("Manntra", "Heathens")),
    ("Queen", "Radio Ga Ga (Official Video)", ("Queen", "Radio Ga Ga")),
    ("AC/DC", "AC/DC - T.N.T.", ("AC/DC", "T.N.T")),
    ("Smash Mouth", "Video", ("Smash Mouth", "Video")),
    ("Канал", "Лучшие песни ♥ сборник", ("", ""))])
def test_clip_titles_are_cleaned(channel, title, expected):
    clip = {"videoType": "MUSIC_VIDEO_TYPE_UGC", "artists": [{"name": channel}], "title": title}
    assert sources.youtube_track(clip) == expected


def test_popular_songs_of_artist_come_from_youtube(monkeypatch):
    class Client:
        def search(self, text, filter):
            assert (text, filter) == ("Ария", "songs")
            return [{"title": title, "artists": [{"name": name}]} for title, name in
                    (("Штиль", "Ария"), ("Чужая", "Кипелов"), ("Осколок льда (Live)", "Ария"), ("Потерянный рай", "Ария"))]
    monkeypatch.setattr(sources, "youtube", Client)
    assert sources.youtube_popular("Ария") == ["Штиль", "Потерянный рай"]


def test_navidrome_history(monkeypatch):
    monkeypatch.setattr(wave.navidrome, "configured", lambda: True)
    monkeypatch.setattr(wave.navidrome, "connection", lambda: ("http://music", "me", "secret"))
    asked = []

    def request(method, url, json=None, params=None, headers=None, **kwargs):
        asked.append((method, url, (params or {}).get("_sort")))
        response = requests.Response()
        response.status_code = 200
        if url.endswith("/auth/login"):
            answer = {"token": "t"} if json == {"username": "me", "password": "secret"} else {}
        else:
            assert headers == {"X-ND-Authorization": "Bearer t"} and params["_order"] == "DESC"
            answer = [{"id": "1", "artist": "Ария", "title": "Штиль", "playCount": 3, "playDate": "2025-12-31T12:00:00.123Z"},
                      {"id": "2", "artist": "Ария", "title": "Не слушал"}]
        response._content = requests.compat.json.dumps(answer).encode()
        return response
    monkeypatch.setattr(requests, "request", request)
    replies = {"getStarred2": {"starred2": {"song": [{"artist": "Queen", "title": "Mustapha"}]}}}
    monkeypatch.setattr(wave.navidrome, "navidrome_call", lambda method, **params: replies[method])
    songs = {row[1]: row for row in wave.navidrome_history()}
    assert set(songs) == {"Штиль", "Mustapha"}
    assert sorted(asked, key=str) == [("GET", "http://music/api/song", "playCount"), ("GET", "http://music/api/song", "playDate"),
                                      ("POST", "http://music/auth/login", None)]
    assert songs["Штиль"][2] == 3 and abs(songs["Штиль"][3] - time.mktime((2025, 12, 31, 12, 0, 0, 0, 0, -1))) < 7200


def reply(monkeypatch, answer):
    """Подменить сеть: answer(url, params) возвращает разобранный JSON. Запоминает адреса."""
    asked = []

    def get(url, params=None, **kwargs):
        asked.append(url)
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(answer(url, params or {})).encode()
        return response
    monkeypatch.setattr(requests, "get", get)
    return asked


def test_deezer_takes_popular_songs_of_nearest_artists(monkeypatch, client):
    def answer(url, params):
        if url.endswith("/search/artist"):
            return {"data": [{"id": 1, "name": params["q"], "nb_fan": 9}]}
        if url.endswith("/related"):
            return {"data": [{"id": 100 + n, "name": f"Группа {n}"} for n in range(20)]}
        name = f"Группа {int(url.split('/')[-2]) - 100}"
        return {"data": [{"title": f"Песня {n}", "artist": {"name": name}, "link": "", "rank": 99 - n} for n in range(15)]}
    asked = reply(monkeypatch, answer)
    found = sources.similar("deezer", "Ария", "", None)
    assert [item["artist"] for item in found[:8]] == [f"Группа {n}" for n in range(8)]
    assert len(found) == 32 and {item["popularity"] for item in found} == {99, 98, 97, 96}
    assert len(asked) == 10
    assert sources.similar("deezer", "Ария", "", None) == found
    assert len(asked) == 10  # Второй раз — из памяти.


def test_slow_reserve_is_skipped(client, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(wave, "RESERVE_WAIT", .3)

    def similar(source, artist, title, pick):
        if source == "youtube":
            release.wait(5)
            return []
        return [] if source == "yandex" else [song(f"{artist} {n}", source) for n in range(8)]
    monkeypatch.setattr(sources, "similar", similar)
    result = ask(client, limit=10).get_json()
    release.set()
    assert len(result["items"]) == 10 and result["seconds"] < 3


def test_history_share_is_adjustable(client, answers):
    client.post("/api/wave/history", json={"text": "\n".join(f"Из истории {n} - Песня" for n in range(20) for _ in range(3))})
    answers["yandex"] = [song(f"Группа {n}", "Песня") for n in range(8)]
    client.put("/api/wave/config", json={"artists": [f"Из списка {n}" for n in range(30)]})
    for share, count in ((0, 0), (1, 1), (30, 9), (50, 15)):
        assert client.put("/api/wave/config", json={"history_share": share}).status_code == 200
        assert sum("Из истории" in seed for seed in ask(client).get_json()["seeds"]) == count
    assert client.get("/api/wave/config").get_json()["history_share"] == 50
    assert len(client.get("/api/wave/config").get_json()["artists"]) == 30
    assert client.put("/api/wave/config", json={"history_share": 101}).status_code == 400


def test_progress_tells_what_is_happening(client, monkeypatch):
    seen = []

    def similar(source, artist, title, pick):
        sources.say("ищу исполнителя")
        seen.append(wave.progress("abc"))
        return [song(artist + "!", "Песня")]
    monkeypatch.setattr(sources, "similar", similar)
    assert client.get("/api/wave/progress/abc").get_json() == {}
    result = ask(client, source="deezer", job="abc").get_json()
    assert any("Deezer · " in line and "ищу исполнителя" in line for line in seen[0]["active"])
    assert "Собираю список" in [line["text"] for line in result["log"]]
    assert client.get("/api/wave/progress/abc").get_json()["active"] == []


def test_upgrade_restores_first_wave(client):
    from soulqueue.db import init_db, settings
    with connect() as db:
        db.execute("INSERT INTO wave_shown(key,shown) VALUES('x',1)")
        db.execute("PRAGMA user_version=2")
    init_db()
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM wave_shown").fetchone()[0] == 0
    assert settings()["wave_history_share"] == "0"
    client.put("/api/wave/config", json={"history_share": 60})
    init_db()
    assert settings()["wave_history_share"] == "60"  # Повторный запуск выбор не меняет.


def test_upgrade_turns_song_count_into_share(client):
    from soulqueue.db import init_db, settings
    with connect() as db:
        db.execute("INSERT INTO settings VALUES('wave_history_seeds','3')")
        db.execute("PRAGMA user_version=3")
    init_db()
    assert settings()["wave_history_share"] == "30" and "wave_history_seeds" not in settings()


def test_reserves_are_not_asked_about_every_seed(client, answers):
    client.put("/api/wave/config", json={"artists": [f"Группа {n}" for n in range(30)]})
    ask(client)
    assert {name: answers["calls"].count(name) for name in sources.NAMES} == {
        "yandex": 30, "deezer": 10, "listenbrainz": 10, "youtube": 30}
    answers["calls"].clear()
    ask(client, source="deezer")
    assert answers["calls"] == ["deezer"] * 30  # Выбранный явно источник спрашивается обо всех.


def test_navidrome_connection(client, monkeypatch):
    asked = []

    def get(url, params=None, **kwargs):
        asked.append((url, params))
        good = navidrome.hashlib.md5(("pa55w0rd" + params["s"]).encode()).hexdigest() == params["t"]
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"subsonic-response": {"status": "ok"} if good else {
            "status": "failed", "error": {"code": 40, "message": "Wrong username or password"}}}).encode()
        return response
    monkeypatch.setattr(navidrome.requests, "get", get)
    body = {"url": "http://music:4533/", "username": "me", "password": "bad"}
    assert "не принял" in client.put("/api/navidrome", json=body).get_json()["error"]
    assert client.get("/api/navidrome").get_json()["connected"] is False
    assert client.put("/api/navidrome", json={**body, "password": "pa55w0rd"}).status_code == 200
    shown = client.get("/api/navidrome").get_json()
    assert shown["connected"] and shown["url"] == "http://music:4533" and "pa55w0rd" not in json.dumps(shown)
    assert "pa55w0rd" not in client.get("/api/settings").get_data(as_text=True)
    assert client.get("/api/wave/config").get_json()["navidrome"] is True
    assert client.put("/api/navidrome", json={**body, "password": ""}).status_code == 200  # Пароль уже известен.
    count = len(asked)
    assert client.put("/api/navidrome", json={**body, "url": "http://other", "password": ""}).status_code == 400
    assert len(asked) == count  # На чужой адрес сохранённый пароль не ушёл.
    # Временное выключение сохраняет вход.
    assert client.patch("/api/navidrome", json={"enabled": False}).status_code == 200
    shown = client.get("/api/navidrome").get_json()
    assert shown["connected"] and shown["password_set"] and not shown["enabled"] and not navidrome.configured()
    config = client.get("/api/wave/config").get_json()
    assert config["navidrome_off"] and not config["navidrome"]
    assert wave.navidrome_history() == [] and len(asked) == count
    client.patch("/api/navidrome", json={"enabled": True})
    assert navidrome.configured()
    assert client.patch("/api/navidrome", json={"enabled": "да"}).status_code == 400
    client.delete("/api/navidrome")
    assert client.get("/api/navidrome").get_json()["connected"] is False


def test_forget_offers_everything_again(client, answers, add_track):
    add_track(title="Louna - Мама")
    answers["yandex"] = [song("Louna", "Мама"), *[song(f"Группа {n}", "Песня") for n in range(7)]]
    names = lambda limit=7: {item["artist"] for item in ask(client, limit=limit).get_json()["items"]}  # noqa: E731
    assert "Louna" not in names()
    assert client.post("/api/wave/forget").get_json() == {"shown": 7, "owned": 1}
    assert "Louna" in names(8)
    assert len(client.get("/api/tracks").get_json()) == 1  # Очередь не тронута.
    client.post("/api/wave/forget")
    add_track("new", title="Группа 1 - Песня", created=time.time() + 1)
    assert "Группа 1" not in names(8)  # Добавленное после снова пропускается.


def test_file_finished_after_forget_stays_forgotten(client, add_track):
    add_track(title="Louna - Мама", created=1)
    client.post("/api/wave/forget")
    with connect() as db:
        db.execute("INSERT INTO recommendation_playlists VALUES('p','П','c',1)")
        db.execute("INSERT INTO playlist_entries(playlist_id,position,path,title,track_id,created) VALUES('p',1,'a','Louna - Мама','t',?)",
                   (time.time() + 9,))
    assert wave.remember([]).banned == set()


def test_requests_do_not_share_cookies(client):
    """Cookie, выданная источником, не возвращается ему: иначе ответы Яндекса зависят от прошлых запросов."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("Cookie"))
            self.send_response(200)
            self.send_header("Set-Cookie", "yandexuid=1; Path=/")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass
    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for _ in range(3):
            sources.get_json("Тест", f"http://127.0.0.1:{server.server_port}/")
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [None] * 3


def pause():
    threading.Event().wait(.01)  # time.sleep в тестах отключён


def finished(client, job):
    for _ in range(300):
        state = client.get(f"/api/wave/progress/{job}").json
        if state.get("done"):
            return state
        pause()
    raise AssertionError("подбор не закончился")


@pytest.fixture
def slow_seeds(client, monkeypatch):
    """Каждая отправная точка отвечает, только когда разрешит тест."""
    client.put("/api/wave/config", json={"artists": ["Первый", "Второй"]})
    gates = {name: threading.Event() for name in ("Первый", "Второй")}

    def similar(source, artist, title, pick):
        assert gates[artist].wait(5)
        return [song(f"{artist}-{n}", f"Песня {n}", n) for n in range(10)]
    monkeypatch.setattr(sources, "similar", similar)
    yield gates
    for gate in gates.values():
        gate.set()


def queued(client, count):
    for _ in range(300):
        rows = client.get("/api/tracks").json
        if len(rows) >= count:
            return rows
        pause()
    raise AssertionError(f"в очереди {len(rows)}")


def test_first_answers_are_queued_before_the_rest(client, slow_seeds):
    reply = client.post("/api/wave/start", json={"limit": 6, "source": "yandex"})
    job = reply.json["job"]
    assert reply.status_code == 202 and reply.json["started"]
    slow_seeds["Первый"].set()
    rows = queued(client, 3)
    assert len(rows) == 3 and all(row["title"].startswith("Первый") and row["download_enabled"] for row in rows)
    again = client.post("/api/wave/start", json={})
    assert (again.json["job"], again.json["started"]) == (job, False)
    assert client.get("/api/wave/config").json["running"] == job
    slow_seeds["Второй"].set()
    state = finished(client, job)
    assert len(state["items"]) == 6 and state["result"]["seconds"] >= 0 and not state["error"]
    with connect() as db:
        batches = db.execute("SELECT DISTINCT batch_id,created FROM tracks WHERE playlist_id='my_wave'").fetchall()
        assert len(batches) == 1  # Для очереди это один список: «Ускорить начало» действует один раз.
        assert db.execute("SELECT COUNT(*) FROM recommendation_items").fetchone()[0] == 6
        assert db.execute("SELECT COUNT(*) FROM wave_shown").fetchone()[0] == 6
    assert client.get("/api/wave/config").json["running"] is None


def test_search_only_and_shortage_is_filled_from_other_seeds(client, answers):
    client.put("/api/wave/config", json={"artists": ["А", "Б", "В"]})
    answers["yandex"] = [song(f"Группа {n}", f"Песня {n}") for n in range(8)] + [song("Группа 1", f"Ещё {n}") for n in range(5)]
    job = client.post("/api/wave/start", json={"limit": 9, "source": "yandex", "download": False}).json["job"]
    state = finished(client, job)
    names = [item["artist"] for item in state["items"]]
    assert len(names) == 9 and max(names.count(name) for name in names) == 2
    assert {row["download_enabled"] for row in client.get("/api/tracks").json} == {0}


def test_stopping_queue_stops_the_run(client, slow_seeds):
    job = client.post("/api/wave/start", json={"limit": 6, "source": "yandex"}).json["job"]
    slow_seeds["Первый"].set()
    queued(client, 3)
    client.post("/api/tracks/stop-clear")
    slow_seeds["Второй"].set()
    finished(client, job)
    assert client.get("/api/tracks").json == [] and client.get("/api/tracks/summary").json["paused"]


def test_run_errors_are_reported(client, answers):
    assert client.post("/api/wave/start", json={"level": "x"}).status_code == 400
    client.put("/api/wave/config", json={"artists": []})
    state = finished(client, client.post("/api/wave/start", json={}).json["job"])
    assert "Отметьте любимые песни" in state["error"]
    assert client.get("/api/wave/config").json["running"] is None


def test_every_offered_variant_is_explained(client, answers, add_track):
    add_track(title="Louna - Мама")
    client.put("/api/wave/config", json={"artists": ["Ария", "Queen"]})
    answers["youtube"] = [song("Louna", "Мама"), *[song("Кипелов", f"Песня {n}") for n in range(3)],
                          *[song(f"Группа {n}", "Песня") for n in range(5)]]
    result = ask(client, limit=4, source="youtube", job="one").get_json()
    items = client.get("/api/wave/variants/one").get_json()["items"]
    assert result["variants"] == len(items) == 9
    found = {(item["artist"], item["title"]): item["outcome"] for item in items}
    assert found["Louna", "Мама"] == "owned"
    chosen = {(item["artist"], item["title"]) for item in result["items"]}
    assert {key for key, outcome in found.items() if outcome == "chosen"} == chosen
    assert all(set(item["seeds"]) == {"Ария", "Queen"} and item["sources"] == ["YouTube Music"] and item["reason"] for item in items)
    assert client.get("/api/wave/variants/unknown").status_code == 404


def test_variants_of_immediate_run(client, answers):
    client.put("/api/wave/config", json={"artists": ["Ария"]})
    answers["yandex"] = [song("Louna", f"Песня {n}") for n in range(4)]
    job = client.post("/api/wave/start", json={"source": "yandex"}).json["job"]
    state = finished(client, job)
    outcomes = [item["outcome"] for item in client.get(f"/api/wave/variants/{job}").json["items"]]
    assert outcomes == ["chosen"] * 2 + ["artist"] * 2 and state["result"]["variants"] == 4


def test_full_log_follows_tracks_to_the_end(client, answers, add_track, slskd):
    from soulqueue.db import update_track
    client.put("/api/wave/config", json={"artists": ["Ария"]})
    answers["yandex"] = [song("Louna", "Мама")]
    finished(client, client.post("/api/wave/start", json={"source": "yandex"}).json["job"])
    track = client.get("/api/tracks").json[0]["id"]
    add_track("other", title="Чужой - Трек")
    update_track("other", status="searching", result="Запрос")
    update_track(track, status="found", result="Ответили", username="peer", filename="a\\b.mp3")
    update_track(track, status="downloading", result="InProgress", download_percent=1)
    update_track(track, status="downloading", result="InProgress", download_percent=50)  # Проценты лог не засоряют.
    update_track(track, status="download_error", result="Сбой", error="нет связи")
    client.delete(f"/api/tracks/{track}")
    entries = client.get("/api/wave/log").json["entries"]
    assert any("Louna — Мама" in row["text"] for row in entries if not row["status"])
    # Треки не из волны пишутся в тот же лог.
    assert [(row["status"], row["text"]) for row in entries if row["track"] == "Чужой - Трек"] == [
        ("queued", "Добавлено в очередь: найти и скачать"), ("searching", "Запрос")]
    assert [(row["status"], row["text"]) for row in entries if row["track"] == "Louna - Мама"] == [
        ("queued", "Добавлено в очередь: найти и скачать"), ("found", "Ответили · файл у peer: a\\b.mp3"), ("downloading", "InProgress"),
        ("download_error", "Сбой · ошибка: нет связи"), ("download_error", "Удалено из очереди")]
    ask(client, source="yandex")
    assert not any(row["status"] for row in client.get("/api/wave/log").json["entries"])  # Новый подбор начинает лог заново.


def test_history_log_outlives_runs_and_logs_are_cleared_separately(client, answers):
    from soulqueue.db import init_db
    log = lambda: client.get("/api/wave/log").json["entries"]  # noqa: E731
    history = lambda query="": client.get("/api/wave/log/history" + query).json  # noqa: E731
    answers["yandex"] = [song("Louna", "Мама")]
    ask(client, source="yandex")
    first = {row["id"] for row in log()}
    ask(client, source="yandex")
    init_db()  # Перезапуск и обновление лог не трогают.
    second = {row["id"] for row in log()}
    assert first and second and not first & second
    assert {row["id"] for row in history()["entries"]} == first | second and not history()["more"]
    assert client.delete("/api/wave/log").status_code == 200
    assert log() == [] and len(history()["entries"]) == len(first | second)
    ask(client, source="yandex")
    third = {row["id"] for row in log()}
    client.delete("/api/wave/log/history")
    assert history()["entries"] == [] and {row["id"] for row in log()} == third
    client.delete("/api/wave/log")
    with connect() as db:
        assert db.execute("SELECT COUNT(*) FROM wave_log").fetchone()[0] == 0  # Ненужные обоим строки не копятся.
    ask(client, source="yandex")
    assert log() and len(history()["entries"]) == len(log())
    assert "wave_log_from" not in client.get("/api/settings").json


def test_history_log_is_read_by_pages(client):
    with connect() as db:
        db.executemany("INSERT INTO wave_log(at,text) VALUES(1,?)", [(str(n),) for n in range(wave.LOG_PAGE + 3)])
    page = client.get("/api/wave/log/history").json
    assert page["more"] and len(page["entries"]) == wave.LOG_PAGE and page["entries"][0]["text"] == str(wave.LOG_PAGE + 2)
    rest = client.get(f"/api/wave/log/history?before={page['entries'][-1]['id']}").json
    assert [row["text"] for row in rest["entries"]] == ["2", "1", "0"] and not rest["more"]


# Все источники сразу

def series(prefix, count=60, **extra):
    return [song(f"{prefix} {n}", "Песня", **extra) for n in range(count)]


def by_source(items):
    counts = {}
    for item in items:
        name = item["artist"].split()[0]
        counts[name] = counts.get(name, 0) + 1
    return counts


def four(answers):
    answers.update(yandex=series("Я"), deezer=series("Д"), listenbrainz=series("Л"), youtube=series("Ю"))


def test_split_keeps_total():
    assert wave.split(25, {"a": 25, "b": 25, "c": 25, "d": 25}) == {"a": 7, "b": 6, "c": 6, "d": 6}
    assert wave.split(10, {"a": 1, "b": 0, "c": 2}) == {"a": 3, "b": 0, "c": 7}
    assert wave.split(0, {"a": 1}) == {"a": 0} and wave.split(5, {}) == {}


@pytest.mark.parametrize("path", ["recommendations", "start"])
def test_all_sources_follow_shares(client, answers, path):
    four(answers)
    body = {"limit": 20, "source": "all", "source_shares": {"yandex": 50, "deezer": 30, "listenbrainz": 0, "youtube": 20}}
    reply = client.post(f"/api/wave/{path}", json=body).json
    items = reply["items"] if path == "recommendations" else finished(client, reply["job"])["items"]
    assert by_source(items) == {"Я": 10, "Д": 6, "Ю": 4}
    assert "listenbrainz" not in answers["calls"]


@pytest.mark.parametrize("path", ["recommendations", "start"])
def test_shortage_is_shared_by_other_sources(client, answers, path):
    four(answers)
    answers["yandex"] = sources.SourceError("отказ", refused=True)
    answers["deezer"] = series("Д", 2)
    reply = client.post(f"/api/wave/{path}", json={"limit": 20, "source": "all"}).json
    items = reply["items"] if path == "recommendations" else finished(client, reply["job"])["items"]
    assert by_source(items) == {"Д": 2, "Л": 9, "Ю": 9}


def test_any_source_is_queued_without_waiting_for_others(client, monkeypatch):
    release = threading.Event()

    def similar(source, artist, title, pick):
        if source != "listenbrainz":
            release.wait(10)
        return series({"yandex": "Я", "deezer": "Д", "listenbrainz": "Л", "youtube": "Ю"}[source])
    monkeypatch.setattr(sources, "similar", similar)
    job = client.post("/api/wave/start", json={"limit": 8, "source": "all"}).json["job"]
    try:
        # Быстрый источник не ждёт остальных, но и не забирает их долю.
        rows = queued(client, 2)
        assert len(rows) == 2 and all(row["title"].startswith("Л ") for row in rows)
    finally:
        release.set()
    assert by_source(finished(client, job)["items"]) == {"Я": 2, "Д": 2, "Л": 2, "Ю": 2}


def test_all_sources_repeat_shown(client, answers):
    answers["youtube"] = [song("Эпидемия", "Песня")]
    answers["deezer"] = series("Д", 3)
    for _ in range(2):  # Во второй раз свежего нет, повторяется показанное.
        assert {item["artist"] for item in ask(client, source="all").json["items"]} == {"Эпидемия", "Д 0", "Д 1", "Д 2"}


def test_all_sources_respect_artist_limit(client, answers):
    for name in sources.NAMES:
        answers[name] = [song("Louna", f"{name} {n}") for n in range(9)]
    assert len(ask(client, source="all").json["items"]) == 2


def test_source_shares_are_saved_and_checked(client, answers):
    assert client.get("/api/wave/config").json["source_shares"] == {"yandex": 25, "deezer": 25, "listenbrainz": 25, "youtube": 25}
    saved = client.put("/api/wave/config", json={"source_shares": {"yandex": 30, "deezer": 10}}).json
    assert saved["source_shares"] == {"yandex": 75, "deezer": 25, "listenbrainz": 0, "youtube": 0}
    client.put("/api/wave/config", json={"artists": ["Ария"]})
    assert client.get("/api/wave/config").json["source_shares"]["yandex"] == 75
    for bad in ({}, [], None, {"yandex": 0}, {"yandex": 101}, {"yandex": -1, "deezer": 9}, {"x": 1}, {"yandex": "x"}):
        assert client.put("/api/wave/config", json={"source_shares": bad}).status_code == 400
    assert ask(client, source="all", source_shares={"x": 1}).status_code == 400


@pytest.mark.parametrize("error,reason", [
    (requests.ConnectionError("NameResolutionError: Failed to resolve"), "DNS"),
    (requests.exceptions.SSLError("SSL: UNEXPECTED_EOF_WHILE_READING"), "защищённого"),
    (requests.ConnectionError("Connection refused"), "не принимает"),
    (requests.ConnectionError("Connection aborted.", ConnectionResetError(104, "Connection reset by peer")), "оборвано"),
])
def test_lost_connection_is_explained(client, monkeypatch, error, reason):
    def get(*args, **kwargs):
        raise error
    monkeypatch.setattr(requests, "get", get)
    client.put("/api/wave/config", json={"artists": ["Ария"]})
    result = ask(client, source="yandex").json
    assert reason in result["sources"][0]["error"]
    assert any("сбой соединения" in row["text"] for row in client.get("/api/wave/log").json["entries"])


def test_exclusions_say_why_and_until_when(client, answers, add_track):
    now = time.time()
    add_track("a", title="Louna - Мама", status="not_found", created=now - 2 * 86400, updated=now - 2 * 86400)
    add_track("b", title="Ария - Штиль", status="queued", created=now)
    client.post("/api/wave/history", json={"text": json.dumps([
        {"artist": "Кипелов", "track": "Я свободен", "listened_at": now - 9.5 * 86400},
        {"artist": "Пилот", "track": "Сибирь", "listened_at": now - 20 * 86400}])})
    answers["yandex"] = [song("Группа", "Показанная")]
    ask(client, limit=1)
    data = client.get("/api/wave/exclusions").get_json()
    found = {item["artist"]: item for item in data["items"]}
    assert {name: (item["reason"], item["limit"]) for name, item in found.items()} == {
        "Louna": ("missing", "early"), "Ария": ("held", "banned"), "Кипелов": ("heard", "lowered"), "Группа": ("shown", "early")}
    assert found["Кипелов"]["percent"] == 60 and found["Кипелов"]["back"] is None
    assert found["Louna"]["back"] == pytest.approx(now + 86400, abs=5) and found["Louna"]["free"] == pytest.approx(now + 12 * 86400, abs=5)
    assert found["Группа"]["title"] == "Показанная"
    assert {group["id"]: group["count"] for group in data["groups"]} == {"held": 1, "shown": 1, "missing": 1, "unheard": 0, "heard": 1, "skipped": 0}
    only = client.get("/api/wave/exclusions?q=СВОБОД").get_json()
    assert [item["artist"] for item in only["items"]] == ["Кипелов"] and only["every"] == 4
    client.post("/api/wave/forget")
    # Прослушанное остаётся: оно известно из истории, а не из памяти сервиса.
    assert [item["artist"] for item in client.get("/api/wave/exclusions").get_json()["items"]] == ["Кипелов"]


def test_shown_before_names_were_stored(client):
    with connect() as db:
        db.execute("INSERT INTO wave_shown(key,shown) VALUES(?,?)", (sources.track_key("Louna", "Мама"), time.time()))
    assert client.get("/api/wave/exclusions").get_json()["items"][0]["reason"] == "shown"


def test_every_wave_is_described_in_one_table(client):
    kinds = client.get("/api/wave/config").get_json()["kinds"]
    assert [kind["kind"] for kind in kinds] == ["wave", "starred", "precise", "track", "artist", "tag", "artists"] == [*(item["kind"] for item in wave.catalog()), "artists"]
    assert {kind["kind"]: kind["asks"] for kind in kinds}["track"] == ["artist", "title"]


def test_new_kind_needs_only_a_description(client, answers, monkeypatch):
    kind = wave.Kind("night", "Ночная", "", "", "now", lambda ask: wave.Start([("Пилот", "Сибирь")]))
    monkeypatch.setitem(wave.KINDS, "night", kind)
    answers["yandex"] = [song("Группа", "Песня")]
    result = ask(client, about={"kind": "night"}).get_json()
    assert [item["artist"] for item in result["items"]] == ["Группа"] and result["seeds"] == ["Пилот — Сибирь"]
    assert "night" in [item["kind"] for item in wave.catalog()]
