"""Быстрый поиск, запасные источники и порядок очереди."""
import json
import time

import pytest

from soulqueue import db, downloads, searches, slskd as client_module
from soulqueue.db import get_track

FLAC = "Nujabes\\Feather.flac"
MP3 = "Nujabes\\Feather.mp3"


def peer(username, name=MP3, free=True, speed=1_000_000, bitrate=320, **extra):
    return {"username": username, "hasFreeUploadSlot": free, "uploadSpeed": speed, **extra,
            "files": [{"filename": name, "size": 9, "bitRate": None if name.endswith("flac") else bitrate}]}


def candidate(username, name=MP3, score=1.0, free=True, speed=1_000_000):
    return {"username": username, "filename": name, "size": 9, "score": score, "bitrate": 320,
            "free_slot": free, "queue": 0, "speed": speed}


def running(slskd, count):
    """Поиск идёт, пока приложение не остановит его."""
    def search():
        if any(method == "PUT" for method, _ in slskd.calls):
            return {"state": "Completed, Cancelled", "endedAt": "x", "responseCount": count}
        return {"state": "InProgress", "endedAt": None, "responseCount": count}
    slskd.search = search


def posted(slskd):
    return slskd.calls.count(("POST", "/searches"))


def test_search_stops_when_enough_people_answered(client, slskd, add_track):
    add_track(status="claimed", download_enabled=0)
    running(slskd, 30)
    slskd.responses = [peer("a")]
    searches.process_track("t")
    assert (get_track("t")["status"], get_track("t")["username"], posted(slskd)) == ("found", "a", 1)


@pytest.mark.parametrize("weak", [peer("a", free=False), peer("a", "x\\Feather.mp3"), peer("a", bitrate=128),
                                  peer("a", "Nujabes\\Feather (live).mp3")])
def test_doubtful_file_gets_full_search(client, slskd, add_track, weak):
    add_track(status="claimed", download_enabled=0)
    running(slskd, 30)
    slskd.responses = [weak]
    searches.process_track("t")
    assert posted(slskd) == 2


def test_fast_search_can_be_switched_off(client, slskd, add_track, monkeypatch):
    assert client.get("/api/settings").json["fast_search"] is True
    client.put("/api/settings", json={"fast_search": False})
    add_track(status="claimed", download_enabled=0)
    seen = []
    monkeypatch.setattr(searches, "search_responses", lambda *args: seen.append(args[2]) or ([peer("a")], "Completed", False))
    searches.process_track("t")
    assert seen == [False]


