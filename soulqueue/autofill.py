"""Запас новых треков в «Моей волне» и очистка всех волн от прослушанного.

Что прослушано, сервис узнаёт у Navidrome, поэтому плееру ничего сообщать не нужно. Заказы зависят только
от запаса, а не от времени: пока музыку не слушают, запас не тратится и новых заказов нет.

У волн по запросу запаса нет: они ситуативные, и продолжение подбирается, только когда его просит плеер.
"""
import datetime
import logging
import threading
import time

from . import library, navidrome, playlists, portions, prefs, state, wave, waves
from .config import WAVE_NAME, WAVE_PLAYLIST_ID
from .db import as_person, connect, person, save_settings, settings
from .playlists import UNFINISHED

log = logging.getLogger("soulqueue")
PORTION = 15
QUIET_SECONDS = 2 * 3600  # после такого перерыва прослушанное убирается из плейлиста
KEEP_HEARD = 5            # столько прослушанных остаётся, если нового нет: из пустого плейлиста волну не запустить
MAX_TRIES = 3             # столько заказов подряд, от которых не появилось ни одного трека, идут с обычной паузой
ORDER_PAUSE = 300         # не чаще одного заказа за это время
# Дальше заказы не прекращаются, а становятся всё реже: сбой мог пройти, а слушать пока нечего.
LONG_PAUSES = (1800, 3600, 2 * 3600, 4 * 3600, 6 * 3600)
FRESH_SECONDS = 1800      # трек старше ещё ищется, но в запас уже не засчитывается
MAX_BACKLOG = 30          # при таком числе незаконченных треков новые не заказываются
SHARED_SECONDS = 600      # столько времени заказ плеера может получить порцию автопополнения вместо новой
STRAGGLERS = 5
SKIP_PLAYS = 4            # со стольких прослушиваний подряд по порядку плейлиста видно, что слушают не вперемешку
FIRST_PLAYS, PLAYS = 1000, 100

RECENT = 20               # из стольких последних прослушанных выбираются отправные точки для волны по запросу


class Watched:
    """«Моя волна», за прослушиванием которой следит сервис: какая порция заказана последней и когда."""

    def __init__(self, playlist_id, name):
        self.playlist_id, self.name = playlist_id, name
        self.id, self.at = None, 0.0

    def heard(self):
        return float(settings()["wave_last_heard"])

    def save_heard(self, at):
        # Новое прослушивание снова разрешает автопополнение.
        save_settings({"wave_last_heard": at, "wave_autofill_tries": 0})

    def note(self, text):
        wave.log_event("auto", f"{self.name}: {text}")


class WatchedRequest(Watched):
    """То же для одной из волн по запросу. run — её порция: пока волна та же, номер не меняется."""

    def __init__(self, one):
        super().__init__(one.playlist_id, waves.title(one) or wave.name_of(one.playlist_id))
        self.run = one.run

    def heard(self):
        one = waves.get(self.playlist_id)
        return one.heard if one else 0

    def save_heard(self, at):
        waves.mark_heard(self.playlist_id, at)


class Listener:
    """Автопополнение одного человека: его волны и что известно о его прослушиваниях. Чтение прослушиваний у всех волн общее."""

    def __init__(self):
        self.mine = Watched(playlists.own_id(WAVE_PLAYLIST_ID), playlists.own_name(WAVE_NAME))
        self.requests = {}
        self.error, self.caught_up, self.failures, self.waiting = None, False, 0, None


listeners, listeners_lock = {}, threading.Lock()


def own():
    """Состояние того, для кого идёт работа."""
    with listeners_lock:
        if person.get() not in listeners:
            listeners[person.get()] = Listener()
        return listeners[person.get()]


def forget(person_id):
    with listeners_lock:
        listeners.pop(person_id, None)


def enabled():
    return settings()["wave_autofill"] == "true"


def played_at(song):
    """Время последнего прослушивания; 0 — не слушали."""
    try:
        value = datetime.datetime.fromisoformat(str(song.get("playDate") or ""))
    except ValueError:
        return 0
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return max(0, value.timestamp())


def read_plays():
    """Недавние прослушивания в Navidrome: [(путь к файлу, время, номер песни)]."""
    songs = navidrome.last_played(PLAYS if own().caught_up else FIRST_PLAYS)
    own().caught_up = True
    return [(song.get("path"), at, song.get("id")) for song in songs if (at := played_at(song))]


