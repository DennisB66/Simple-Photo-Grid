# Simple Photo Grid container image (used by docker-compose.yml / Synology Container Manager).
FROM python:3.12-slim

# git isn't needed: updates download the new files from GitHub.

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py google_photos.py meural.py migrate.py updater.py ./
COPY templates templates
COPY static static

# Photos, database and keys live in /app/data. docker-compose.yml mounts the
# project folder (code + data) from the host so updates and data are kept.
ENV PHOTO_GRID_HOST=0.0.0.0 \
    PHOTO_GRID_PORT=8000 \
    PHOTO_GRID_DATA=/app/data \
    PYTHONUNBUFFERED=1
EXPOSE 8000

CMD ["python", "app.py"]
