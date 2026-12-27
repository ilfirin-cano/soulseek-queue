import datetime
import threading
import time

import pytest

from soulqueue import autofill, db, files, navidrome, playlists, routes_player, state, wave
from soulqueue.db import connect, get_track, save_settings, settings

HOUR = 3600


@pytest.fixture(autouse=True)
def clean(client):
    wave.running.clear()
    routes_player.logged.clear()
    autofill.current.update(error=None, caught_up=False, failures=0, waiting=None)
    autofill.MINE.reset()
    autofill.REQUEST.reset()


@pytest.fixture
def plays(monkeypatch):
    """Прослушивания в Navidrome: {имя файла: время}."""
    played = {}

    def last_played(count):
        return [{"path": f"Музыка/Моя волна/{name}", "playDate": datetime.datetime.fromtimestamp(at, datetime.timezone.utc).isoformat()}
                for name, at in played.items()]
    monkeypatch.setattr(navidrome, "configured", lambda: True)
    monkeypatch.setattr(navidrome, "last_played", last_played)
    return played


@pytest.fixture
def orders(monkeypatch):
    made = []

    def start(*args, **kwargs):
        made.append(args)
        return f"порция{len(made)}", True
    monkeypatch.setattr(wave, "start", start)
    return made


@pytest.fixture
def fill(base):
    def make(count, start=0):
        folder = base / "playlists" / "Моя волна"
        folder.mkdir(exist_ok=True)
        with connect() as conn:
            conn.execute("INSERT OR IGNORE INTO recommendation_playlists VALUES('my_wave','Моя волна','wave',1)")
            for n in range(start, start + count):
                (folder / f"{n}.mp3").write_bytes(b"x")
                conn.execute("INSERT INTO playlist_entries(playlist_id,position,path,title,created) VALUES('my_wave',?,?,?,1)",
                             (n + 1, f"Моя волна/{n}.mp3", f"Группа {n} - Песня"))
        playlists.sync_navidrome_playlist()
    return make


def listed(base):
    lines = (base / "playlists" / "Моя волна.m3u").read_text(encoding="utf-8-sig").splitlines()
    return [line.split("/")[-1].removesuffix(".mp3") for line in lines if not line.startswith("#")]


def test_order_follows_stock_and_not_time(plays, orders, fill):
    autofill.check()
    assert not orders  # Плейлиста ещё нет: первый подбор запускает пользователь.
    fill(12)
    autofill.check()
    assert not orders
    now = time.time()
    plays.update({f"{n}.mp3": now - 100 + n for n in range(3)})
    autofill.check()
    assert orders == [(15, "known", "all")]
    autofill.check()
    assert len(orders) == 1  # Не чаще раза в пять минут.


def test_downloads_under_way_count_until_they_get_old(plays, orders, fill, add_track):
    fill(4)
    for n in range(6):
        add_track(f"t{n}", playlist_id="my_wave", status="downloading", created=time.time())
    autofill.check()
    assert not orders
    with connect() as conn:
        conn.execute("UPDATE tracks SET created=?", (time.time() - HOUR,))
    autofill.check()
    assert len(orders) == 1
    save_settings({"wave_autofill_at": 0})
    for n in range(30):
        add_track(f"x{n}", playlist_id="my_wave", status="retry_wait")
    autofill.check()
    assert len(orders) == 1  # Незаконченного слишком много.


def restart(ago=0):
    """Перезапуск сервера, после прошлого заказа прошло ago секунд."""
    save_settings({"wave_autofill_at": time.time() - ago})
    autofill.MINE.reset()
    autofill.current.update(failures=0, waiting=None)
    db.init_db()


def test_orders_slow_down_without_listening_and_survive_restart(client, plays, orders, fill):
    fill(3)
    for _ in range(5):
        restart(301)
        autofill.check()
    assert len(orders) == autofill.MAX_TRIES
    assert client.get("/api/wave/config").json["autofill"]["next_order"] > time.time()
    restart(1801)  # Насовсем заказы не прекращаются, даже если ничего не слушать.
    autofill.check()
    autofill.check()
    assert len(orders) == autofill.MAX_TRIES + 1
    assert sum("не помогли" in row["text"] for row in wave.history_log()[0]) == 2 + 1
    save_settings({"wave_autofill_at": time.time() - 301})
    plays["0.mp3"] = time.time()
    autofill.check()
    assert len(orders) == autofill.MAX_TRIES + 2