def mark_heard(watched, plays):
    """Отметить прослушанные треки плейлиста."""
    last = 0
    with connect() as db:
        rows = db.execute("SELECT id,path,heard_at,fresh_from,navidrome_id FROM playlist_entries WHERE playlist_id=?", (watched.playlist_id,)).fetchall()
        for row in rows:
            at = max((at for path, at, song in plays if at > row["fresh_from"]
                      and (navidrome.same_path(path, row["path"]) or song and song == row["navidrome_id"])), default=0)
            last = max(last, at)
            if at and not row["heard_at"]:
                db.execute("UPDATE playlist_entries SET heard_at=? WHERE id=?", (at, row["id"]))
    if last > watched.heard():
        watched.save_heard(last)


def skipped(entries):
    """Непрослушанные треки между прослушанными за последний заход: их пролистали.

    Если слушали вперемешку, порядок ничего не говорит о пропусках, и такие треки остаются новыми.
    """
    heard = sorted((entry for entry in entries if entry["heard_at"]), key=lambda entry: entry["heard_at"])
    visit = heard[-1:]
    for entry in reversed(heard[:-1]):
        if visit[0]["heard_at"] - entry["heard_at"] > QUIET_SECONDS:
            break
        visit.insert(0, entry)
    positions = [entry["position"] for entry in visit]
    if len(visit) < SKIP_PLAYS or positions != sorted(positions):
        return []
    return [entry for entry in entries if not entry["heard_at"] and positions[0] < entry["position"] < positions[-1]]


def stock(watched):
    """(записи плейлиста, пропущенные, сколько новых готово, сколько свежих в работе, сколько всего в работе)."""
    entries = playlists._playlist_entries(watched.playlist_id)
    passed = skipped(entries)
    ready = sum(not entry["heard_at"] for entry in entries) - len(passed)
    with connect() as db:
        row = db.execute(f"""SELECT COUNT(*) AS every,COALESCE(SUM(created>?),0) AS fresh FROM tracks t
            WHERE playlist_id=? AND created>=? AND download_enabled=1 AND {UNFINISHED}""",
                         (time.time() - FRESH_SECONDS, watched.playlist_id, playlists.begun_at(watched.playlist_id))).fetchone()
    return entries, passed, ready, row["fresh"] + library.waiting(watched.playlist_id), row["every"]


def tidy(watched, entries, passed):
    """После перерыва убрать из плейлиста прослушанное и пропущенное. Файлы и записи о них остаются."""
    if time.time() - watched.heard() < QUIET_SECONDS:
        return False
    skipped_ids = {entry["id"] for entry in passed}
    old = [entry for entry in entries if entry["heard_at"] or entry["id"] in skipped_ids]
    if len(old) == len(entries):
        old.sort(key=lambda entry: (entry["heard_at"] or 0, entry["position"]))
        old = old[:-KEEP_HEARD]
    if not old:
        return False
    playlists.hide_entries([entry["id"] for entry in old], skipped_ids)
    if watched is not own().mine:
        portions.hide(watched.run, [entry["path"] for entry in old])
    missed = sum(entry["id"] in skipped_ids for entry in old)
    watched.note(f"убрано из плейлиста: прослушанных {len(old) - missed}, пропущенных {missed}. Файлы остались на диске")
    return True


def brought_something():
    """Появились ли в «Моей волне» новые треки после последнего заказа."""
    last = float(settings()["wave_autofill_at"])
    return any(playlists.added_at(entry) > last for entry in playlists._playlist_entries(own().mine.playlist_id))


def settle_order():
    """Чем кончился прошлый заказ. Попыткой считается только тот, что ничего не принёс.

    Заказ, на который не ответил ни один источник, тоже не в счёт: виновата связь, а не вкусы.
    """
    if int(settings()["wave_autofill_tries"]) and brought_something():
        save_settings({"wave_autofill_tries": 0})
    saved = settings()
    # Номер хранится в базе: подбор могло прервать и выключение сервера.
    portion = saved["wave_autofill_portion"]
    if not portion or wave.current_run(own().mine.playlist_id):
        return
    values = {"wave_autofill_portion": ""}
    if portions.unreachable(portion):
        own().failures += 1
        values["wave_autofill_tries"] = max(0, int(saved["wave_autofill_tries"]) - 1)
    else:
        own().failures = 0
    save_settings(values)