def test_queued_search_is_not_an_error_and_hung_one_is_stopped(slskd, monkeypatch):
    clock = [0]
    monkeypatch.setattr(client_module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(client_module, "api_request", lambda method, path, **_: requests_log.append((method, clock[0])) or (
        [peer("a")] if path.endswith("responses") else
        {"state": "Queued" if clock[0] < 300 else "Completed" if any(m == "PUT" for m, _ in requests_log) else "InProgress", "endedAt": "x"}))
    requests_log = []
    responses, _, early = client_module.search_responses("s", 30)
    assert len(responses) == 1 and not early
    assert 385 < next(moment for method, moment in requests_log if method == "PUT") < 395


def test_budget_keeps_room_for_first_tracks(monkeypatch):
    clock = [0]
    monkeypatch.setattr(client_module.time, "monotonic", lambda: clock[0])
    budget = client_module.SearchBudget(8, 100)
    assert [budget.take() for _ in range(6)] == [0] * 6
    assert budget.take() == 100
    assert [budget.take(urgent=True) for _ in range(3)] == [0, 0, 100]
    clock[0] = 101
    assert budget.take() == 0


def test_held_back_searches_stay_queued(client, add_track, monkeypatch):
    monkeypatch.setattr(searches, "search_budget", client_module.SearchBudget(2, 100))
    for index in range(8):
        add_track(f"t{index}", batch_id="b", created=index)
    db.save_settings({"concurrency": 8})
    assert searches.claim_tracks() == ["t0", "t1"]
    assert 0 < searches.budget_wait <= 100 and get_track("t2")["status"] == "queued"
    assert 0 < client.get("/api/tracks/summary").json["search_wait"] <= 100


def test_wave_goes_before_old_queue(client, add_track):
    for index in range(4):
        add_track(f"old{index}", created=index, batch_id="old")
        add_track(f"wave{index}", created=10, batch_id="w", playlist_id="my_wave")
        add_track(f"new{index}", created=20, batch_id="n", playlist_id="my_wave")
    assert searches.claim_tracks() == ["new0", "new1", "new2"]


def test_start_boost_covers_only_first_five(client, add_track):
    client.put("/api/settings", json={"burst_searches": True, "concurrency": 2})
    for index in range(9):
        add_track(f"t{index}", created=index)
    assert searches.claim_tracks() == [f"t{index}" for index in range(5)]
    db.update_track("t0", status="found")
    assert searches.claim_tracks() == []
    for index in (1, 2, 3):
        db.update_track(f"t{index}", status="retry_wait")
    assert searches.claim_tracks() == ["t5"]


def stalled(add_track, **values):
    add_track(status="download_queued", download_id="1", download_requested_at=time.time() - 6,
              username="a", filename=MP3, filesize=9, **values)


def test_spare_source_is_used_without_new_search(client, slskd, add_track):
    stalled(add_track, candidates=json.dumps([candidate("a"), candidate("a", FLAC), candidate("busy", free=False),
                                              candidate("bad", score=0.5), candidate("b")]))
    slskd.transfers = [{"username": "a", "id": "1", "filename": MP3, "state": "Queued, Remotely"}]
    downloads.poll_transfers()
    track = get_track("t")
    assert (track["username"], track["status"], track["download_id"], track["download_retry_count"]) == ("b", "download_queued", "new", 1)
    assert ("DELETE", "/transfers/downloads/a/1") in slskd.calls and not posted(slskd)


def test_last_change_is_a_new_search(client, slskd, add_track):
    stalled(add_track, download_retry_count=4, candidates=json.dumps([candidate("b")]))
    slskd.transfers = [{"username": "a", "id": "1", "filename": MP3, "state": "Queued, Remotely"}]
    downloads.poll_transfers()
    assert (get_track("t")["status"], get_track("t")["pass"]) == ("retry_queued", 2)


@pytest.mark.parametrize("received,speed,expected", [(100_000, 1_000_000, "b"), (100_000, 20_000, "a"), (9_000_000, 1_000_000, "a")])
def test_slow_transfer_is_replaced_by_much_faster_peer(client, slskd, add_track, received, speed, expected):
    add_track(status="downloading", download_id="1", username="a", filename=MP3, filesize=10_000_000, download_state="InProgress",
              download_state_since=time.time() - 20, candidates=json.dumps([candidate("b", speed=speed)]))
    slskd.transfers = [{"username": "a", "id": "1", "filename": MP3, "state": "InProgress", "bytesTransferred": received, "size": 10_000_000}]
    downloads.poll_transfers()
    assert get_track("t")["username"] == expected


@pytest.fixture
def race(client, slskd, add_track, monkeypatch):
    """Первый трек волны запрошен у быстрых пиров b и c, а не у обладателя FLAC."""
    ids = iter("123456")
    original = slskd.request

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if method == "POST" and "/transfers/downloads/" in url:
            response._content = response._content.replace(b'"new"', f'"{next(ids)}"'.encode())
        return response
    monkeypatch.setattr("requests.request", request)
    add_track(status="claimed", playlist_id="my_wave")
    slskd.responses = [peer("a", FLAC), peer("c", speed=2_000_000), peer("b", speed=3_000_000)]
    searches.process_track("t")
    track = get_track("t")
    assert (track["username"], json.loads(track["race"])["username"]) == ("b", "c")

    def states(first, second):
        slskd.transfers = [{"username": user, "id": key, "filename": MP3, "state": value}
                           for user, key, value in (("b", "1", first), ("c", "2", second)) if value]
        downloads.poll_transfers()
        return get_track("t")
    return states


def test_first_peer_wins(race, slskd):
    track = race("InProgress", "Queued, Remotely")
    assert (track["username"], track["race"], track["status"]) == ("b", None, "downloading")
    assert ("DELETE", "/transfers/downloads/c/2") in slskd.calls


def test_second_peer_wins(race, slskd):
    track = race("Queued, Remotely", "InProgress")
    assert (track["username"], track["download_id"], track["race"], track["status"]) == ("c", "2", None, "downloading")
    assert ("DELETE", "/transfers/downloads/b/1") in slskd.calls


def test_second_peer_replaces_failed_one(race):
    track = race("Completed, Rejected", "Queued, Remotely")
    assert (track["username"], track["race"], track["status"]) == ("c", None, "download_queued")


def test_deleting_track_cancels_both(race, slskd, client):
    client.delete("/api/tracks/t")
    assert {("DELETE", "/transfers/downloads/b/1"), ("DELETE", "/transfers/downloads/c/2")} <= set(slskd.calls)


def test_race_is_only_for_first_wave_tracks(client, slskd, add_track):
    for index in range(5):
        add_track(f"d{index}", status="downloaded", playlist_id="my_wave")
    add_track("later", status="claimed", playlist_id="my_wave")
    add_track("other", status="claimed", batch_id="x")
    slskd.responses = [peer("a", FLAC), peer("b", speed=3_000_000)]
    for key in ("later", "other"):
        searches.process_track(key)
        assert (get_track(key)["username"], get_track(key)["race"]) == ("b", None)


def test_rest_of_wave_waits_for_first_tracks(client, slskd, add_track):
    for index in range(6):
        add_track(f"a{index}", status="downloading", playlist_id="my_wave", username="p", filename=f"{index}.mp3", download_id=str(index))
    slskd.transfers = [{"username": "p", "id": str(index), "filename": f"{index}.mp3", "state": "InProgress"} for index in range(6)]
    add_track(status="claimed", playlist_id="my_wave")
    slskd.responses = [peer("a", FLAC), *(peer(f"f{index}", FLAC) for index in range(25)), peer("b", speed=3_000_000)]
    searches.process_track("t")
    downloads.poll_transfers()
    assert get_track("t")["status"] == "found"
    db.update_track("a0", status="downloaded")
    downloads.poll_transfers()
    # Место освободилось раньше, чем готовы пять треков: берётся сжатый файл.
    assert (get_track("t")["status"], get_track("t")["username"]) == ("download_queued", "b")


def test_held_tracks_keep_usual_quality_after_start(client, add_track):
    for index in range(5):
        add_track(f"d{index}", status="downloaded", playlist_id="my_wave")
    for index in range(7):
        add_track(f"a{index}", status="downloading", playlist_id="my_wave")
    add_track(status="found", playlist_id="my_wave", username="a", filename=FLAC,
              candidates=json.dumps([candidate("a", FLAC), candidate("b")]))
    add_track("search-only", status="found", download_enabled=0, playlist_id="my_wave", username="a", filename=FLAC)
    downloads.release_held()
    assert (get_track("t")["status"], get_track("t")["filename"]) == ("download_queued", FLAC)
    assert get_track("search-only")["status"] == "found"


def test_repeat_does_not_wait_for_downloads(client, add_track):
    for index, status in enumerate(("downloading", "download_queued", "download_queuing", "found")):
        add_track(f"t{index}", status=status)
    add_track("missed", status="retry_wait", **{"pass": 2})
    assert searches.claim_tracks() == ["missed"]


def test_late_file_is_moved_quickly(client, add_track, base):
    add_track(status="downloaded", move_attempts=1, username="a", filename=MP3, filesize=4)
    db.update_track("t", move_attempts=1)
    (base / "downloads/Feather.mp3").write_bytes(b"data")
    with db.connect() as conn:
        conn.execute("UPDATE tracks SET updated=?", (time.time() - 1.5,))
    downloads.move_pending_files()
    assert get_track("t")["local_path"] == "Загрузки/Feather.mp3"


def sized(username, name, megabytes, speed, free=True, bitrate=None, length=252):
    return {"username": username, "hasFreeUploadSlot": free, "uploadSpeed": speed,
            "files": [{"filename": name, "size": megabytes * 1_000_000, "bitRate": bitrate, "length": length}]}


@pytest.mark.parametrize("mp3, flac, expected", [
    ((10, 1_000_000), (30, 1_000_000), "mp3"),  # равные пиры
    ((10, 500_000), (30, 3_000_000), "mp3"),  # FLAC быстрее всего на 10 секунд
    ((10, 200_000), (30, 3_000_000), "flac"),  # 50 секунд против 10
    ((10, 1_000_000, False), (30, 3_000_000), "flac"),  # MP3 пришлось бы ждать
])
def test_flac_only_when_much_faster(client, slskd, add_track, mp3, flac, expected):
    slskd.responses = [sized("flac", FLAC, *flac), sized("mp3", MP3, *mp3)]
    add_track("usual", status="claimed", batch_id="x")
    add_track("wave", status="claimed", playlist_id="my_wave")
    for key in ("usual", "wave"):
        searches.process_track(key)
        assert get_track(key)["username"] == expected


def test_unknown_bitrate_is_calculated(client, slskd, add_track):
    slskd.responses = [sized("low", MP3, 4, 5_000_000), sized("high", MP3, 10, 5_000_000)]
    add_track(status="claimed")
    searches.process_track("t")
    assert (get_track("t")["username"], get_track("t")["bitrate"]) == ("high", 317)


def test_flac_can_be_preferred(client, slskd, add_track):
    assert client.get("/api/settings").json["prefer_mp3"] is True
    client.put("/api/settings", json={"prefer_mp3": False})
    slskd.responses = [sized("flac", FLAC, 30, 1_000_000), sized("mp3", MP3, 10, 1_000_000, bitrate=320)]
    add_track(status="claimed")
    searches.process_track("t")
    assert get_track("t")["username"] == "flac"


def test_race_does_not_mix_mp3_with_flac(client, slskd, add_track):
    slskd.responses = [sized("flac", FLAC, 30, 5_000_000), sized("mp3", MP3, 10, 1_000_000)]
    add_track(status="claimed", playlist_id="my_wave")
    searches.process_track("t")
    assert (get_track("t")["username"], get_track("t")["race"]) == ("mp3", None)
