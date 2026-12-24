"""Автопополнение «Моей волны»: запас новых треков к следующему заходу и очистка плейлиста от прослушанного.

Что прослушано, сервис узнаёт у Navidrome, поэтому плееру ничего сообщать не нужно. Заказы зависят только
от запаса, а не от времени: пока музыку не слушают, запас не тратится и новых заказов нет.
"""
import datetime
import logging
import time

from . import navidrome, playlists, state, wave
from .config import DOWNLOADING, RUNNING_SEARCHES, STATUS_GROUPS, WAVE_PLAYLIST_ID, sql_list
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

# Порция, заказанная автопополнением, время заказа и ошибка чтения прослушиваний.
current = {"id": None, "at": 0.0, "error": None, "caught_up": False, "gave_up": False}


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
    """Отметить прослушанные треки плейлиста. Вернуть, было ли с прошлого раза новое прослушивание."""
    songs = navidrome.last_played(PLAYS if current["caught_up"] else FIRST_PLAYS)
    plays = [(song.get("path"), at) for song in songs if (at := played_at(song))]
    last = 0
    with connect() as db:
        rows = db.execute("SELECT id,path,heard_at,fresh_from FROM playlist_entries WHERE playlist_id=?", (WAVE_PLAYLIST_ID,)).fetchall()
        for row in rows:
            at = max((at for path, at in plays if at > row["fresh_from"] and navidrome.same_path(path, row["path"])), default=0)
            last = max(last, at)
            if at and not row["heard_at"]:
                db.execute("UPDATE playlist_entries SET heard_at=? WHERE id=?", (at, row["id"]))
    current["caught_up"] = True
    if last <= float(settings()["wave_last_heard"]):
        return False
    save_settings({"wave_last_heard": last, "wave_autofill_tries": 0})
    current["gave_up"] = False
    return True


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


def stock():
    """(записи плейлиста, пропущенные, сколько новых готово, сколько свежих в работе, сколько всего в работе)."""
    entries = playlists._playlist_entries(WAVE_PLAYLIST_ID)
    passed = skipped(entries)
    ready = sum(not entry["heard_at"] for entry in entries) - len(passed)
    with connect() as db:
        row = db.execute(f"""SELECT COUNT(*) AS every,COALESCE(SUM(created>?),0) AS fresh FROM tracks
            WHERE playlist_id=? AND download_enabled=1 AND status IN {UNFINISHED}""",
                         (time.time() - FRESH_SECONDS, WAVE_PLAYLIST_ID)).fetchone()
    return entries, passed, ready, row["fresh"], row["every"]


def tidy(entries, passed):
    """После перерыва убрать из плейлиста прослушанное и пропущенное. Файлы и записи о них остаются."""
    if time.time() - float(settings()["wave_last_heard"]) < QUIET_SECONDS:
        return False
    skipped_ids = {entry["id"] for entry in passed}
    old = [entry for entry in entries if entry["heard_at"] or entry["id"] in skipped_ids]
    if len(old) == len(entries):
        old.sort(key=lambda entry: (entry["heard_at"] or 0, entry["position"]))
        old = old[:-KEEP_HEARD]
    if not old:
        return False
    playlists.hide_entries([entry["id"] for entry in old])
    missed = sum(entry["id"] in skipped_ids for entry in old)
    wave.log_event("auto", f"Убрано из плейлиста: прослушанных {len(old) - missed}, пропущенных {missed}. Файлы остались на диске")
    return True


def order(ready, fresh, every):
    """Заказать порцию, если запас мал. Паузу, поставленную пользователем, автопополнение не снимает."""
    if ready + fresh >= STOCK or every >= MAX_BACKLOG or state.pause_event.is_set() or wave.current_run():
        return
    if time.time() - current["at"] < ORDER_PAUSE:
        return
    tries = int(settings()["wave_autofill_tries"])
    if tries >= MAX_TRIES:
        if not current["gave_up"]:
            current["gave_up"] = True
            wave.log_event("auto", f"Новых треков мало ({ready}), но {MAX_TRIES} заказа подряд не помогли. "
                                   "Следующий будет, когда вы что-нибудь послушаете")
        return
    portion, started = wave.start(PORTION, "known", "all")
    if not started:
        return
    current.update(id=portion, at=time.time())
    save_settings({"wave_autofill_tries": tries + 1})
    wave.log_event("auto", f"Новых треков готово {ready}, в работе {fresh}, нужно {STOCK}. Заказано ещё {PORTION}: известное, все источники")


def exists():
    """Первый подбор «Моей волны» всегда запускает пользователь; удалённый плейлист сам не возвращается."""
    with connect() as db:
        return bool(db.execute("SELECT 1 FROM recommendation_playlists WHERE id=?", (WAVE_PLAYLIST_ID,)).fetchone())


def check():
    if not enabled() or not navidrome.configured() or not exists():
        return
    try:
        read_plays()
    except RuntimeError as exc:
        # Без сведений о прослушанном не заказываем и не убираем ничего.
        if current["error"] != str(exc):
            wave.log_event("auto", f"Приостановлено: {exc}")
        current.update(error=str(exc), caught_up=False)
        return
    if current["error"]:
        current["error"] = None
        wave.log_event("auto", "Связь с Navidrome восстановлена, продолжаю")
    entries, passed, ready, fresh, every = stock()
    tidy(entries, passed)
    order(ready, fresh, every)


def shared_portion():
    """Порция автопополнения, которую ещё есть смысл ждать: плееру не нужно заказывать вторую."""
    if not current["id"] or time.time() - current["at"] > SHARED_SECONDS or state.pause_event.is_set():
        return None
    if wave.current_run() == current["id"]:
        return current["id"]
    with connect() as db:
        left = db.execute(f"""SELECT COUNT(*) FROM wave_portion_items p JOIN tracks t ON t.id=p.track_id
            WHERE p.portion_id=? AND t.status IN {UNFINISHED}""", (current["id"],)).fetchone()[0]
    return current["id"] if left > STRAGGLERS else None


def summary():
    """Для интерфейса: включено ли, сколько новых треков готово и что мешает."""
    result = {"enabled": enabled(), "wanted": STOCK, "ready": 0, "pending": 0, "problem": None}
    if not navidrome.configured():
        result["problem"] = "Navidrome не подключён"
    elif not exists():
        result["problem"] = "плейлиста «Моя волна» ещё нет, запустите первый подбор"
    else:
        _, _, result["ready"], result["pending"], _ = stock()
        result["problem"] = current["error"] or ("поиск остановлен" if state.pause_event.is_set() else None)
    return result


def monitor():
    while True:
        try:
            check()
        except Exception as exc:
            log.warning("Wave autofill failed: %s", exc)
        time.sleep(60)
