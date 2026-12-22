"""Клиент Last.fm и сбор рекомендаций."""
import hashlib
import json
import os
import random
import threading
import time

import requests

from .db import settings

lastfm_cache = {}
lastfm_cache_lock = threading.Lock()
lastfm_request_lock = threading.Lock()
lastfm_last_request = 0.0


def lastfm_signature(params, secret):
    message = "".join(f"{key}{params[key]}" for key in sorted(params)
                      if key not in ("format", "callback", "api_sig")) + secret
    return hashlib.md5(message.encode("utf-8")).hexdigest()


def lastfm_call(method, params=None, signed=False):
    global lastfm_last_request
    cfg = settings()
    if not cfg["lastfm_api_key"]:
        raise ValueError("Укажите API key Last.fm во вкладке рекомендаций.")
    values = {"method": method, "api_key": cfg["lastfm_api_key"], "format": "json"}
    values.update(params or {})
    if cfg["lastfm_session_key"] and method not in ("auth.getToken", "auth.getSession"):
        values["sk"] = cfg["lastfm_session_key"]
        signed = True
    if signed:
        if not cfg["lastfm_shared_secret"]:
            raise ValueError("Укажите Shared Secret Last.fm.")
        values["api_sig"] = lastfm_signature(values, cfg["lastfm_shared_secret"])
    with lastfm_request_lock:
        delay = 0.35 - (time.monotonic() - lastfm_last_request)
        if delay > 0:
            time.sleep(delay)
        lastfm_last_request = time.monotonic()
        proxy_url = os.environ.get("LASTFM_PROXY_URL", "").rstrip("/")
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        response = requests.get("https://ws.audioscrobbler.com/2.0/", params=values,
                                headers={"User-Agent": "SoulseekQueue/1.0 (Last.fm recommendations)"},
                                proxies=proxies, timeout=20)
    response.raise_for_status()
    data = response.json()
    if "error" in data:
        raise ValueError(f"Last.fm ({data['error']}): {data.get('message', 'ошибка API')}")
    return data


def lastfm_items(data, container, child):
    value = (data.get(container) or {}).get(child, [])
    if isinstance(value, dict):
        return [value]
    return value if isinstance(value, list) else []


def lastfm_artist_name(value):
    if isinstance(value, dict):
        return str(value.get("name") or value.get("#text") or "")
    return str(value or "")