def test_orders_lost_to_connection_do_not_count(client, slskd, plays, fill, monkeypatch):
    fill(3)
    client.put("/api/wave/config", json={"artists": ["Ария"], "history_share": 0})

    def similar(*args):
        raise wave.SourceError("нет соединения")
    monkeypatch.setattr(wave.wave_sources, "similar", similar)
    for turn in range(5):
        save_settings({"wave_autofill_at": time.time() - 3600})
        wave.down.clear()
        autofill.check()
        for _ in range(300):
            if not wave.current_run():
                break
            threading.Event().wait(.01)
        assert settings()["wave_autofill_portion"]
    autofill.check()
    assert settings()["wave_autofill_tries"] == "0" and autofill.current["failures"] == 5
    assert client.get("/api/wave/config").json["autofill"]["unreachable"]


def test_nothing_is_ordered_without_slskd(client, plays, orders, fill):
    fill(3)
    state.slskd_error = "slskd недоступен"
    autofill.check()
    assert not orders and client.get("/api/wave/config").json["autofill"]["problem"] == "slskd недоступен"
    state.slskd_error = None
    autofill.check()
    assert len(orders) == 1


def test_stuck_run_does_not_block_the_next_one(client):
    wave.running["my_wave"] = {"key": "зависший", "about": None, "refill": False, "at": time.monotonic() - wave.RUN_SECONDS - 1}
    assert wave.current_run() is None and not wave.running


def test_repeated_order_is_recognized(client, orders):
    headers = {"X-API-Key": client.post("/api/access-key").json["key"]}
    send = lambda name: client.post("/api/v1/wave", headers=headers, json={"request": name}).json  # noqa: E731
    assert send("а") == send("а") == {"id": "порция1", "started": True}
    assert send("б")["id"] == "порция2" and len(orders) == 2


def test_searches_wait_for_slskd(client, slskd, add_track):
    from soulqueue import searches
    add_track("t", status="claimed")
    slskd.offline = True
    searches.process_track("t")
    assert get_track("t")["status"] == "queued" and get_track("t")["pass"] == 1
    slskd.offline = False
    state.queue_event.clear()
    searches.api_request("GET", "/application")
    assert state.queue_event.is_set() and not state.slskd_error


def test_pause_switch_and_navidrome_failure_stop_orders(client, plays, orders, fill, monkeypatch, base):
    fill(3)
    plays["0.mp3"] = time.time() - 3 * HOUR
    client.put("/api/wave/config", json={"autofill": False})
    autofill.check()
    assert not orders and len(listed(base)) == 3 and not client.get("/api/wave/config").json["autofill"]["enabled"]
    client.put("/api/wave/config", json={"autofill": True})
    assert client.put("/api/wave/config", json={"autofill": "да"}).status_code == 400
    state.set_paused(True)
    try:
        autofill.check()
        assert not orders and client.get("/api/wave/config").json["autofill"]["problem"] == "поиск остановлен"
    finally:
        state.set_paused(False)
    fill(1, start=3)

    def broken(count):
        raise RuntimeError("Navidrome не отвечает")
    monkeypatch.setattr(navidrome, "last_played", broken)
    before = listed(base)
    autofill.check()
    autofill.check()
    assert not orders and listed(base) == before
    assert [row["text"] for row in wave.history_log()[0]].count("Приостановлено: Navidrome не отвечает") == 1


def test_heard_and_skipped_leave_after_a_break_only(plays, orders, fill, base):
    fill(20)
    end = time.time()
    plays.update({"0.mp3": end - 900, "1.mp3": end - 600, "3.mp3": end - 300, "5.mp3": end})
    autofill.check()
    assert len(listed(base)) == 20
    for name in plays:
        plays[name] -= 3 * HOUR
    with connect() as conn:
        conn.execute("UPDATE playlist_entries SET heard_at=NULL")
    save_settings({"wave_last_heard": 0})
    autofill.check()
    assert listed(base) == [str(n) for n in range(6, 20)]
    assert (base / "playlists/Моя волна/0.mp3").is_file()
    # Убранное «Волна» по-прежнему считает уже имевшимся.
    assert wave.track_key("Группа 0", "Песня") in wave.excluded_keys([])[0]


def test_shuffled_listening_keeps_unheard(plays, orders, fill, base):
    fill(20)
    start = time.time() - 3 * HOUR
    plays.update({"0.mp3": start, "7.mp3": start + 200, "3.mp3": start + 400, "9.mp3": start + 600})
    autofill.check()
    assert listed(base) == [str(n) for n in range(20) if n not in (0, 3, 7, 9)]


def test_playlist_is_never_emptied(plays, orders, fill, base):
    fill(8)
    start = time.time() - 5 * HOUR
    plays.update({f"{n}.mp3": start + n for n in range(8)})
    autofill.check()
    assert listed(base) == ["3", "4", "5", "6", "7"]
    autofill.check()
    assert len(listed(base)) == 5
    fill(1, start=8)
    autofill.check()
    assert listed(base) == ["8"]  # И старые файлы папки не вернулись.


