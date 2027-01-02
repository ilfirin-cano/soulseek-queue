"""Избранное в «Моей волне», общие настройки подбора и настройки отдельных волн."""
import time

import pytest

from soulqueue import autofill, navidrome, playlists, prefs, wave
from soulqueue import wave_sources as sources
from soulqueue.db import as_person, connect, save_settings, settings
from test_autofill import clean as quiet, fill, orders, plays, songs  # noqa: F401
from test_people import masha, server  # noqa: F401
from test_wave import answers, ask, clean, song  # noqa: F401
from test_wave_request import starred


@pytest.fixture
def api(client):
    headers = {"X-API-Key": client.post("/api/access-key").json["key"]}

    def call(method, path, body=None, key=None):
        return client.open(f"/api/v1{path}", method=method, json=body, headers={"X-API-Key": key} if key else headers)
    return call


def listened(client, *tracks):
    client.post("/api/wave/history", json={"text": "\n".join(f"{artist} - {title}" for artist, title in tracks for _ in range(3))})


def values(answer):
    return {row["id"]: row["value"] for row in answer.json["settings"]}


def test_my_wave_mixes_plays_with_favourites(client, answers, monkeypatch):  # noqa: F811
    loved = [{"artist": f"Любимая {n}", "title": "Песня"} for n in range(20)]
    starred(monkeypatch, {"song": loved, "artist": [{"name": f"Исполнитель {n}"} for n in range(20)]})
    # Любимые песни, которые к тому же слушают, в долю прослушиваний не входят.
    listened(client, *[(f"Из истории {n}", "Песня") for n in range(100)], *[(row["artist"], row["title"]) for row in loved])
    client.put("/api/wave/config", json={"artists": ["Из списка"]})
    for share, count in ((60, 18), (0, 0), (100, 30)):
        client.put("/api/wave/config", json={"history_share": share})
        seeds = ask(client).json["seeds"]
        assert len(seeds) == 30 and sum("Из истории" in seed for seed in seeds) == count
        assert "Из списка" not in seeds


def test_favourites_of_few_artists_keep_their_share(client, answers, monkeypatch):  # noqa: F811
    starred(monkeypatch, {"song": [{"artist": "Кино", "title": f"Песня {n}"} for n in range(30)]})
    listened(client, *[(f"Из истории {n}", "Песня") for n in range(30)])
    seeds = ask(client).json["seeds"]
    assert sum("Кино" in seed for seed in seeds) == 12 and len(set(seeds)) == 30


def test_one_part_is_enough_and_nothing_at_all_is_explained(client, answers, monkeypatch):  # noqa: F811
    starred(monkeypatch, {})
    assert ask(client).json["error"] == "Отметьте любимые песни или послушайте что-нибудь."
    listened(client, ("Ария", "Штиль"))
    client.put("/api/wave/config", json={"history_share": 0})
    assert ask(client).json["seeds"] == ["Ария — Штиль"]

    def broken(method, **params):
        raise RuntimeError("нет связи")
    monkeypatch.setattr(navidrome, "navidrome_call", broken)
    wave.navidrome_cache.clear()
    assert ask(client).json["seeds"] == ["Ария — Штиль"]


def test_list_of_artists_is_a_trial_wave_of_the_web_only(client, answers, monkeypatch, api):  # noqa: F811
    starred(monkeypatch, {"song": [{"artist": "Кино", "title": "Ночь"}]})
    answers["yandex"] = [song("Новая", "Песня")]
    client.put("/api/wave/config", json={"artists": ["Алиса", "ДДТ"]})
    result = ask(client, about={"kind": "artists"}).json
    assert set(result["seeds"]) == {"Алиса", "ДДТ"} and result["playlist"]["playlist_id"] == "wave_artists"
    assert "artists" not in [item["kind"] for item in api("GET", "/waves").json["waves"]]
    assert api("PUT", "/waves/artists", {"level": "rare"}).status_code == 400


def test_known_songs_are_recognized_at_any_share(client, answers):  # noqa: F811
    listened(client, ("Ария", "Штиль"))
    answers["yandex"] = [song("Ария", "Штиль"), *[song(f"Группа {n}", "Песня") for n in range(3)]]
    client.put("/api/wave/config", json={"history_share": 0})
    about = {"kind": "track", "artist": "Кино", "title": "Ночь"}
    with connect() as db:
        db.execute("UPDATE wave_history SET last_played=?", (time.time() - 30 * 86400,))
    assert "Ария" in [item["artist"] for item in ask(client, about=about, source="yandex").json["items"]]
    wave.forget()
    save_settings({"wave_familiar": 0})
    result = ask(client, about=about, source="yandex", job="new").json
    assert sorted(item["artist"] for item in result["items"]) == ["Группа 0", "Группа 1", "Группа 2"]
    offered = client.get("/api/wave/variants/new").json["items"]
    assert {row["title"]: row["outcome"] for row in offered}["Штиль"] == "familiar"


@pytest.mark.parametrize("percent,places", [(25, [0, 4, 8]), (50, [0, 2, 4, 6, 8, 10]), (0, [])])
def test_share_of_the_artists_own_songs(client, answers, monkeypatch, percent, places):  # noqa: F811
    monkeypatch.setattr(sources, "own_songs", lambda source, artist, count=50: [song(artist, f"Своя {n}", 100 - n) for n in range(20)])
    answers["yandex"] = [song(f"Группа {n}", "Песня") for n in range(20)]
    save_settings({"wave_own_share": percent})
    items = ask(client, about={"kind": "artist", "artist": "Кино"}, limit=12, source="yandex").json["items"]
    assert len(items) == 12 and [n for n, item in enumerate(items) if item["artist"] == "Кино"] == places