def lastfm_recommendations(body):
    cfg = settings()
    mode = str(body.get("mode", "top_tracks"))
    period = str(body.get("period", "overall"))
    limit = max(1, min(50, int(body.get("limit", 25))))
    candidate_limit = min(200, max(50, limit * 5))
    query = str(body.get("query", "")).strip()
    cache_key = json.dumps([mode, period, query.casefold(), str(body.get("artist", "")).casefold(), limit, cfg["lastfm_username"]], ensure_ascii=False)
    now = time.time()
    with lastfm_cache_lock:
        cached = lastfm_cache.get(cache_key)
        if mode != "recent_tracks" and cached and now - cached[0] < 600:
            return random.sample(cached[1], min(limit, len(cached[1])))
    user = cfg["lastfm_username"]
    if mode in ("top_tracks", "recent_tracks", "loved_tracks", "top_artists") and (not user or not cfg["lastfm_session_key"]):
        raise ValueError("Подключите Last.fm: нужны API key, Shared Secret и авторизация аккаунта.")
    found = []
    if mode in ("top_tracks", "recent_tracks", "loved_tracks"):
        if mode == "top_tracks":
            seeds = lastfm_items(lastfm_call("user.getTopTracks", {"user": user, "period": period, "limit": 8}), "toptracks", "track")
        elif mode == "recent_tracks":
            seeds = lastfm_items(lastfm_call("user.getRecentTracks", {"user": user, "limit": 100}), "recenttracks", "track")
            seeds = [seed for seed in seeds
                     if seed.get("name") and lastfm_artist_name(seed.get("artist", {}))]
            # Build a broader candidate pool from several randomly selected recent
            # listening seeds, as the earlier implementation did. A single seed
            # made repeated playlists cluster around one track/artist.
            seeds = random.sample(seeds, min(8, len(seeds)))
        else:
            seeds = lastfm_items(lastfm_call("user.getLovedTracks", {"user": user, "limit": 8}), "lovedtracks", "track")
        for seed in seeds[:8]:
            artist_name = lastfm_artist_name(seed.get("artist", {}))
            track_name = seed.get("name", "")
            if artist_name and track_name:
                similar = lastfm_items(lastfm_call("track.getSimilar", {"artist": artist_name, "track": track_name, "limit": 100 if mode == "recent_tracks" else candidate_limit, "autocorrect": 1}), "similartracks", "track")
                found.extend({"artist": lastfm_artist_name(item.get("artist")),
                              "title": item.get("name", ""), "match": item.get("match"), "source": f"Похоже на {artist_name} — {track_name}", "url": item.get("url", ""), "type": "track"} for item in similar)
    elif mode == "top_artists":
        seeds = lastfm_items(lastfm_call("user.getTopArtists", {"user": user, "period": period, "limit": 3}), "topartists", "artist")
        for seed in seeds[:3]:
            seed_name = seed.get("name", "")
            similar = lastfm_items(lastfm_call("artist.getSimilar", {"artist": seed_name, "limit": candidate_limit, "autocorrect": 1}), "similarartists", "artist")
            for artist in similar[:3]:
                name = artist.get("name", "")
                tracks = lastfm_items(lastfm_call("artist.getTopTracks", {"artist": name, "limit": candidate_limit, "autocorrect": 1}), "toptracks", "track") if name else []
                found.extend({"artist": name, "title": track.get("name", ""), "match": artist.get("match"),
                              "source": f"Похож на {seed_name}", "url": track.get("url", ""), "type": "track"} for track in tracks)
    elif mode == "genre_tracks":
        if not query:
            raise ValueError("Введите жанр или тег.")
        tracks = lastfm_items(lastfm_call("tag.getTopTracks", {"tag": query, "limit": candidate_limit}), "tracks", "track")
        found = [{"artist": lastfm_artist_name(track.get("artist")),
                  "title": track.get("name", ""), "match": None, "source": f"Жанр: {query}", "url": track.get("url", ""), "type": "track"} for track in tracks]
    elif mode == "genre_artists":
        if not query:
            raise ValueError("Введите жанр или тег.")
        artists = lastfm_items(lastfm_call("tag.getTopArtists", {"tag": query, "limit": candidate_limit}), "topartists", "artist")
        found = [{"artist": item.get("name", ""), "title": "", "match": None, "source": f"Жанр: {query}", "url": item.get("url", ""), "type": "artist"} for item in artists]
    elif mode == "similar_artist":
        if not query:
            raise ValueError("Введите исполнителя.")
        artists = lastfm_items(lastfm_call("artist.getSimilar", {"artist": query, "limit": candidate_limit, "autocorrect": 1}), "similarartists", "artist")
        found = [{"artist": item.get("name", ""), "title": "", "match": item.get("match"), "source": f"Похож на {query}", "url": item.get("url", ""), "type": "artist"} for item in artists]
    elif mode == "similar_track":
        artist = str(body.get("artist", "")).strip()
        if not artist or not query:
            raise ValueError("Введите исполнителя и название трека.")
        tracks = lastfm_items(lastfm_call("track.getSimilar", {"artist": artist, "track": query, "limit": candidate_limit, "autocorrect": 1}), "similartracks", "track")
        found = [{"artist": lastfm_artist_name(item.get("artist")),
                  "title": item.get("name", ""), "match": item.get("match"), "source": f"Похоже на {artist} — {query}", "url": item.get("url", ""), "type": "track"} for item in tracks]
    else:
        raise ValueError("Неизвестный способ рекомендаций.")
    deduped, seen = [], set()
    for item in found:
        key = (item.get("artist", "").casefold(), item.get("title", "").casefold())
        if key != ("", "") and key not in seen:
            seen.add(key)
            deduped.append(item)
    with lastfm_cache_lock:
        lastfm_cache[cache_key] = (now, deduped)
    return random.sample(deduped, min(limit, len(deduped)))
