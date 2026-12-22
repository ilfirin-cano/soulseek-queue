#!/bin/sh
# Приложение работает не от root. Пользователь задаётся PUID/PGID; если они не заданы,
# берётся владелец папки плейлистов. Когда ему не хватает прав, остаётся root — с предупреждением.
set -eu

DOWNLOADS="${SLSKD_DOWNLOADS_PATH:-/downloads}"
PLAYLISTS="${DOWNLOAD_DESTINATION_PATH:-/playlists}"
DATA="$(dirname "$DB_PATH")"

if [ "$(id -u)" != 0 ]; then
    exec "$@"
fi

as_user() {
    setpriv --reuid="$uid" --regid="$gid" --clear-groups "$@"
}

if [ -n "${PUID:-}" ]; then
    uid="$PUID"
    gid="${PGID:-$PUID}"
    explicit=1
else
    uid=1000
    gid=1000
    if [ -d "$PLAYLISTS" ]; then
        uid="$(stat -c %u "$PLAYLISTS")"
        gid="$(stat -c %g "$PLAYLISTS")"
    fi
    explicit=0
fi

if [ "$uid" = 0 ]; then
    echo "Запуск от root: папка $PLAYLISTS принадлежит root. Смените владельца или задайте PUID и PGID." >&2
    exec "$@"
fi

for folder in "$DOWNLOADS" "$PLAYLISTS"; do
    [ -d "$folder" ] || continue
    blocked="$(as_user find "$folder" -type d ! -writable -print -quit 2>/dev/null || true)"
    [ -n "$blocked" ] || continue
    if [ "$explicit" = 1 ]; then
        echo "Внимание: у пользователя $uid:$gid нет права записи в $blocked, перенос файлов может не работать." >&2
    else
        echo "Запуск от root: у пользователя $uid:$gid нет права записи в $blocked. Исправьте права или задайте PUID и PGID." >&2
        exec "$@"
    fi
done

mkdir -p "$DATA"
chown -R "$uid:$gid" "$DATA"
echo "Запуск от пользователя $uid:$gid" >&2
export HOME=/tmp
exec setpriv --reuid="$uid" --regid="$gid" --clear-groups "$@"
