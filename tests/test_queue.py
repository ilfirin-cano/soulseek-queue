import sqlite3
import time

import pytest

from soulqueue import db, downloads, playlists, searches, state
from soulqueue.db import connect, get_track, settings

FILE = "Music\\Nujabes\\Feather.mp3"
SOURCE = {"username": "peer", "filename": FILE, "filesize": 4}


def peer_response(name=FILE, username="peer"):
    return {"username": username, "files": [{"filename": name, "size": 4, "bitRate": 320}]}


def test_downloaded_survives_restart_and_settings_are_kept(client, add_track):
    add_track(status="downloaded", local_path="Загрузки/Feather.mp3", **SOURCE)
    client.put("/api/settings", json={"download_max_retries": 3, "download_stall_seconds": 7})
    db.init_db()
    assert get_track("t")["status"] == "downloaded"
    assert (settings()["download_max_retries"], settings()["download_stall_seconds"]) == (3, 7)


def test_old_database_is_migrated_once(client, add_track):
    add_track("done", status="download_queued", local_path="x/y.mp3", download_state="Completed, Succeeded", **SOURCE)
    items = playlists.store_recommendation_playlist([{"artist": "A", "title": "B"}], "p", "P", "x")
    with connect() as conn:
        conn.execute("UPDATE recommendation_items SET track_id='gone'")
        conn.execute("PRAGMA user_version=0")
    db.init_db()
    assert get_track("done")["status"] == "downloaded"
    assert settings()["download_stall_seconds"] == 5
    assert playlists.queue_recommendations(items)["added"] == 1


def test_very_old_schema_opens(client, base):
    (base / "tracks.db").unlink()
    with sqlite3.connect(base / "tracks.db") as conn:
        conn.execute("""CREATE TABLE tracks (id TEXT PRIMARY KEY,title TEXT NOT NULL,query TEXT NOT NULL,
            status TEXT NOT NULL,pass INTEGER NOT NULL DEFAULT 1,search_id TEXT,result TEXT,username TEXT,
            filename TEXT,error TEXT,created REAL NOT NULL,updated REAL NOT NULL)""")
        conn.execute("INSERT INTO tracks(id,title,query,status,created,updated) VALUES('a','a','a','queued',1,1)")
    db.init_db()
    assert client.get("/api/tracks").json[0]["candidate_count"] == 0


@pytest.mark.parametrize("url", ["/api/tracks", "/api/tracks/stop-clear", "/api/tracks/{id}"])
def test_recommendation_can_be_queued_again_after_clearing(client, url):
    items = playlists.store_recommendation_playlist([{"artist": "A", "title": "B"}], "p", "P", "x")
    assert playlists.queue_recommendations(items)["added"] == 1
    assert playlists.queue_recommendations(items)["skipped"] == 1
    track_id = client.get("/api/tracks").json[0]["id"]
    db.update_track(track_id, status="not_found")
    call = client.post if url.endswith("clear") else client.delete
    assert call(url.format(id=track_id)).status_code == 200
    assert playlists.queue_recommendations(items)["added"] == 1


def test_downloaded_recommendation_is_not_downloaded_twice(client, base):
    items = playlists.store_recommendation_playlist([{"artist": "A", "title": "B"}], "p", "P", "x")
    (base / "playlists/P").mkdir()
    (base / "playlists/P/B.mp3").write_bytes(b"x")
    with connect() as conn:
        conn.execute("UPDATE recommendation_items SET local_path='P/B.mp3'")
    assert playlists.queue_recommendations(items) == {"added": 0, "skipped": 1, "resumed": False, "staged": False}


def test_search_download_and_move(client, slskd, base):
    slskd.responses = [peer_response("x\\Nujabes - Father.mp3", "other"), peer_response()]
    client.post("/api/tracks", json={"tracks": "Nujabes — Feather"})
    [track_id] = searches.claim_tracks()
    searches.process_track(track_id)
    track = get_track(track_id)
    assert (track["status"], track["filename"], track["bitrate"], track["download_id"]) == ("download_queued", FILE, 320, "new")
    slskd.transfers = [{"username": "peer", "directories": [{"files": [
        {"id": "new", "filename": FILE, "state": "InProgress", "percentComplete": 41.5}]}]}]
    downloads.poll_transfers()
    assert client.get("/api/tracks").json[0]["download_percent"] == 41.5
    (base / "downloads/Nujabes").mkdir()
    (base / "downloads/Nujabes/Feather.mp3").write_bytes(b"data")
    slskd.transfers[0]["directories"][0]["files"][0]["state"] = "Completed, Succeeded"
    downloads.poll_transfers()
    assert get_track(track_id)["local_path"] == "Загрузки/Feather.mp3"
    assert (base / "playlists/Загрузки/Feather.mp3").is_file()