def next_order_at():
    """Раньше какого времени новый заказ не делается."""
    saved = settings()
    tries, last = int(saved["wave_autofill_tries"]), float(saved["wave_autofill_at"])
    if own().failures:
        pause = min(LONG_PAUSES[0], ORDER_PAUSE * 2 ** (own().failures - 1))
    elif tries < MAX_TRIES:
        pause = ORDER_PAUSE
    else:
        pause = LONG_PAUSES[min(tries - MAX_TRIES, len(LONG_PAUSES) - 1)]
    # Часы сервера могли перевести назад: заказ из будущего не должен останавливать пополнение.
    return last + pause if last <= time.time() else 0


def obstacle():
    """Что мешает заказу прямо сейчас, понятными словами, или None."""
    if state.pause_event.is_set():
        return "поиск остановлен"
    if state.slskd_error:
        return state.slskd_error
    return None if state.slskd_checked else "проверяю связь с slskd"


def order(ready, fresh, every):
    """Заказать порцию «Моей волны», если запас мал. Паузу, поставленную пользователем, автопополнение не снимает."""
    settle_order()
    stock_size = prefs.number("stock")
    short = ready + fresh < stock_size
    if not short or every >= MAX_BACKLOG or obstacle() or wave.current_run(own().mine.playlist_id):
        return
    tries, at = int(settings()["wave_autofill_tries"]), next_order_at()
    if time.time() < at:
        if tries >= MAX_TRIES and own().waiting != tries:
            own().waiting = tries
            own().mine.note(f"новых треков мало ({ready}), но {tries} заказа подряд не помогли. "
                      f"Следующий — {time.strftime('%d.%m в %H:%M', time.localtime(at))} или раньше, если вы что-нибудь послушаете")
        return
    portion, started = wave.start(PORTION, level := wave.saved_level(), "all", quick=0)
    if not started:
        return
    own().mine.id, own().mine.at = portion, time.time()
    save_settings({"wave_autofill_tries": tries + 1, "wave_autofill_at": own().mine.at, "wave_autofill_portion": portion})
    own().mine.note(f"новых треков готово {ready}, в работе {fresh}, нужно {stock_size}. Заказано ещё {PORTION}: {wave.LEVELS[level].lower()}, все источники")


def exists(watched):
    """Первый подбор всегда запускает пользователь; удалённый плейлист сам не возвращается."""
    with connect() as db:
        return bool(db.execute("SELECT 1 FROM recommendation_playlists WHERE id=?", (watched.playlist_id,)).fetchone())


def watched_request(one):
    """Состояние сохранённой волны; начатая заново начинает и его."""
    requests = own().requests
    if one.playlist_id not in requests or requests[one.playlist_id].run != one.run:
        requests[one.playlist_id] = WatchedRequest(one)
    return requests[one.playlist_id]


def saved_requests():
    """Волны по запросу, за прослушиванием которых нужно следить."""
    return [watched for one in waves.listing() if exists(watched := watched_request(one))]


def check():
    library.release(own().mine.playlist_id)   # Последние загрузки могли сорваться, и ждать больше некого.
    if not navidrome.configured():
        return
    lists = [own().mine] if enabled() and exists(own().mine) else []
    lists += saved_requests()
    if not lists:
        return
    try:
        plays = read_plays()
    except RuntimeError as exc:
        # Без сведений о прослушанном не заказываем и не убираем ничего.
        if own().error != str(exc):
            wave.log_event("auto", f"Приостановлено: {exc}")
        own().error, own().caught_up = str(exc), False
        return
    if own().error:
        own().error = None
        wave.log_event("auto", "Связь с Navidrome восстановлена, продолжаю")
    for watched in lists:
        mark_heard(watched, plays)
        entries, passed, ready, fresh, every = stock(watched)
        tidy(watched, entries, passed)
        library.drop_missing(entries)
        if watched is own().mine:
            order(ready, fresh, every)


