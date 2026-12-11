FROM python:3.11-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl unzip && \
    curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "yt-dlp[default]"

WORKDIR /app
COPY PodTube.py /app/PodTube.py

ENV PORT=8000
EXPOSE 8000

CMD ["python", "PodTube.py"]
