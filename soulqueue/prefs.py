"""Настройки подбора: общие для всех, меняет их владелец сервиса в веб-интерфейсе или в плеере.

Плееру настройки описывают себя сами: новая строка в NUMBERS появляется у него без обновления.
"""
import json
import typing

from .config import DEFAULTS, MAX_SLOTS
from .db import person, save_settings, settings
from .wave_sources import NAMES


class Number(typing.NamedTuple):
    key: str        # под каким именем хранится
    type: str       # number или percent
    title: str
    hint: str
    low: int
    high: int
    step: int = 1


NUMBERS = {
    "stock": Number("wave_stock", "number", "Запас «Моей волны»",
                    "Столько новых треков сервис держит готовыми, если включено автопополнение. Большой запас занимает больше места.", 5, 50),
    "history_share": Number("wave_history_share", "percent", "Прослушивания и избранное",
                            "Сколько отправных точек «Моей волны» брать из прослушиваний. Остальные берутся из избранного: песен, альбомов и исполнителей. "
                            "Чего не хватает в одной части, добавляется из другой.", 0, 100, 5),
    "familiar": Number("wave_familiar", "percent", "Уже знакомые песни",
                       "Не больше такой доли подборки — песни, которые вы уже слушали. Они могут занять и больше, если нового не хватило. "
                       "При 0 % попадается только новое, даже если список выйдет короче.", 0, 100),
    "unheard": Number("wave_unheard", "percent", "Непрослушанное из библиотеки",
                      "Какую часть каждой порции «Моей волны» занимают песни из вашей библиотеки, которые вы ни разу не слушали. "
                      "Они не скачиваются заново. 25 % — до 4 песен из 15, при 0 % их не будет.", 0, 100, 5),
    "slots": Number("wave_slots", "number", "Хранить волн по треку, исполнителю и тегу",
                    "Новая волна сверх этого числа занимает место той, которую дольше всех не слушали. Скачанные файлы остаются.", 1, MAX_SLOTS),
}
SHARES = "source_shares"
SHARES_TITLE = "Источники"
SHARES_HINT = "Какую часть подборки даёт каждый источник. При 0 % источник не спрашивается."
OWN_SHARE = Number("wave_own_share", "percent", "Песни самого исполнителя", "", 0, 100, 5)


def number(name):
    one = NUMBERS[name]
    return max(one.low, min(one.high, int(settings()[one.key])))


def editable():
    """Общие настройки меняет только владелец сервиса."""
    return not person.get()


def checked_number(one, value):
    if isinstance(value, bool) or not isinstance(value, int) or not one.low <= value <= one.high:
        raise ValueError(f"«{one.title}» — целое число от {one.low} до {one.high}.")
    return value


def split(total, weights):
    """Разделить total на целые части пропорционально весам, чтобы сумма сошлась точно."""
    whole = sum(weights.values())
    if not whole:
        return dict.fromkeys(weights, 0)
    parts = {name: total * weight // whole for name, weight in weights.items()}
    order = sorted(weights, key=lambda name: -(total * weights[name] % whole))
    for name in order[:total - sum(parts.values())]:
        parts[name] += 1
    return parts


def checked_shares(shares):
    if not isinstance(shares, dict) or set(shares) - set(NAMES):
        raise ValueError("Доли источников заданы неверно.")
    shares = {name: int(shares.get(name) or 0) for name in NAMES}
    if any(not 0 <= share <= 100 for share in shares.values()) or not any(shares.values()):
        raise ValueError("Доля источника — от 0 до 100 процентов, и хотя бы одна должна быть больше нуля.")
    return split(100, shares)


def _kind_shares():
    try:
        saved = json.loads(settings()["wave_kind_shares"])
    except ValueError:
        saved = None
    return saved if isinstance(saved, dict) else {}


def own_shares(kind):
    """Свои доли источников у вида волны или None, если он берёт общие."""
    shares = _kind_shares().get(kind)
    return checked_shares(shares) if shares else None


def source_shares(kind=None):
    """Доли источников для «Всех источников», в сумме 100 процентов."""
    return own_shares(kind) or checked_shares(json.loads(settings()["wave_source_shares"]))


def save_shares(shares):
    shares = checked_shares(shares)
    save_settings({"wave_source_shares": json.dumps(shares)})
    return shares


def packed_own_shares(kind, shares):
    """Что записать в wave_kind_shares, чтобы у вида волны стали такие свои доли; None — снова общие."""
    saved = {**_kind_shares(), kind: shares and checked_shares(shares)}
    return json.dumps({name: value for name, value in saved.items() if value})


def own_share():
    """Сколько процентов волны по исполнителю — его собственные песни."""
    return max(OWN_SHARE.low, min(OWN_SHARE.high, int(settings()[OWN_SHARE.key])))


def listing():
    """Все общие настройки подбора с описанием, в том порядке, в каком их показывает плеер."""
    rows = [{"id": name, "type": one.type, "title": one.title, "hint": one.hint, "value": number(name), "default": int(DEFAULTS[one.key]),
             "min": one.low, "max": one.high, "step": one.step} for name, one in NUMBERS.items()]
    rows.insert(2, {"id": SHARES, "type": "shares", "title": SHARES_TITLE, "hint": SHARES_HINT, "value": source_shares(),
                    "default": json.loads(DEFAULTS["wave_source_shares"]),
                    "options": [{"id": name, "title": title} for name, title in NAMES.items()]})
    return {"settings": rows, "editable": editable()}


def change(values):
    """Изменить несколько настроек сразу: при любой ошибке не меняется ни одна."""
    if not values:
        raise ValueError("Передайте хотя бы одну настройку.")
    if unknown := [name for name in values if name not in NUMBERS and name != SHARES]:
        raise ValueError(f"Неизвестная настройка: {', '.join(unknown)}.")
    save_settings({NUMBERS[name].key: checked_number(NUMBERS[name], value) for name, value in values.items() if name in NUMBERS}
                  | ({"wave_source_shares": json.dumps(checked_shares(values[SHARES]))} if SHARES in values else {}))