def extend(portion_id, about=None, quick=wave.QUICK):
    """Продолжить волну по запросу по просьбе плеера: в его очереди она кончается.

    Вернуть, начат ли подбор; None — такой волны больше нет. about нужен, только если сервис не помнит, о чём она.
    """
    one = waves.by_run(portion_id)
    if not one or wave.current_run(one.playlist_id) not in (None, portion_id):
        return None
    run, known, request = one.run, one.about, watched_request(one)
    if not known and not about:
        raise ValueError("Неизвестно, о чём эта волна: передайте about.")
    if not known:
        waves.remember(one.playlist_id, about)
    _, _, _, _, every = stock(request)
    recently = time.time() - max(request.at, one.begun) < SHARED_SECONDS
    if every >= MAX_BACKLOG or every > STRAGGLERS and recently and not state.pause_event.is_set():
        return False
    if navidrome.configured():
        try:
            # Половина продолжения подбирается от прослушанного, поэтому последние минуты тоже важны.
            mark_heard(request, read_plays())
        except RuntimeError as exc:
            log.warning("Could not read plays: %s", exc)
    _, started = wave.start(PORTION, wave.saved_level(known or about), "all", job_id=run, about=known or about, recent=playlists.request_heard(one, RECENT), quick=quick)
    if started:
        request.id, request.at = run, time.time()
    return started


def shared_portion():
    """Порция автопополнения, которую ещё есть смысл ждать: плееру не нужно заказывать вторую."""
    if not own().mine.id or time.time() - own().mine.at > SHARED_SECONDS or state.pause_event.is_set():
        return None
    if wave.current_run() == own().mine.id:
        return own().mine.id
    with connect() as db:
        left = db.execute(f"""SELECT COUNT(*) FROM wave_portion_items p JOIN tracks t ON t.id=p.track_id
            WHERE p.portion_id=? AND {UNFINISHED}""", (own().mine.id,)).fetchone()[0]
    return own().mine.id if left > STRAGGLERS else None


def songs_of(entries, search=False):
    """Номера песен Navidrome для записей плейлиста: {путь: номер}. search — спросить Navidrome о тех, чей номер ещё не известен."""
    with connect() as db:
        known = dict(db.execute("SELECT path,navidrome_id FROM wave_portion_items WHERE navidrome_id IS NOT NULL ORDER BY id").fetchall())
    songs = {entry["path"]: known[entry["path"]] for entry in entries if entry["path"] in known}
    songs.update({entry["path"]: entry["navidrome_id"] for entry in entries if entry["navidrome_id"]})
    unknown = {entry["path"]: entry["title"] for entry in entries if entry["path"] not in songs}
    if search and unknown and navidrome.configured():
        songs.update(navidrome.songs_by_path(unknown))
    return songs


def watched_wave(name):
    """Волна по названию из адреса: mine, номер сохранённой волны или request — начатая последней."""
    if name == "mine":
        return own().mine
    one = waves.latest() if name == "request" else waves.by_run(name)
    return watched_request(one) if one else None


def saved_waves():
    """Сохранённые волны по запросу для плеера, начатые последними — первыми."""
    found, kept = waves.listing(), portions.known(one.run for one in waves.listing())
    result = []
    for one in found:
        # О чём волна, начатая до версии 0.0.24, неизвестно, и показать её нечем.
        # Пробные волны из веб-интерфейса плееру не показываются.
        if not one.about or one.run not in kept or wave.kind_of(one.about).section == "test":
            continue
        request = watched_request(one)
        entries, _, ready, _, every = stock(request)
        result.append({"id": one.run, "about": one.about, "title": request.name, "tracks": len(entries), "unheard": ready, "pending": every,
                       "picking": wave.current_run(one.playlist_id) == one.run, "created": one.begun,
                       "heard": one.heard if one.heard > one.begun else None, "replaceable": not one.lasting})
    return result


def forget_wave(one):
    """Убрать сохранённую волну: плейлист и ненайденное уходят, файлы остаются."""
    wave.abandon([one.playlist_id])
    playlists.remove_request(one.playlist_id)
    own().requests.pop(one.playlist_id, None)


def reorder(watched, song_ids):
    """Поставить треки волны в порядок очереди плеера. Остальные остаются на своих местах. Вернуть, изменилось ли что-нибудь.

    По порядку плейлиста сервис судит, что пролистали: переставленный вперёд трек не должен делать пролистанными те, что за ним.
    """
    with playlists.playlist_sync_lock:
        entries = playlists._playlist_entries(watched.playlist_id)
        by_song = {song: path for path, song in songs_of(entries).items()}
        by_path = {entry["path"]: entry for entry in entries}
        moved = [by_path[by_song[song]] for song in dict.fromkeys(song_ids) if song in by_song]
        places = sorted(entry["position"] for entry in moved)
        changes = [(place, entry["id"]) for place, entry in zip(places, moved) if place != entry["position"]]
        if changes:
            with connect() as db:
                db.executemany("UPDATE playlist_entries SET position=? WHERE id=?", changes)
    if changes:
        playlists.sync_navidrome_playlist()
    return bool(changes)


