FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MUSIC_DIR=/music

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# yt-dlp[default,deno] instala el runtime JS que YouTube necesita.
# bgutil-ytdlp-pot-provider genera los PO tokens que evitan el bloqueo por IP.
RUN pip install --no-cache-dir -U "yt-dlp[default,deno]" \
    bgutil-ytdlp-pot-provider \
    fastapi "uvicorn[standard]"

WORKDIR /app
COPY app.py .

EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
