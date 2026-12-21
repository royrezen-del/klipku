FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Provider PO token lokal supaya permintaan yt-dlp dari IP server
# tidak langsung ditolak pemeriksaan bot YouTube (tanpa cookies akun).
COPY --from=brainicism/bgutil-ytdlp-pot-provider:2.0.2 /app /opt/bgutil-provider
COPY --from=brainicism/bgutil-ytdlp-pot-provider:2.0.2 /usr/local/bin/node /usr/local/bin/node

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .

RUN useradd --create-home klipku \
    && mkdir -p /app/jobs \
    && chown -R klipku:klipku /app
USER klipku

ENV PORT=10000
EXPOSE 10000
CMD ["python", "app.py"]
