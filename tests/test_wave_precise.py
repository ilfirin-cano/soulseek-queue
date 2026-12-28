"""Точная волна: от любимого и часто прослушанного."""
import json
import random

import pytest
import requests

from soulqueue import lastfm, navidrome, playlists, wave, wave_sources as sources
from soulqueue.db import connect, save_settings
from test_wave import answers, ask, clean, finished, song  # noqa: F401
from test_wave_request import starred

PRECISE = {"kind": "precise"}


@pytest.fixture(autouse=True)
def no_own_songs(monkeypatch):
    monkeypatch.setattr(sources, "own_songs", lambda source, artist, count=50: [])


def heard(client, **plays):
    rows = [{"artist": artist, "track": "Песня", "listened_at": 1000 + n} for artist, count in plays.items() for n in range(count)]
    client.post("/api/wave/history", json={"text": json.dumps(rows)})


def test_seeds_are_starred_and_played_more_than_six_times(client, answers, monkeypatch):  # noqa: F811
    client.put("/api/wave/config", json={"artists": ["Из списка"], "history_share": 0})
    heard(client, Часто=7, Шесть=6)
    starred(monkeypatch, {"song": [{"artist": "Кино", "title": "Ночь"}], "artist": [{"name": "Алиса"}], "album": [{"id": "a"}]})
    answers["youtube"] = [song("Новая", "Песня"), song("Часто", "Песня"), song("Кино", "Ночь")]
    result = ask(client, about=PRECISE).get_json()
    assert set(result["seeds"]) == {"Часто — Песня", "Кино — Ночь"}
    assert [item["artist"] for item in result["items"]] == ["Новая"]   # Сами любимые песни не предлагаются.
    assert set(answers["calls"]) == set(sources.NAMES)


def test_it_needs_loved_songs(client, answers, monkeypatch):  # noqa: F811
    heard(client, Шесть=6)
    assert "больше 6 раз" in ask(client, about=PRECISE).json["error"]
    monkeypatch.setattr(navidrome, "configured", lambda: True)
    monkeypatch.setattr(navidrome, "played_songs", lambda count: [])

    def broken(*args, **kwargs):
        raise RuntimeError("нет связи")
    monkeypatch.setattr(navidrome, "navidrome_call", broken)
    assert "нет связи" in ask(client, about=PRECISE).json["error"]
    heard(client, Часто=7)
    answers["youtube"] = [song("Новая", "Песня")]
    assert ask(client, about=PRECISE).get_json()["seeds"] == ["Часто — Песня"]


def test_common_advice_wins(monkeypatch):
    monkeypatch.setattr(random, "uniform", lambda low, high: 1)
    def advice(source, *names):
        return {source: [song(name, "Песня", 10 - place) for place, name in enumerate(names)]}
    results = [(("А", "1"), advice("youtube", "Первый", "Общий")), (("Б", "1"), advice("listenbrainz", "Другой", "Общий")),
               (("В", "1"), advice("deezer", "Популярный", "Последний"))]
    score = {item["artist"]: item["score"] for item in wave.rank(results, "mixed", exact=True).values()}
    assert score["Общий"] > 2 * score["Первый"] > 2 * score["Популярный"] == 2 * score["Последний"]
    # Известность не может перевесить близость.
    known = {item["artist"]: item["score"] for item in wave.rank(results, "known", exact=True).values()}
    assert known["Первый"] > known["Популярный"] and known["Популярный"] < 1.3 * known["Последний"]


def test_tastes_share_the_list(client, answers, monkeypatch):  # noqa: F811
    heard(client, А=7, Б=7, В=7)

    def similar(source, artist, title, pick):
        # Об «А» все источники согласны, об остальных отвечает один.
        return [song(f"{artist}>{n}", "Песня") for n in range(9)] if artist == "А" or source == "youtube" else []
    monkeypatch.setattr(sources, "similar", similar)
    found = [item["artist"][0] for item in ask(client, about=PRECISE, limit=9).get_json()["items"]]
    assert {name: found.count(name) for name in "АБВ"} == {"А": 3, "Б": 3, "В": 3}