def test_interrupted_enqueue_is_resumed(client, slskd, add_track):
    add_track(status="download_queuing", **SOURCE)
    add_track("crashed", status="found", download_enabled=1, **SOURCE)
    add_track("search-only", status="found", download_enabled=0, **SOURCE)
    db.init_db()
    downloads.poll_transfers()
    assert [get_track(key)["status"] for key in ("t", "crashed", "search-only")] == ["download_queued", "download_queued", "found"]


def test_slskd_outage_does_not_burn_sources(client, slskd, add_track):
    add_track(status="found", **SOURCE)
    slskd.offline = True
    client.post("/api/tracks/t/download")
    assert (get_track("t")["status"], get_track("t")["download_retry_count"]) == ("download_queuing", 0)
    assert client.get("/api/tracks/summary").json["slskd_error"]
    slskd.offline = False
    db.update_track("t", result="x")
    with connect() as conn:
        conn.execute("UPDATE tracks SET updated=1")
    downloads.poll_transfers()
    assert get_track("t")["status"] == "download_queued"
    assert client.get("/api/tracks/summary").json["slskd_error"] is None


def test_rejected_enqueue_searches_another_source(client, slskd, add_track):
    add_track(status="found", **SOURCE)
    slskd.enqueue_status = 500
    client.post("/api/tracks/t/download")
    track = get_track("t")
    assert (track["status"], track["pass"], track["download_retry_count"]) == ("retry_queued", 2, 1)
    assert "Feather" in track["download_attempted_sources"]


def test_missing_transfer(client, slskd, add_track, monkeypatch, base):
    add_track("lost", status="download_queued", download_id="1", **SOURCE)
    add_track("ready", status="downloading", download_id="2", username="p", filename="a\\Ready.mp3", filesize=4)
    (base / "downloads/Ready.mp3").write_bytes(b"data")
    downloads.poll_transfers()
    assert get_track("lost")["status"] == "download_queued"
    later = time.time() + downloads.MISSING_SECONDS + 1
    monkeypatch.setattr(downloads.time, "time", lambda: later)
    downloads.poll_transfers()
    assert get_track("lost")["status"] == "retry_queued"
    assert (get_track("ready")["status"], get_track("ready")["local_path"]) == ("downloaded", "Загрузки/Ready.mp3")


def test_stalled_peer_is_replaced_only_after_timeout(client, slskd, add_track):
    add_track(status="download_queued", download_id="1", download_requested_at=time.time() - 1, **SOURCE)
    slskd.transfers = [{"username": "peer", "id": "1", "filename": FILE, "state": "Queued, Remotely"}]
    downloads.poll_transfers()
    assert get_track("t")["status"] == "download_queued"
    db.update_track("t", download_requested_at=time.time() - 6)
    downloads.poll_transfers()
    assert get_track("t")["status"] == "retry_queued"
    assert ("DELETE", "/transfers/downloads/peer/1") in slskd.calls


def test_pause_survives_restart(client):
    client.post("/api/control", json={"action": "stop"})
    state.pause_event.clear()
    state.load_pause()
    assert client.get("/api/control").json["paused"]
    client.post("/api/tracks", json={"tracks": "a"})
    assert not settings()["paused"]


def test_stop_clear_cancels_transfers_and_searches(client, slskd, add_track):
    add_track("s", status="searching", search_id="S")
    add_track("d", status="downloading", download_id="D", **SOURCE)
    client.post("/api/tracks/stop-clear")
    assert ("PUT", "/searches/S") in slskd.calls and ("DELETE", "/transfers/downloads/peer/D") in slskd.calls
    assert client.get("/api/tracks").json == []


def test_list_pages_filters_and_counts_everything(client, add_track):
    for name in ("a", "b"):
        client.post("/api/tracks", json={"tracks": "\n".join(f"{name} Трек {i}" for i in range(500)), "start": False})
    add_track("bad", status="error", search_seconds_total=3)
    response = client.get("/api/tracks?limit=10&offset=995")
    assert (len(response.json), response.headers["X-Total-Count"]) == (6, "1001")
    assert client.get("/api/tracks?q=трек 499").headers["X-Total-Count"] == "2"
    assert [row["id"] for row in client.get("/api/tracks?group=failed").json] == ["bad"]
    assert client.get("/api/tracks?group=zzz").status_code == 400
    summary = client.get("/api/tracks/summary").json
    assert (summary["total"], summary["groups"]["waiting"], summary["groups"]["failed"], summary["search_seconds"]) == (1001, 1000, 1, 3)


