"""Общее состояние потоков."""
import threading
from concurrent.futures import ThreadPoolExecutor

from . import db

lock = threading.Lock()
pause_event = threading.Event()
queue_event = threading.Event()
navidrome_scan_event = threading.Event()
pool = ThreadPoolExecutor(max_workers=32)
download_pool = ThreadPoolExecutor(max_workers=4)
cleanup_pool = ThreadPoolExecutor(max_workers=2)

active = 0
stop_epoch = 0
scheduler_last_error = None
# Когда продолжатся поиски, придержанные ограничением частоты.
search_resume_at = None
scheduler_last_error_at = None
scheduler_last_cycle_at = None
scheduler_thread = None
slskd_error = None

# Треки, постановка которых в slskd выполняется прямо сейчас.
enqueuing = set()
enqueuing_lock = threading.Lock()


def set_paused(paused):
    """Пауза хранится в базе, чтобы очередь не запускалась сама после перезапуска."""
    db.save_settings({"paused": str(bool(paused)).lower()})
    (pause_event.set if paused else pause_event.clear)()


def load_pause():
    if db.settings()["paused"]:
        pause_event.set()
    else:
        pause_event.clear()
