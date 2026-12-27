"""Оценка файлов Soulseek: насколько файл похож на запрос и какой источник лучше."""
import os
import re
import unicodedata
from difflib import SequenceMatcher

from .config import AUDIO_EXTS

LOSSLESS_EXTS = {".flac", ".wav", ".aiff"}
IGNORED_WORDS = {"the", "and", "feat", "ft", "featuring", "remaster", "remastered"}
# Другая версия записи: штраф, если пользователь её не просил.
VERSION_WORDS = {"karaoke", "караоке", "instrumental", "минус", "минусовка", "live", "cover", "кавер", "remix",
                 "ремикс", "acoustic", "demo", "acapella", "tribute", "ringtone", "nightcore", "slowed", "sped",
                 "8d", "mashup", "bootleg", "rehearsal", "preview"}
FEATURING = re.compile(r"[\(\[]?\b(?:feat|ft|featuring)\b\.?\s.*$", re.IGNORECASE)
SEPARATOR = re.compile(r"\s+[-–—]\s+|\s*[–—]\s*")
FUZZY_MINIMUM = 0.8
CONFIDENT_SCORE = 0.7
# Насколько совпадение может уступать лучшему, чтобы файл считался той же записью.
SAME_MATCH = 0.1
# Сжатый файл не ниже этого битрейта считается хорошим: сюда входит и MP3 V0 с переменным битрейтом.
GOOD_BITRATE = 220
# На сколько секунд быстрее должен скачиваться файл без потерь, чтобы его взяли вместо MP3 320.
LOSSLESS_HANDICAP = 25
# Скорости пиров, байт/с: выше первой разница уже не важна, вторая — предположение, если пир её не сообщил.
TOP_SPEED, UNKNOWN_SPEED = 5_000_000, 300_000


def words(value):
    value = unicodedata.normalize("NFKD", str(value or "")).casefold()
    value = "".join(char for char in value if not unicodedata.combining(char))
    value = re.sub(r"['’`]", "", value)
    return "".join(char if char.isalnum() else " " for char in value).split()


def significant(tokens):
    return [token for token in tokens if token not in IGNORED_WORDS] or tokens


def token_score(token, others):
    if token in others:
        return 1.0
    # Опечатка засчитывается частично: Feather и Father — разные песни.
    best = max((SequenceMatcher(None, token, other).ratio() for other in others), default=0)
    return best * 0.7 if best >= FUZZY_MINIMUM and len(token) > 3 else 0.0


def coverage(tokens, others):
    others = set(others)
    return sum(token_score(token, others) for token in tokens) / len(tokens) if tokens else 0.0


def split_title(title):
    """«Исполнитель — Название» → две части; произвольный запрос → (None, запрос)."""
    parts = SEPARATOR.split(title.strip(), maxsplit=1)
    if len(parts) == 2 and words(parts[0]) and words(parts[1]):
        return parts[0], FEATURING.sub("", parts[1]).strip() or parts[1]
    return None, title


def match_score(title, filename):
    """Доля совпадения 0…1 с учётом папок: исполнитель часто указан только в пути."""
    parts = [part for part in str(filename).replace("\\", "/").split("/") if part]
    if not parts:
        return 0.0
    name = words(os.path.splitext(parts[-1])[0])
    folders = [token for part in parts[:-1] for token in words(part)]
    artist, song = split_title(title)
    song_words = significant(words(song))
    artist_words = significant(words(artist)) if artist else []
    if not song_words or not name:
        return 0.0
    if len(name) > 1 and re.fullmatch(r"\d{1,3}", name[0]) and name[0] not in song_words:
        name = name[1:]
    if artist:
        song_score = coverage(song_words, name)
        artist_score = coverage(artist_words, name + folders)
    else:
        # Без разделителя неизвестно, где исполнитель, но хотя бы часть запроса должна быть в имени файла.
        song_score = coverage(song_words, name + folders) if coverage(song_words, name) else 0.0
        artist_score = 1.0
    known = set(song_words) | set(artist_words) | IGNORED_WORDS
    rest = [token for token in name if token not in artist_words and not token.isdigit()]
    precision = sum(token in known for token in rest) / len(rest) if rest else 1.0
    score = song_score * (0.2 + 0.8 * artist_score) * (0.8 + 0.2 * precision)
    requested = set(words(title))
    if (VERSION_WORDS & set(name)) - requested:
        score *= 0.7
    elif len(parts) > 1 and (VERSION_WORDS & set(words(parts[-2]))) - requested:
        score *= 0.85
    return min(1.0, score)


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def is_lossless(filename):
    return os.path.splitext(filename)[1].lower() in LOSSLESS_EXTS


def file_bitrate(file, extension):
    """Битрейт в кбит/с; если пир его не сообщил, у сжатого файла он считается по размеру и длительности."""
    bitrate, length = number(file.get("bitRate")), number(file.get("length"))
    if not bitrate and length > 0 and extension not in LOSSLESS_EXTS:
        bitrate = min(320, number(file.get("size")) * 8 / length / 1000)
    return int(bitrate) or None


def download_seconds(size, speed):
    """Примерное время скачивания, если пир отдаёт с заявленной скоростью."""
    return number(size) / min(TOP_SPEED, number(speed) or UNKNOWN_SPEED)


