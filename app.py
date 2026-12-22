"""Точка входа: gunicorn запускает app:app."""
import os

from soulqueue import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8090")))
