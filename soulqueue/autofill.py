"""Автопополнение «Моей волны» и «Волны по запросу»: запас новых треков к следующему заходу и очистка от прослушанного.

Что прослушано, сервис узнаёт у Navidrome, поэтому плееру ничего сообщать не нужно. Заказы зависят только
от запаса, а не от времени: пока музыку не слушают, запас не тратится и новых заказов нет.
"""
import datetime
import logging
import time

from . import navidrome, playlists, portions, state, wave
from .config import DOWNLOADING, REQUEST_PLAYLIST_ID, RUNNING_SEARCHES, STATUS_GROUPS, WAVE_PLAYLIST_ID, sql_list
from .db import connect, save_settings, settings

log = logging.getLogger("soulqueue")
STOCK = 10                # столько непрослушанных треков должно быть готово
PORTION = 15
QUIET_SECONDS = 2 * 3600  # после такого перерыва прослушанное убирается из плейлиста
KEEP_HEARD = 5            # столько прослушанных остаётся, если нового нет: из пустого плейлиста волну не запустить
MAX_TRIES = 3             # столько заказов подряд без единого нового прослушивания
ORDER_PAUSE = 300         # не чаще одного заказа за это время
FRESH_SECONDS = 1800      # трек старше ещё ищется, но в запас уже не засчитывается
MAX_BACKLOG = 30          # при таком числе незаконченных треков новые не заказываются
SHARED_SECONDS = 600      # столько времени заказ плеера может получить порцию автопополнения вместо новой
STRAGGLERS = 5
SKIP_PLAYS = 4            # со стольких прослушиваний подряд по порядку плейлиста видно, что слушают не вперемешку
FIRST_PLAYS, PLAYS = 1000, 100
WAITING = tuple(status for status in STATUS_GROUPS["waiting"] if status != "staged")
UNFINISHED = sql_list((*WAITING, *RUNNING_SEARCHES, *DOWNLOADING))

RECENT = 20               # из стольких последних прослушанных выбираются отправные точки для волны по запросу


class Refill:
    """Автопополнение одного плейлиста: где хранятся его счётчики, какая порция заказана последней и когда."""

    def __init__(self, playlist_id, name, heard_key, tries_key):
        self.playlist_id, self.name, self.heard_key, self.tries_key = playlist_id, name, heard_key, tries_key
        self.reset()

    def reset(self, run=None):
        self.id, self.at, self.gave_up, self.run = None, 0.0, False, run

    def note(self, text):
        wave.log_event("auto", f"{self.name}: {text}")


MINE = Refill(WAVE_PLAYLIST_ID, wave.PLAYLIST_NAME, "wave_last_heard", "wave_autofill_tries")
REQUEST = Refill(REQUEST_PLAYLIST_ID, wave.REQUEST_NAME, "wave_request_last_heard", "wave_request_tries")
# Чтение прослушиваний общее для обоих плейлистов.
current = {"error": None, "caught_up": False}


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
    """Недавние прослушивания в Navidrome: [(путь к файлу, время)]."""
    songs = navidrome.last_played(PLAYS if current["caught_up"] else FIRST_PLAYS)
    current["caught_up"] = True
    return [(song.get("path"), at) for song in songs if (at := played_at(song))]


def mark_heard(refill, plays):
    """Отметить прослушанные треки плейлиста. Новое прослушивание снова разрешает заказы."""
    last = 0
    with connect() as db:
        rows = db.execute("SELECT id,path,heard_at,fresh_from FROM playlist_entries WHERE playlist_id=?", (refill.playlist_id,)).fetchall()
        for row in rows:
            at = max((at for path, at in plays if at > row["fresh_from"] and navidrome.same_path(path, row["path"])), default=0)
            last = max(last, at)
            if at and not row["heard_at"]:
                db.execute("UPDATE playlist_entries SET heard_at=? WHERE id=?", (at, row["id"]))
    if last > float(settings()[refill.heard_key]):
        save_settings({refill.heard_key: last, refill.tries_key: 0})
        refill.gave_up = False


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


