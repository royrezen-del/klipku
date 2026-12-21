FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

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