def test_unheard_songs_of_loved_artists_are_mixed_in(client, answers, monkeypatch):  # noqa: F811
    heard(client, Кино=7, Алиса=7)
    monkeypatch.setattr(sources, "own_songs", lambda source, artist, count=50: [song(artist, "Песня"), song(artist, "Незнакомая")])
    answers["youtube"] = [song(f"Группа {n}", "Песня") for n in range(20)]
    items = ask(client, about=PRECISE, limit=8).get_json()["items"]
    own = [(place, item["title"]) for place, item in enumerate(items) if item["source"].startswith("Песня исполнителя")]
    assert own == [(0, "Незнакомая"), (4, "Незнакомая")] and len(items) == 8


def test_skipped_artists_come_less_often(client):
    with connect() as db:
        db.execute("INSERT INTO recommendation_playlists VALUES('my_wave','Моя волна','wave',1)")
        for n, (artist, column) in enumerate([("Мимо", "skipped_at")] * 3 + [("Поровну", "skipped_at"), ("Поровну", "heard_at")]):
            db.execute(f"""INSERT INTO playlist_entries(playlist_id,position,path,title,created,removed_at,{column})
                VALUES('my_wave',?,?,?,1,2,2)""", (n, str(n), f"{artist} - Песня {n}"))
    assert wave.disliked_artists() == {sources.norm("Мимо"): pytest.approx(.4)}


def test_lastfm_is_asked_only_with_a_key(client, answers, monkeypatch):  # noqa: F811
    heard(client, Кино=7)
    answers["lastfm"] = [song("Новая", "Песня", match=.9)]
    ask(client, about=PRECISE)
    assert "lastfm" not in answers["calls"]
    save_settings({"lastfm_api_key": "ключ"})
    assert "Last.fm" in ask(client, about=PRECISE).get_json()["items"][0]["source"]
    answers["calls"].clear()
    ask(client, source="all")
    assert "lastfm" not in answers["calls"]


def test_lastfm_answers(monkeypatch):
    rows = [{"name": "Мама", "artist": {"name": "Louna"}, "match": "0.5", "url": "u"}, {"name": "Мама (cover)", "artist": {"name": "X"}}]
    monkeypatch.setattr(lastfm, "lastfm_call", lambda method, params: {"similartracks": {"track": rows}})
    assert sources.lastfm_similar("Кино", "Ночь", None) == [
        {"artist": "Louna", "title": "Мама", "popularity": None, "url": "u", "match": .5}]
    response = requests.Response()
    response.status_code = 403

    def fails(error):
        def call(method, params):
            raise error
        monkeypatch.setattr(lastfm, "lastfm_call", call)
        return sources.lastfm_similar("Кино", "Другая", None)
    assert fails(ValueError("Last.fm (6): Track not found")) == []
    for error, refused in ((ValueError("Last.fm (10): Invalid API key"), True), (requests.HTTPError(response=response), True),
                           (requests.ConnectionError("x"), False)):
        with pytest.raises(sources.SourceError) as caught:
            fails(error)
        assert caught.value.refused is refused


def test_continuation_goes_from_loved_songs_only(client, answers):  # noqa: F811
    heard(client, Кино=7)
    answers["youtube"] = [song(f"Группа {n}", "Песня") for n in range(30)]
    key = finished(client, client.post("/api/wave/start", json={"about": PRECISE, "limit": 5}).json["job"]) and playlists.request_wave()[0]
    job = wave.Job(PRECISE)
    result = wave.recommend(5, about=PRECISE, job=job, recent=[("Прослушанная", "Песня")])
    assert key and result["seeds"] == ["Кино — Песня"] and len(result["items"]) == 5