def stock(refill):
    """(записи плейлиста, пропущенные, сколько новых готово, сколько свежих в работе, сколько всего в работе)."""
    entries = playlists._playlist_entries(refill.playlist_id)
    passed = skipped(entries)
    ready = sum(not entry["heard_at"] for entry in entries) - len(passed)
    with connect() as db:
        row = db.execute(f"""SELECT COUNT(*) AS every,COALESCE(SUM(created>?),0) AS fresh FROM tracks
            WHERE playlist_id=? AND download_enabled=1 AND status IN {UNFINISHED}""",
                         (time.time() - FRESH_SECONDS, refill.playlist_id)).fetchone()
    return entries, passed, ready, row["fresh"], row["every"]


def tidy(refill, entries, passed):
    """После перерыва убрать из плейлиста прослушанное и пропущенное. Файлы и записи о них остаются."""
    if time.time() - float(settings()[refill.heard_key]) < QUIET_SECONDS:
        return False
    skipped_ids = {entry["id"] for entry in passed}
    old = [entry for entry in entries if entry["heard_at"] or entry["id"] in skipped_ids]
    if len(old) == len(entries):
        old.sort(key=lambda entry: (entry["heard_at"] or 0, entry["position"]))
        old = old[:-KEEP_HEARD]
    if not old:
        return False
    playlists.hide_entries([entry["id"] for entry in old])
    if refill is REQUEST:
        portions.hide(refill.run, [entry["path"] for entry in old])
    missed = sum(entry["id"] in skipped_ids for entry in old)
    refill.note(f"убрано из плейлиста: прослушанных {len(old) - missed}, пропущенных {missed}. Файлы остались на диске")
    return True


def order(refill, ready, fresh, every):
    """Заказать порцию, если запас мал. Паузу, поставленную пользователем, автопополнение не снимает."""
    if ready + fresh >= STOCK or every >= MAX_BACKLOG or state.pause_event.is_set() or wave.current_run(refill.playlist_id):
        return
    if time.time() - refill.at < ORDER_PAUSE:
        return
    tries = int(settings()[refill.tries_key])
    if tries >= MAX_TRIES:
        if not refill.gave_up:
            refill.gave_up = True
            refill.note(f"новых треков мало ({ready}), но {MAX_TRIES} заказа подряд не помогли. "
                        "Следующий будет, когда вы что-нибудь послушаете")
        return
    if refill is REQUEST:
        run, about = playlists.request_wave()
        if run != refill.run:
            return  # За время проверки пользователь начал другую волну.
        # Дописывается в ту же порцию, поэтому плеер продолжает следить за прежним номером.
        portion, started = wave.start(PORTION, "known", "all", job_id=run, about=about, recent=playlists.request_heard(RECENT))
    else:
        portion, started = wave.start(PORTION, "known", "all")
    if not started:
        return
    refill.id, refill.at = portion, time.time()
    save_settings({refill.tries_key: tries + 1})
    refill.note(f"новых треков готово {ready}, в работе {fresh}, нужно {STOCK}. Заказано ещё {PORTION}: известное, все источники")


def exists(refill):
    """Первый подбор всегда запускает пользователь; удалённый плейлист сам не возвращается."""
    with connect() as db:
        return bool(db.execute("SELECT 1 FROM recommendation_playlists WHERE id=?", (refill.playlist_id,)).fetchone())


def refillable():
    """Плейлисты, которые есть чем пополнять. О чём волна, начатая до появления её автопополнения, неизвестно."""
    found = [MINE] if exists(MINE) else []
    run, about = playlists.request_wave()
    if about and exists(REQUEST):
        if REQUEST.run != run:
            REQUEST.reset(run)
        found.append(REQUEST)
    return found


