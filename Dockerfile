# Simple Photo Grid container image (used by docker-compose.yml / Synology Container Manager).
FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py meural.py ./
COPY templates templates
COPY static static

# Photos, database and keys live in /app/data, mounted from the host.
ENV PHOTO_GRID_HOST=0.0.0.0 \
    PHOTO_GRID_PORT=8000 \
    PHOTO_GRID_DATA=/app/data \
    PYTHONUNBUFFERED=1
VOLUME /app/data
EXPOSE 8000

CMD ["python", "app.py"]
