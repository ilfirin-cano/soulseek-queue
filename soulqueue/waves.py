"""Сохранённые волны по запросу: о чём каждая, в каком плейлисте лежит и когда её слушали.

У волн по избранному и точной по одному постоянному плейлисту. Волны по треку и исполнителю делят несколько мест:
новая занимает свободное или вытесняет ту, что дольше всех не слушали. Поэтому плейлистов не становится всё больше.
"""
import json
import typing

from .config import LASTING, MAX_SLOTS, SLOTS, personal_id, split_playlist
from .db import connect, person, settings
from .wave_sources import norm


class Wave(typing.NamedTuple):
    playlist_id: str
    about: dict | None    # None — волна начата до версии 0.0.24, и о чём она, неизвестно
    run: str              # номер порции, в которую дописываются её треки; он же номер волны для плеера
    begun: float          # более ранние треки к ней не относятся
    heard: float          # последнее прослушивание

    @property
    def active(self):
        return max(self.begun, self.heard)

    @property
    def lasting(self):
        return split_playlist(self.playlist_id)[0] not in SLOTS


def _wave(row):
    try:
        about = json.loads(row["about"] or "null")
    except ValueError:
        about = None
    return Wave(row["playlist_id"], about, row["run"], row["begun"], row["heard"])


def _own(wave):
    return split_playlist(wave.playlist_id)[1] == person.get()


def listing():
    """Волны того, для кого идёт работа, начатые последними — первыми."""
    with connect() as db:
        rows = db.execute("SELECT * FROM waves ORDER BY begun DESC,rowid DESC").fetchall()
    return [wave for wave in map(_wave, rows) if _own(wave)]


def get(playlist_id):
    with connect() as db:
        row = db.execute("SELECT * FROM waves WHERE playlist_id=?", (playlist_id,)).fetchone()
    return _wave(row) if row else None


def latest():
    return next(iter(listing()), None)


def by_run(run):
    return next((wave for wave in listing() if run and wave.run == run), None)


def same(about):
    """По чему узнаётся та же волна, как бы ни были написаны исполнитель и название."""
    return tuple(norm(about.get(name)) for name in ("kind", "artist", "title"))


def limit():
    """Сколько волн по треку и исполнителю хранится у каждого."""
    return max(1, min(MAX_SLOTS, int(settings()["wave_slots"])))


def choose(about, busy=()):
    """Плейлист для волны о about. busy — волны, которые подбираются сейчас: {плейлист: о чём}."""
    if about["kind"] in LASTING:
        return personal_id(LASTING[about["kind"]][0], person.get())
    places = [personal_id(base, person.get()) for base in SLOTS]
    busy = {place: busy[place] for place in places if place in busy}
    taken = {wave.playlist_id: wave for wave in listing() if not wave.lasting}
    known = {**{place: wave.about for place, wave in taken.items()}, **busy}
    for place, other in known.items():
        if other and same(other) == same(about):
            return place
    if len(known) < limit():
        return next(place for place in places if place not in known)
    idle = sorted((wave for place, wave in taken.items() if place not in busy), key=lambda wave: wave.active)
    return idle[0].playlist_id if idle else next(iter(busy))


def surplus(keep):
    """Волны сверх разрешённого числа, кроме keep: лишними становятся те, что дольше всех не слушали."""
    others = sorted((wave for wave in listing() if not wave.lasting and wave.playlist_id != keep), key=lambda wave: -wave.active)
    return others[limit() - (split_playlist(keep)[0] in SLOTS):]


def begin(playlist_id, run, at, about):
    with connect() as db:
        db.execute("INSERT OR REPLACE INTO waves(playlist_id,run,begun,heard,about) VALUES(?,?,?,?,?)",
                   (playlist_id, run, at, at, _packed(about)))


def _packed(about):
    return json.dumps(about, ensure_ascii=False) if about else ""


def remember(playlist_id, about):
    """Запомнить, о чём волна, если сервис этого ещё не знал."""
    with connect() as db:
        db.execute("UPDATE waves SET about=? WHERE playlist_id=?", (_packed(about), playlist_id))


def mark_heard(playlist_id, at):
    with connect() as db:
        db.execute("UPDATE waves SET heard=MAX(heard,?) WHERE playlist_id=?", (at, playlist_id))


def forget(playlist_id):
    with connect() as db:
        db.execute("DELETE FROM waves WHERE playlist_id=?", (playlist_id,))


def title(wave):
    """Название плейлиста этой волны в Navidrome или None, если о чём она, неизвестно."""
    if wave.lasting:
        return next(name for base, name in LASTING.values() if base == split_playlist(wave.playlist_id)[0])
    if not wave.about:
        return None
    return "Волна: " + " — ".join(wave.about[part] for part in ("artist", "title") if wave.about.get(part))
