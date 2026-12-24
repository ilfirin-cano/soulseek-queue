"""Очередь поиска и скачивания треков для slskd."""
import logging
import pathlib

from flask import Flask

ROOT = pathlib.Path(__file__).resolve().parent.parent


def create_app(start_workers=True):
    from . import db, routes_lastfm, routes_player, routes_playlists, routes_queue, routes_wave, state, workers

    app = Flask("soulqueue", root_path=str(ROOT))
    if not app.debug:
        logging.getLogger("soulqueue").setLevel(logging.INFO)
    app.register_blueprint(routes_queue.bp)
    app.register_blueprint(routes_lastfm.bp)
    app.register_blueprint(routes_playlists.bp)
    app.register_blueprint(routes_wave.bp)
    app.register_blueprint(routes_player.bp)
    app.register_blueprint(routes_player.key_bp)
    db.init_db()
    state.load_pause()
    if start_workers:
        workers.start()
    return app