def test_settings_describe_themselves_and_change_together(client, api):
    answer = api("GET", "/settings")
    assert values(answer) == {"stock": 10, "history_share": 60, "familiar": 33, "unheard": 25, "slots": 5,
                              "source_shares": {"yandex": 25, "deezer": 25, "listenbrainz": 25, "youtube": 25}}
    assert answer.json["editable"] and all(row["title"] and row["hint"] and "default" in row for row in answer.json["settings"])
    changed = api("PATCH", "/settings", {"stock": 50, "source_shares": {"yandex": 30, "deezer": 10}})
    assert values(changed)["stock"] == 50 and values(changed)["source_shares"] == {"yandex": 75, "deezer": 25, "listenbrainz": 0, "youtube": 0}
    for bad in ({"stock": 4}, {"stock": "7"}, {"stock": True}, {"stock": None}, {"familiar": 101}, {"slots": 0}, {"x": 1}, {},
                {"source_shares": {"yandex": 0}}, {"source_shares": {"yandex": [1]}}):
        assert api("PATCH", "/settings", {"history_share": 5, **bad} if bad else bad).status_code == 400, bad
    assert values(api("GET", "/settings")) == values(changed)
    assert not [key for key in client.get("/api/settings").json if key.startswith("wave_") and key != "wave_source_shares"]


def test_one_wave_has_its_own_settings(client, api, answers):  # noqa: F811
    catalog = api("GET", "/waves").json
    assert catalog["editable"] and [row["id"] for row in catalog["sources"]] == list(sources.NAMES) and catalog["source_shares"]["yandex"] == 25
    assert {item["kind"]: item.get("own_share") for item in catalog["waves"]} == {
        "wave": None, "starred": None, "precise": None, "track": None, "artist": 25, "tag": None}
    saved = api("PUT", "/waves/track", {"source_shares": {"youtube": 100}, "level": "rare"}).json
    assert saved["source_shares"] == {"yandex": 0, "deezer": 0, "listenbrainz": 0, "youtube": 100} and saved["level"] == "rare"
    for kind, bad in (("track", {"own_share": 50}), ("artist", {"own_share": 200, "level": "rare"}), ("track", {"source_shares": {"x": 1}}), ("track", {})):
        assert api("PUT", f"/waves/{kind}", bad).status_code == 400
    assert api("PUT", "/waves/artist", {"own_share": 50}).json == {
        **next(item for item in catalog["waves"] if item["kind"] == "artist"), "own_share": 50}
    answers["youtube"] = [song("Новая", "Песня")]
    ask(client, about={"kind": "track", "artist": "Кино", "title": "Ночь"}, source="all")
    assert set(answers["calls"]) == {"youtube"}
    assert api("PUT", "/waves/track", {"source_shares": None}).json["source_shares"] is None
    assert prefs.source_shares("track") == prefs.source_shares()


def test_only_the_owner_changes_what_is_shared(client, api, masha):  # noqa: F811
    key = masha["key"]
    answer = api("GET", "/settings", key=key)
    assert not answer.json["editable"] and values(answer)["stock"] == 10
    assert api("PATCH", "/settings", {"stock": 20}, key).status_code == 403
    assert api("PUT", "/waves/artist", {"own_share": 50, "level": "rare"}, key).status_code == 403
    assert api("PUT", "/waves/artist", {"level": "rare"}, key).json["level"] == "rare"
    assert api("PATCH", "/settings", {"stock": 20}).status_code == 200
    with as_person(masha["id"]):
        assert prefs.number("stock") == 20


def test_stock_is_adjustable(plays, orders, fill):  # noqa: F811
    fill(12)
    autofill.check()
    assert not orders
    save_settings({"wave_stock": 30})
    autofill.check()
    assert len(orders) == 1


def test_orders_that_bring_tracks_are_not_slowed_down(plays, orders, fill):  # noqa: F811
    save_settings({"wave_stock": 50})
    fill(3)
    for turn in range(6):
        save_settings({"wave_autofill_at": time.time() - 301})
        autofill.check()
        assert len(orders) == turn + 1 and settings()["wave_autofill_tries"] == "1"
        with connect() as db:
            db.execute("UPDATE playlist_entries SET created=? WHERE position=1", (time.time(),))


def test_listener_does_not_wait_for_the_pause(client, api, plays, orders, songs):  # noqa: F811
    tired = {"wave_autofill_tries": 7, "wave_autofill_at": time.time()}
    save_settings(tired)
    autofill.check()
    assert not orders
    # Плеер заказывает сам, когда его очередь кончается, и получает порцию сразу.
    assert api("POST", "/wave", {"source": "all"}).json["started"] and len(orders) == 1
    assert settings()["wave_autofill_tries"] == "0"
    save_settings(tired)
    first = playlists._playlist_entries("my_wave")[0]
    song_id = autofill.songs_of([first], search=True)[first["path"]]
    assert api("DELETE", f"/wave/mine/tracks/{song_id}").json["removed"]
    autofill.check()
    assert len(orders) == 2
