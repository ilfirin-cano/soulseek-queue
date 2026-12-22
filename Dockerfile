FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DB_PATH=/data/tracks.db
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY docker-entrypoint.sh app.py ./
COPY soulqueue ./soulqueue
COPY templates ./templates
COPY static ./static
RUN mkdir -p /data
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/api/health/live', timeout=8)"]
ENTRYPOINT ["/app/docker-entrypoint.sh"]
# Фоновые потоки живут внутри процесса, поэтому worker должен быть один.
CMD ["gunicorn", "--workers", "1", "--threads", "16", "--bind", "0.0.0.0:8090", "--access-logfile", "-", "app:app"]