def remove(watched, song_id):
    """Убрать трек из плейлиста волны по просьбе слушателя. Он считается пролистанным, файл остаётся. Вернуть название или None."""
    entries = playlists._playlist_entries(watched.playlist_id)
    songs = songs_of(entries)
    if song_id not in songs.values():
        songs = songs_of(entries, search=True)
    found = [entry for entry in entries if songs.get(entry["path"]) == song_id]
    if not found:
        return None
    ids = [entry["id"] for entry in found]
    playlists.hide_entries(ids, set(ids))
    if watched is not own().mine:
        portions.hide(watched.run, [entry["path"] for entry in found])
    else:
        asked_for(now=True)   # Запас убавил слушатель, и замену нужно искать сразу.
    return found[0]["title"]


def asked_for(now=False):
    """Слушатель сам просит музыку: долгая пауза после неудачных заказов больше не нужна. now — и обычная тоже."""
    own().failures = 0
    save_settings({"wave_autofill_tries": 0, **({"wave_autofill_at": 0} if now else {})})


def started_over(portion_id):
    """Плеер начал «Мою волну» заново: её первая порция заменяет заказ автопополнения."""
    own().mine.id, own().mine.at = portion_id, time.time()
    save_settings({"wave_autofill_tries": 0, "wave_autofill_at": own().mine.at, "wave_autofill_portion": ""})


def mine():
    """«Моя волна» для плеера: готовые треки и то, что уже подобрано, но ещё не скачано."""
    entries = playlists._playlist_entries(own().mine.playlist_id)
    songs = songs_of(entries)
    with connect() as db:
        # Порции автопополнения плеер не заказывал, поэтому незаконченные ищутся здесь.
        ids = [row[0] for row in db.execute(f"""SELECT p.portion_id FROM wave_portion_items p JOIN tracks t ON t.id=p.track_id
            WHERE t.playlist_id=? AND t.created>=? AND p.gone=0 AND p.navidrome_id IS NULL
            AND ({UNFINISHED} OR t.status='downloaded') GROUP BY p.portion_id ORDER BY MAX(p.id) DESC LIMIT 5""",
                                            (own().mine.playlist_id, playlists.begun_at(own().mine.playlist_id)))]
    run = wave.current_run()
    pending = [item for portion_id in reversed(ids) for item in portions.payload(portion_id)["items"] if item["state"] in portions.PENDING]
    return {"portion": run or own().mine.id or (ids[0] if ids else None), "picking": bool(run), "paused": state.pause_event.is_set(),
            "problem": own().error or obstacle(),
            "tracks": [{"navidrome_id": songs[entry["path"]], "added": playlists.added_at(entry)}
                       for entry in entries if entry["path"] in songs],
            "pending": [{name: item[name] for name in ("artist", "title", "source", "state", "percent")} for item in pending]}


def summary():
    """Для интерфейса: включено ли, сколько новых треков готово и что мешает."""
    result = {"enabled": enabled(), "wanted": prefs.number("stock"), "ready": 0, "pending": 0, "problem": None, "next_order": None, "tries": 0}
    if not navidrome.configured():
        result["problem"] = "Navidrome не подключён"
    elif exists(own().mine):
        _, _, result["ready"], result["pending"], _ = stock(own().mine)
        result["problem"] = own().error or obstacle()
        if result["ready"] + result["pending"] < result["wanted"] and (at := next_order_at()) > time.time():
            # Обычная короткая пауза никому не мешает, а о долгой нужно сказать.
            result.update(next_order=at, tries=int(settings()["wave_autofill_tries"]), unreachable=bool(own().failures))
    else:
        result["problem"] = "плейлиста «Моя волна» ещё нет, запустите первый подбор"
    return result


def monitor():
    from . import people  # Он сам пользуется этим модулем.
    while True:
        for person_id in people.everyone():
            # Неверный пароль или сбой у одного не мешает остальным.
            with as_person(person_id):
                try:
                    check()
                except Exception as exc:
                    log.warning("Wave autofill failed: %s", exc)
        time.sleep(60)
