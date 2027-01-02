"""Запуск фоновых потоков."""
import logging
import threading

from . import appupdate, autofill, navidrome, slskd, state
from .downloads import move_monitor, transfer_monitor
from .navidrome import navidrome_scan_monitor
from .playlists import sync_navidrome_playlist
from .searches import scheduler

log = logging.getLogger("soulqueue")


def connection_monitor():
    """Проверять подключения раз в полминуты и сразу после смены настроек."""
    def repeat(check, event):
        while True:
            try:
                check()
            except Exception as exc:
                log.warning("Connection check failed: %s", exc)
            event.wait(30)
            event.clear()

    # Проверки идут отдельно: недоступный slskd не задерживает сведения о Navidrome.
    threading.Thread(target=repeat, args=(slskd.check_connection, state.slskd_check_event), daemon=True, name="slskd-check").start()
    repeat(navidrome.check_connection, state.navidrome_check_event)


def start():
    state.queue_event.set()
    state.scheduler_thread = threading.Thread(target=scheduler, daemon=True, name="track-scheduler")
    state.scheduler_thread.start()
    for target in (transfer_monitor, move_monitor, navidrome_scan_monitor, sync_navidrome_playlist,
                   connection_monitor, autofill.monitor, appupdate.monitor):
        threading.Thread(target=target, daemon=True, name=target.__name__).start()