def source_bonus(peer, file, extension, bitrate, prefer_mp3=True):
    """Поправка к порядку: формат, ожидаемое время скачивания и доступность пира. На порог не влияет."""
    if extension in LOSSLESS_EXTS:
        bonus = 0.0 if prefer_mp3 else 0.1
    elif not bitrate:
        bonus = 0.01
    elif bitrate >= 310:
        bonus = 0.05
    elif bitrate >= GOOD_BITRATE:
        bonus = 0.04
    elif bitrate >= 192:
        bonus = 0.02
    else:
        bonus = -0.05
    if peer.get("hasFreeUploadSlot") or number(peer.get("freeUploadSlots")) > 0:
        bonus += 0.08
    bonus -= min(0.04, number(peer.get("queueLength")) / 500 * 0.04)
    # Разница между MP3 320 и FLAC (0,05) равна LOSSLESS_HANDICAP секундам: FLAC выигрывает, только если он быстрее на столько.
    seconds = download_seconds(file.get("size"), peer.get("uploadSpeed"))
    bonus -= min(0.12, seconds * 0.05 / LOSSLESS_HANDICAP)
    return bonus + min(0.005, number(peer.get("uploadSpeed")) / TOP_SPEED * 0.005)


def rank_files(responses, title, excluded_sources=None, prefer_mp3=True):
    """Все подходящие аудиофайлы, лучший первым. Формат и скорость сравниваются у почти одинаковых совпадений."""
    excluded = {(str(source[0]).casefold(), str(source[1]).replace("\\", "/").casefold())
                for source in (excluded_sources or []) if isinstance(source, (list, tuple)) and len(source) == 2}
    ranked = []
    for peer in responses or []:
        if not isinstance(peer, dict) or not peer.get("username"):
            continue
        username = peer["username"]
        for file in peer.get("files") or []:
            if not isinstance(file, dict) or file.get("isLocked"):
                continue
            filename = str(file.get("filename") or "")
            extension = os.path.splitext(filename)[1].lower()
            if extension not in AUDIO_EXTS:
                continue
            if (str(username).casefold(), filename.replace("\\", "/").casefold()) in excluded:
                continue
            score = match_score(title, filename)
            if score <= 0:
                continue
            bitrate = file_bitrate(file, extension)
            ranked.append((score + source_bonus(peer, file, extension, bitrate, prefer_mp3), {
                "username": username, "filename": filename, "size": int(number(file.get("size"))),
                "score": round(score, 3), "bitrate": bitrate,
                "length": int(number(file.get("length"))) or None,
                "free_slot": bool(peer.get("hasFreeUploadSlot") or number(peer.get("freeUploadSlots")) > 0),
                "queue": int(number(peer.get("queueLength"))),
                "speed": int(number(peer.get("uploadSpeed"))),
            }))
    closest = max((item["score"] for _, item in ranked), default=0)
    ranked.sort(key=lambda pair: (pair[1]["score"] >= closest - SAME_MATCH, pair[0]), reverse=True)
    return [item for _, item in ranked]


def choose_file(ranked, threshold):
    """Лучший источник среди прошедших порог (threshold — доля 0…1)."""
    return next((item for item in ranked if item["score"] >= threshold), None)


def confident_file(ranked, threshold):
    """Файл, ради которого не стоит ждать конца поиска: точный, не хуже 192 кбит/с, у свободного пира."""
    closest = max((item["score"] for item in ranked), default=0)
    minimum = max(threshold, CONFIDENT_SCORE, closest - SAME_MATCH)
    return next((item for item in ranked if item["score"] >= minimum and item["free_slot"]
                 and (item["bitrate"] or 192) >= 192), None)


def quick_options(ranked, threshold, exclude_users=()):
    """Файлы хорошего качества у свободных пиров, если совпадение не хуже лучшего; первыми те, что скачаются раньше.

    Файл без потерь опережает сжатый, только если скачается заметно быстрее.
    """
    closest = max((item["score"] for item in ranked), default=0)
    minimum = max(threshold, closest - 0.05)
    options = [item for item in ranked if item["score"] >= minimum and item["free_slot"]
               and (is_lossless(item["filename"]) or (item["bitrate"] or 0) >= GOOD_BITRATE)
               and item["username"] not in exclude_users]
    return sorted(options, key=lambda item: (
        download_seconds(item["size"], item.get("speed")) + LOSSLESS_HANDICAP * is_lossless(item["filename"]),
        -(item.get("speed") or 0)))


def quick_file(ranked, threshold, exclude_users=()):
    return next(iter(quick_options(ranked, threshold, exclude_users)), None)


def spare_file(ranked, current, attempted, threshold, quick=False):
    """Запасной источник из прежнего поиска: другой свободный пир и почти то же совпадение."""
    users = {str(source[0]).casefold() for source in [*attempted, current]}
    chosen = next((item["score"] for item in ranked if (item["username"], item["filename"]) == tuple(current)), None)
    closest = max((item["score"] for item in ranked), default=0)
    minimum = max(threshold, (closest if chosen is None else chosen) - SAME_MATCH)
    options = [item for item in ranked if item["score"] >= minimum and item["free_slot"]
               and str(item["username"]).casefold() not in users]
    return (quick and quick_file(options, minimum)) or next(iter(options), None)