@pytest.mark.parametrize("body", [{"tracks": [1]}, [1], {"tracks": None}, {}])
def test_bad_bodies_are_rejected(client, body):
    assert client.post("/api/tracks", json=body).status_code == 400


def test_retry_with_new_query(client, add_track):
    add_track(status="not_found", download_retry_count=5, download_attempted_sources='[["a","b"]]', **{"pass": 3})
    assert client.post("/api/tracks/t/retry", json={"query": " New  name "}).status_code == 200
    track = get_track("t")
    assert (track["title"], track["query"], track["status"], track["pass"], track["download_retry_count"]) == ("New name", "New name", "queued", 1, 0)
    assert client.post("/api/tracks/t/retry").status_code == 409
    assert client.post("/api/tracks/none/retry").status_code == 404


def test_user_can_choose_another_file(client, slskd, add_track):
    add_track(status="claimed", download_enabled=0)
    slskd.responses = [peer_response(), peer_response("Nujabes\\Feather (Live).mp3", "second")]
    searches.process_track("t")
    assert get_track("t")["status"] == "found"
    items = client.get("/api/tracks/t/candidates").json["items"]
    assert len(items) == 2
    client.post("/api/tracks/t/download")
    assert client.post("/api/tracks/t/download", json=items[0]).status_code == 409
    assert client.post("/api/tracks/t/download", json={"username": "x", "filename": "y"}).status_code == 400
    assert client.post("/api/tracks/t/download", json=items[1]).status_code == 200
    assert (get_track("t")["username"], get_track("t")["status"]) == ("second", "download_queued")
    assert ("DELETE", "/transfers/downloads/peer/new") in slskd.calls


def test_stale_monitor_does_not_overwrite_user_choice(client, add_track):
    add_track(status="download_queued", **SOURCE)
    old = get_track("t")
    db.update_track("t", username="other")
    assert not downloads.recover_download(old, {}, "x", cancel=False)
    assert get_track("t")["status"] == "download_queued"


def test_move_is_retried_until_file_appears(client, add_track, base):
    add_track(status="downloaded", move_attempts=12, **SOURCE)
    downloads.move_pending_files()
    assert get_track("t")["move_attempts"] == 13
    (base / "downloads/Feather.mp3").write_bytes(b"data")
    assert client.post("/api/tracks/t/move").status_code == 200
    downloads.move_pending_files()
    assert get_track("t")["local_path"] == "Загрузки/Feather.mp3"


def test_playlist_from_shown_items_queue_and_delete(client, base):
    created = client.post("/api/playlists", json={"mode": "genre_tracks", "query": "jazz", "name": "Джаз",
                                                  "items": [{"artist": "A", "title": "B", "url": "javascript:x"}, {"artist": "C"}]})
    playlist_id = created.json["playlist_id"]
    assert created.status_code == 201 and created.json["items"][0]["url"] == ""
    assert client.post(f"/api/playlists/{playlist_id}/queue").json["added"] == 2
    db.update_track(client.get("/api/tracks").json[0]["id"], status="not_found")
    again = client.post(f"/api/playlists/{playlist_id}/queue").json
    assert (again["added"], again["retried"], again["skipped"]) == (0, 1, 1)
    assert (base / "playlists/Джаз.m3u").is_file()
    assert client.delete(f"/api/playlists/{playlist_id}").status_code == 200
    assert not (base / "playlists/Джаз.m3u").exists()
    assert client.get("/api/playlists").json == {"playlists": []}
    assert len(client.get("/api/tracks").json) == 2
    assert client.delete(f"/api/playlists/{playlist_id}").status_code == 404


def test_long_playlist_names_stay_unique(client):
    names = {client.post("/api/playlists", json={"name": "я" * 130, "items": [{"artist": "A"}]}).json["name"] for _ in range(3)}
    assert len(names) == 3 and max(map(len, names)) <= 120


def test_pages_and_health(client):
    assert client.get("/").status_code == 200
    assert client.get("/api/health/queue").json["state"] == "attention"
    assert client.get("/api/health/live").status_code == 503


def test_retry_keeps_search_only_mode(client, add_track):
    add_track(status="found", download_enabled=0, **SOURCE)
    client.post("/api/tracks/t/retry")
    assert (get_track("t")["status"], get_track("t")["download_enabled"]) == ("queued", 0)


@pytest.mark.parametrize("version,before,after", [(1, "600", 5), (1, "90", 90), (2, "600", 600)])
def test_stall_default_of_006_is_reverted_once(client, version, before, after):
    db.save_settings({"download_stall_seconds": before})
    with connect() as conn:
        conn.execute(f"PRAGMA user_version={version}")
    db.init_db()
    assert settings()["download_stall_seconds"] == after