def check():
    if not enabled() or not navidrome.configured() or not (refills := refillable()):
        return
    try:
        plays = read_plays()
    except RuntimeError as exc:
        # Без сведений о прослушанном не заказываем и не убираем ничего.
        if current["error"] != str(exc):
            wave.log_event("auto", f"Приостановлено: {exc}")
        current.update(error=str(exc), caught_up=False)
        return
    if current["error"]:
        current["error"] = None
        wave.log_event("auto", "Связь с Navidrome восстановлена, продолжаю")
    for refill in refills:
        mark_heard(refill, plays)
        entries, passed, ready, fresh, every = stock(refill)
        tidy(refill, entries, passed)
        order(refill, ready, fresh, every)


def extend(portion_id, about=None):
    """Продолжить волну по запросу по просьбе плеера: у него она кончается, даже если непрослушанного ещё много.

    Вернуть, начат ли подбор; None — это уже не текущая волна. about нужен, только если сервис не помнит, о чём она.
    """
    run, known = playlists.request_wave()
    if run != portion_id or wave.current_run(REQUEST_PLAYLIST_ID) not in (None, portion_id):
        return None
    if not known and not about:
        raise ValueError("Неизвестно, о чём эта волна: передайте about.")
    if not known:
        playlists.remember_request(about)
    if REQUEST.run != run:
        REQUEST.reset(run)
    _, _, _, _, every = stock(REQUEST)
    recently = time.time() - max(REQUEST.at, float(settings()["wave_request_from"])) < SHARED_SECONDS
    if every >= MAX_BACKLOG or every > STRAGGLERS and recently and not state.pause_event.is_set():
        return False
    _, started = wave.start(PORTION, "known", "all", job_id=run, about=known or about, recent=playlists.request_heard(RECENT))
    if started:
        REQUEST.id, REQUEST.at = run, time.time()
    return started


def growing(portion_id):
    """Будет ли сервис ещё дописывать треки в эту порцию: так пополняется только текущая волна по запросу."""
    run, about = playlists.request_wave()
    return bool(about and run == portion_id and enabled() and navidrome.configured() and not current["error"]
                and not state.pause_event.is_set() and int(settings()[REQUEST.tries_key]) < MAX_TRIES and exists(REQUEST))


def shared_portion():
    """Порция автопополнения, которую ещё есть смысл ждать: плееру не нужно заказывать вторую."""
    if not MINE.id or time.time() - MINE.at > SHARED_SECONDS or state.pause_event.is_set():
        return None
    if wave.current_run() == MINE.id:
        return MINE.id
    with connect() as db:
        left = db.execute(f"""SELECT COUNT(*) FROM wave_portion_items p JOIN tracks t ON t.id=p.track_id
            WHERE p.portion_id=? AND t.status IN {UNFINISHED}""", (MINE.id,)).fetchone()[0]
    return MINE.id if left > STRAGGLERS else None


def summary():
    """Для интерфейса: включено ли, сколько новых треков готово и что мешает. request — то же о волне по запросу."""
    result = {"enabled": enabled(), "wanted": STOCK, "ready": 0, "pending": 0, "problem": None, "request": None}
    if not navidrome.configured():
        result["problem"] = "Navidrome не подключён"
        return result
    refills = refillable()
    if MINE in refills:
        _, _, result["ready"], result["pending"], _ = stock(MINE)
        result["problem"] = current["error"] or ("поиск остановлен" if state.pause_event.is_set() else None)
    else:
        result["problem"] = "плейлиста «Моя волна» ещё нет, запустите первый подбор"
    if REQUEST in refills:
        _, _, ready, pending, _ = stock(REQUEST)
        result["request"] = {"about": wave.about_text(playlists.request_wave()[1]), "ready": ready, "pending": pending}
    return result


def monitor():
    while True:
        try:
            check()
        except Exception as exc:
            log.warning("Wave autofill failed: %s", exc)
        time.sleep(60)