def test_downloaded_again_track_is_new(plays, orders, fill, base, add_track):
    fill(2)
    plays["0.mp3"] = time.time() - 3 * HOUR
    autofill.check()
    assert listed(base) == ["1"]
    add_track("again", title="Группа 0 - Песня", playlist_id="my_wave", recommendation_id="r")
    playlists.append_navidrome_playlist_entry(get_track("again"), "Моя волна/0.mp3")
    autofill.check()
    assert listed(base) == ["1", "0"]


def test_player_gets_autofill_portion_and_requests_are_logged(client, plays, orders, fill, add_track):
    headers = {"X-API-Key": client.post("/api/access-key").json["key"]}
    fill(3)
    autofill.check()
    for n in range(8):
        add_track(f"t{n}", playlist_id="my_wave", status="searching")
    with connect() as conn:
        conn.execute("INSERT INTO wave_portions(id,created,finished) VALUES('порция1',1,1)")
        conn.executemany("INSERT INTO wave_portion_items(portion_id,artist,title,source,track_id) VALUES('порция1','А','Б','',?)",
                         [(f"t{n}",) for n in range(8)])
    assert client.post("/api/v1/wave", headers=headers, json={"limit": 15, "source": "all"}).json == {"id": "порция1", "started": False}
    for _ in range(3):
        client.get("/api/v1/wave/порция1", headers=headers)
        client.get("/api/v1/status", headers={"X-API-Key": "чужой".encode().decode("latin1")})
    with connect() as conn:
        conn.execute("UPDATE tracks SET status='not_found' WHERE id IN ('t0','t1','t2')")
    # Осталось немного: такой заказ уже начинает новый подбор.
    assert client.post("/api/v1/wave", headers=headers, json={"limit": 5}).json == {"id": "порция2", "started": True}
    assert client.post("/api/v1/wave", headers=headers, json={"level": "x"}).status_code == 400
    rows = [row["text"] for row in reversed(wave.history_log()[0]) if row["status"] == "api"]
    assert rows == ["POST /api/v1/wave · limit: 15, source: all → новый подбор не нужен, порция порция1",
                    "GET /api/v1/wave/порция1 → треков 8, готово 0, ещё в работе 8", "Обращение к /api/v1 отклонено: неверный ключ",
                    "POST /api/v1/wave · limit: 5 → начат подбор, порция порция2",
                    "POST /api/v1/wave · level: x → отклонено: Неизвестная настройка известности."]
    assert not any(headers["X-API-Key"] in row for row in rows)


def test_empty_source_folders_are_removed(client, add_track, base, monkeypatch):
    track = {"username": "peer", "filename": "Music\\Альбом\\CD1\\a.mp3", "status": "downloaded"}
    folder = base / "downloads/Music/Альбом/CD1"
    folder.mkdir(parents=True)
    (folder / "a.mp3").write_bytes(b"1")
    (base / "downloads/Music/other.mp3").write_bytes(b"2")
    add_track("a", **track)
    assert files.move_completed_file(get_track("a"))
    assert not (base / "downloads/Music/Альбом").exists() and (base / "downloads/Music/other.mp3").is_file()
    add_track("b", **{**track, "filename": "Music\\other.mp3"})
    assert files.move_completed_file(get_track("b"))
    assert (base / "downloads").is_dir() and not (base / "downloads/Music").exists()


def test_connections_are_reported_separately(client, slskd, monkeypatch):
    from soulqueue import slskd as slskd_client
    state.slskd_checked = False
    monkeypatch.setattr(navidrome, "configured", lambda: True)
    monkeypatch.setattr(navidrome, "navidrome_call", lambda *args, **kwargs: {})
    slskd.offline = True
    slskd_client.check_connection()
    navidrome.check_connection()
    result = client.get("/api/tracks/summary").json
    assert result["slskd_checked"] and result["slskd_error"] == "slskd недоступен" and result["navidrome"] == {"state": "ok", "error": None}
    slskd.offline = False
    slskd_client.check_connection()
    monkeypatch.setattr(navidrome, "configured", lambda: False)
    navidrome.check_connection()
    result = client.get("/api/tracks/summary").json
    assert result["slskd_error"] is None and result["navidrome"]["state"] == "off"


def test_unused_addresses_are_gone(client):
    for path in ("/api/lastfm/playlists", "/api/lastfm/playlists/recent-tracks", "/api/health/queue"):
        assert client.get(path).status_code == 404
    assert client.get("/api/control").status_code == 405
    assert settings()["wave_autofill"] == "true"
