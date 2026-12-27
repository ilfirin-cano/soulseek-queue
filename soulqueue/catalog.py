"""Поиск песен и исполнителей по открытым каталогам: находит то, чего нет в библиотеке, и прощает опечатки."""
import logging
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from difflib import SequenceMatcher

from . import wave_sources as sources

log = logging.getLogger("soulqueue")
KINDS = ("track", "artist")
LIMIT = 20
WAIT_SECONDS = 8    # дольше ответы каталогов не ждут
LATE_SECONDS = 2.5  # а когда кто-то уже нашёл, остальным даётся ещё столько
# Потоки постоянные: клиент YouTube Music создаётся в каждом один раз.
pool = ThreadPoolExecutor(6)


def item_key(artist, title=""):
    """Одинаков у одной и той же песни в результатах поиска и в списке загрузок. Версии в скобках различаются."""
    return f"{sources.norm(artist)}/{sources.norm(title)}"


def _deezer(query, kind):
    if kind == "artist":
        return [{"artist": item["name"], "cover": item.get("picture_medium"), "url": item.get("link")}
                for item in sources.deezer_get("/search/artist", q=query, limit=LIMIT)]
    return [{"artist": item["artist"]["name"], "title": item["title"], "cover": item["album"].get("cover_medium"), "url": item.get("link")}
            for item in sources.deezer_get("/search", q=query, limit=LIMIT)]


def _youtube(query, kind):
    def load():
        found = []
        for _ in range(3):  # YouTube Music время от времени отвечает пустым списком.
            sources.youtube_limit.wait()
            if found := sources.youtube().search(query, filter=f"{'artist' if kind == 'artist' else 'song'}s", limit=LIMIT):
                break
        return found
    result = []
    for item in sources.cached(("youtube find", kind, query.casefold()), lambda: sources.youtube_call(load)) or []:
        cover = (item.get("thumbnails") or [{}])[-1].get("url")
        if kind == "artist":
            result.append({"artist": item.get("artist"), "cover": cover, "url": f"https://music.youtube.com/channel/{item.get('browseId')}"})
        else:
            result.append({"artist": ((item.get("artists") or [{}])[0].get("name")), "title": item.get("title"), "cover": cover,
                           "url": f"https://music.youtube.com/watch?v={item.get('videoId')}"})
    return result


def _yandex(query, kind):
    found = (sources.yandex_get("/search", text=query, type=kind, page=0, nocorrect="false").get(f"{kind}s") or {}).get("results") or []

    def cover(uri):
        return "https://" + uri.replace("%%", "200x200") if uri else None
    if kind == "artist":
        return [{"artist": item.get("name"), "cover": cover((item.get("cover") or {}).get("uri")),
                 "url": f"https://music.yandex.ru/artist/{item['id']}"} for item in found]
    return [{"artist": sources.yandex_artist(item), "title": " ".join(part for part in (item.get("title"), item.get("version") and f"({item['version']})") if part),
             "cover": cover(item.get("coverUri")), "url": f"https://music.yandex.ru/track/{item['id']}"} for item in found]


CATALOGS = {"deezer": _deezer, "youtube": _youtube, "yandex": _yandex}


def _ask(name, query, kind):
    return CATALOGS[name](query, kind)


def _likeness(query, item):
    """Насколько найденное похоже на набранное, 0…1; исполнитель и название могли набрать в любом порядке."""
    artist, title, wanted = sources.norm(item["artist"]), sources.norm(item.get("title")), sources.norm(query)
    return max(SequenceMatcher(None, wanted, text).ratio() for text in (artist + title, title + artist))


def find(query, kind="track"):
    """(результаты, ошибки каталогов). Выше то, что нашли несколько каталогов и что больше похоже на запрос."""
    query = " ".join(str(query or "").split())[:200]
    if kind not in KINDS:
        raise ValueError("Искать можно песню (track) или исполнителя (artist).")
    if not sources.norm(query):
        raise ValueError("Введите, что искать.")
    started = time.monotonic()
    tasks = {pool.submit(_ask, name, query, kind): name for name in CATALOGS}
    until, done, late = started + WAIT_SECONDS, set(), set(tasks)
    while late and time.monotonic() < until:
        fresh, late = wait(late, timeout=until - time.monotonic(), return_when=FIRST_COMPLETED)
        done |= fresh
        if any(not task.exception() and task.result() for task in fresh):
            until = min(until, time.monotonic() + LATE_SECONDS)
    errors = [f"{sources.NAMES[tasks[task]]} отвечает слишком долго" for task in late]
    for task in late:
        task.cancel()
    # Живая запись или ремикс нужны, только если о них спросили: тогда и пометка в скобках остаётся.
    versions = bool(sources.UNWANTED.search(query))
    merged = {}
    for task in sorted(done, key=lambda task: list(CATALOGS).index(tasks[task])):
        name = tasks[task]
        try:
            found = task.result()
        except sources.SourceError as exc:
            errors.append(str(exc))
            continue
        except Exception as exc:
            log.exception("Catalog %s failed", name)
            errors.append(f"{sources.NAMES[name]}: неожиданный ответ ({type(exc).__name__})")
            continue
        seen = set()
        for item in found:
            artist, title = str(item["artist"] or "").strip(), str(item.get("title") or "").strip()
            if kind == "track" and not versions:
                if not sources.wanted(artist, title):
                    continue
                title = sources.clean_title(title)
            if not sources.norm(artist) or kind == "track" and not sources.norm(title):
                continue
            key = item_key(artist, title)
            if key in seen:
                continue
            entry = merged.setdefault(key, {"key": key, "artist": artist, "title": title, "cover": item["cover"], "url": item["url"],
                                            "sources": [], "score": 0})
            entry["cover"] = entry["cover"] or item["cover"]
            entry["sources"].append(sources.NAMES[name])
            entry["score"] += 1 / (1 + len(seen) / 3)
            seen.add(key)
    for entry in merged.values():
        entry["score"] += 2 * _likeness(query, entry)
    best = sorted(merged.values(), key=lambda entry: -entry.pop("score"))[:LIMIT]
    log.info("Catalog search took %.1f s, found %d", time.monotonic() - started, len(best))
    return best, errors
