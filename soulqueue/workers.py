"""Запуск фоновых потоков."""
import threading

from . import state
from .downloads import move_monitor, transfer_monitor
from .navidrome import navidrome_scan_monitor
from .playlists import sync_navidrome_playlist
from .searches import scheduler


def start():
    state.queue_event.set()
    state.scheduler_thread = threading.Thread(target=scheduler, daemon=True, name="track-scheduler")
    state.scheduler_thread.start()
    for target in (transfer_monitor, move_monitor, navidrome_scan_monitor, sync_navidrome_playlist):
        threading.Thread(target=target, daemon=True, name=target.__name__).start()
