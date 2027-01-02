"""Волна по тегу и то, откуда в логах взялась каждая отправная точка."""
import pytest

from soulqueue import navidrome, wave, wave_sources as sources, waves
from test_wave import answers, ask, clean, finished, song  # noqa: F401
from test_wave_request import starred

TAG = {"kind": "tag", "tag": " #русский  рок "}


@pytest.fixture
def tagged(monkeypatch):
    table, calls = {}, []

    def found(source, tag):
        calls.append((source, tag))
        return [dict(item) for item in table.get(source, [])]
    monkeypatch.setattr(sources, "tagged", found)
    table["calls"] = calls
    return table


@pytest.mark.parametrize("title,tag,ok", [
    ("Легенды русского рока", "русский рок", True), ("Русская рок-музыка", "русский рок", True), ("Русский рэп", "русский рок", False),
    ("Lofi Chill Beats", "chill", True), ("Chilling", "chill", True), ("Lo-Fi beats", "lofi", True), ("Lofi beats", "lo-fi", True), ("Love fire", "lo-fi", False), ("Children songs", "chill", False), ("Джинсы", "джаз", False),
    ("Покой", "рок", False), ("Jazz karaoke", "jazz", False), ("Джазовый вечер", "джаз", True), ("", "jazz", False)])
def test_playlist_is_about_the_tag(title, tag, ok):
    assert sources.about_tag(title, tag) is ok


def test_songs_of_several_playlists_come_first(monkeypatch):
    def deezer(path, **params):
        if path == "/search/playlist":
            return [{"id": n, "title": "Джаз" if n < 3 else "Рок", "nb_tracks": 50 if n else 2} for n in range(5)]
        rows = [("Общий", "Песня"), (f"Из {path}", "Песня"), ("Каверы", "Песня (кавер)")]
        return [{"artist": {"name": artist}, "title": title, "rank": 5, "link": "https://deezer"} for artist, title in rows]
    monkeypatch.setattr(sources, "deezer_get", deezer)
    found = sources.tagged("deezer", "джаз")
    assert found[0] == {"artist": "Общий", "title": "Песня", "popularity": 5, "url": "https://deezer"}
    assert {item["artist"] for item in found} == {"Общий", "Из /playlist/1/tracks", "Из /playlist/2/tracks"}
    assert sources.tagged("listenbrainz", "джаз") == []


def test_yandex_and_youtube_playlists(monkeypatch):
    def yandex(path, **params):
        if path == "/search":
            return {"playlists": {"results": [{"uid": 1, "kind": 3, "title": "Рок", "trackCount": 20}]}}
        assert path == "/users/1/playlists/3"
        return {"tracks": [{"track": {"id": 7, "title": "Ночь", "artists": [{"name": "Кино"}], "albums": [{"likesCount": 9}]}}, {"id": 8}]}
    monkeypatch.setattr(sources, "yandex_get", yandex)
    assert sources.tagged("yandex", "рок") == [{"artist": "Кино", "title": "Ночь", "popularity": 9, "url": "https://music.yandex.ru/track/7"}]

    class YouTube:
        def search(self, tag, filter):
            return [{"browseId": "VL1", "title": "Рок"}]

        def get_playlist(self, playlist_id, limit):
            return {"tracks": [{"videoId": "v", "title": "Ночь", "artists": [{"name": "Кино"}]}, {"videoId": None, "title": "Нет", "artists": []}]}
    monkeypatch.setattr(sources, "youtube", YouTube)
    sources.cache.clear()
    assert [(item["artist"], item["title"]) for item in sources.tagged("youtube", "рок")] == [("Кино", "Ночь")]


@pytest.mark.parametrize("source", ["auto", "all", "deezer"])
def test_wave_by_tag(client, tagged, answers, source):  # noqa: F811
    tagged["deezer"] = [song(f"Группа {n}", "Песня") for n in range(30)]
    result = ask(client, about=TAG, limit=10, source=source).get_json()
    assert len(result["items"]) == 10 and result["seeds"] == ["русский рок"] and not answers["calls"]
    assert result["items"][0]["source"] == "По тегу «русский рок» · Deezer"
    assert {tag for _, tag in tagged["calls"]} == {"русский рок"}
    log = "\n".join(line["text"] for line in result["log"])
    assert "Волна по тегу «русский рок»" in log and "Deezer · русский рок (выбранный тег): вариантов 30" in log


def test_rare_tag_goes_on_to_similar_songs(client, tagged, answers):  # noqa: F811
    tagged["deezer"] = [song("Группа", "Песня")]
    answers["deezer"] = [song(f"Похожая {n}", "Песня") for n in range(20)]
    result = ask(client, about=TAG, limit=5, source="deezer").get_json()
    assert result["items"][0]["artist"] == "Группа" and len(result["items"]) == 5
    assert "Группа — Песня (находка этой волны)" in "\n".join(line["text"] for line in result["log"])


def test_continuation_stays_with_the_tag(client, tagged, answers):  # noqa: F811
    tagged["deezer"] = [song(f"Группа {n}", "Песня") for n in range(30)]
    job = client.post("/api/wave/start", json={"about": TAG, "limit": 5, "source": "deezer"}).json
    assert job["playlist_id"] == "wave_request" and finished(client, job["job"])
    saved = waves.latest()
    assert saved.about["tag"] == "русский рок" and waves.title(saved) == "Волна: русский рок"
    assert waves.same(saved.about) == waves.same({"kind": "tag", "tag": "Русский рок"}) != waves.same({"kind": "tag", "tag": "джаз"})
    result = wave.recommend(5, source="deezer", about=saved.about, job=wave.Job(saved.about), recent=[("Группа 1", "Песня")])
    assert result["seeds"] == ["русский рок"] and len(result["items"]) == 5


def test_what_is_wrong_is_explained(client, tagged, answers):  # noqa: F811
    assert ask(client, about={"kind": "tag", "tag": " # "}).json["error"] == "Укажите тег."
    assert "не ищет песни по тегу" in ask(client, about=TAG, source="listenbrainz").json["error"]
    assert "По этому тегу ничего не нашлось" in ask(client, about=TAG, source="deezer").json["error"]


def test_log_tells_where_seeds_come_from(client, answers, monkeypatch):  # noqa: F811
    starred(monkeypatch, {"song": [{"artist": "Кино", "title": "Ночь"}], "artist": [{"name": "Алиса"}], "album": [{"id": "a"}]})
    monkeypatch.setattr(navidrome, "played_songs", lambda count: [
        {"artist": "Ария", "title": "Штиль", "playCount": 9, "playDate": "2026-12-30T10:00:00Z"}])
    client.post("/api/wave/history", json={"text": "Мастер - Берегись\n" * 2})
    monkeypatch.setattr(sources, "own_songs", lambda *args: [])
    answers["yandex"] = [song("Новая", "Песня")]
    log = "\n".join(line["text"] for line in ask(client, source="yandex").json["log"])
    for text in ("Кино — Ночь (любимая песня)", "Алиса (любимый исполнитель)", "ДДТ — Осень (песня из любимого альбома)"):
        assert f"Яндекс.Музыка · {text}: вариантов 1" in log
    assert any(f"Ария — Штиль ({origin})" in log for origin in ("недавно прослушанное", "случайное из прослушанного", "часто слушаете"))
    assert "Мастер — Берегись (" in log and "файл истории)" in log
    log = "\n".join(line["text"] for line in ask(client, source="yandex", about={"kind": "precise"}).json["log"])
    assert "Кино — Ночь (любимая песня)" in log and "Ария — Штиль (прослушана больше 6 раз)" in log
