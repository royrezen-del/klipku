#!/usr/bin/env python3
"""KlipKu backend: ambil video YouTube milik pengguna sendiri untuk dipotong di KlipKu.

Python stdlib saja + yt-dlp (subprocess) + ffmpeg sistem (dipakai yt-dlp untuk
menggabungkan video+audio). Kunci rahasia server dibaca dari environment
KLIPKU_SECRET (tidak pernah ditulis di kode); kunci itu menandatangani
token unduhan file yang kedaluwarsa bersama job-nya.

Kontrak API:
  GET  /health                 -> {"ok": true, "service": "klipku-backend"}
  POST /api/youtube            -> 202 {"job_id": "...", "status": "queued"}
       body {"url": "...", "rights": true}
  GET  /api/jobs/{job_id}      -> status job
  GET  /api/jobs/{job_id}/file -> file MP4 (attachment, mendukung Range)
  POST /api/youtube/clips      -> 202 {"job_id": "...", "status": "queued"}
       body {"url": "...", "rights": true, "clip_seconds": 30,
             "max_clips": 5, "format": "9:16"}
       Server langsung memotong jadi klip; pengguna tidak mengunduh
       video penuh. Judul, caption, dan hashtag tiap klip otomatis.
  GET  /api/clip-jobs/{job_id} -> status + daftar klip hasil
  GET  /api/clip-jobs/{job_id}/clips/{index}/file -> MP4 klip hasil
"""

import hashlib
import hmac
import json
import math
import os
import pathlib
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

PORT = int(os.environ.get("PORT", "8000"))
BASE_DIR = Path(__file__).resolve().parent
JOBS_DIR = Path(os.environ.get("KLIPKU_JOBS_DIR", BASE_DIR / "jobs"))
MAX_DURATION_SECONDS = 30 * 60          # 30 menit
MAX_SIZE_BYTES = 200 * 1024 * 1024      # 200 MB
FILE_TTL_SECONDS = 30 * 60              # file sementara dihapus sesudah 30 menit
DOWNLOAD_TIMEOUT_SECONDS = 20 * 60
MAX_BODY_BYTES = 8 * 1024
RATE_LIMIT_MAX_JOBS = 5                 # maks job baru per IP
RATE_LIMIT_WINDOW_SECONDS = 60 * 60     # per jam

# Kunci rahasia server: dari environment KLIPKU_SECRET. Bila tidak diset
# (atau terlalu pendek), buat kunci acak sementara saat start supaya token
# unduhan tetap tidak bisa ditebak; token lama gugur saat server restart.
# Nilai kunci tidak pernah ditulis ke log.
_env_secret = os.environ.get("KLIPKU_SECRET", "")
if len(_env_secret) >= 32:
    SERVER_SECRET = _env_secret.encode("utf-8")
else:
    SERVER_SECRET = secrets.token_bytes(32)
    sys.stderr.write(
        "PERINGATAN: KLIPKU_SECRET belum diset di environment. "
        "Server memakai kunci acak sementara; token unduhan lama gugur "
        "saat restart. Pasang KLIPKU_SECRET di pengaturan server.\n")

YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtube-nocookie.com", "www.youtube-nocookie.com",
}
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
JOB_ID_RE = re.compile(r"^[a-f0-9]{32}$")

jobs = {}
jobs_lock = threading.Lock()
job_queue = queue.Queue()

_post_hits = {}
_post_hits_lock = threading.Lock()


def sign_download_token(scope, expires_at):
    """Token unduhan bertanda tangan HMAC-SHA256: '<kedaluwarsa>.<tanda tangan>'."""
    expires_at = int(expires_at)
    message = f"{scope}:{expires_at}".encode("utf-8")
    signature = hmac.new(SERVER_SECRET, message, hashlib.sha256).hexdigest()
    return f"{expires_at}.{signature}"


def verify_download_token(scope, token, now=None):
    if not isinstance(token, str) or "." not in token:
        return False
    expires_text, _, signature = token.partition(".")
    try:
        expires_at = int(expires_text)
    except ValueError:
        return False
    if expires_at < (now if now is not None else time.time()):
        return False
    message = f"{scope}:{expires_at}".encode("utf-8")
    expected = hmac.new(SERVER_SECRET, message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


def download_expiry(job):
    finished = job.get("finished_at") or job.get("created_at") or time.time()
    return int(finished + FILE_TTL_SECONDS)


def allow_new_job(ip, now=None):
    """Rate limit: maks RATE_LIMIT_MAX_JOBS job baru per IP per jam."""
    now = time.time() if now is None else now
    cutoff = now - RATE_LIMIT_WINDOW_SECONDS
    with _post_hits_lock:
        hits = [t for t in _post_hits.get(ip, []) if t > cutoff]
        if len(hits) >= RATE_LIMIT_MAX_JOBS:
            _post_hits[ip] = hits
            return False
        hits.append(now)
        _post_hits[ip] = hits
        return True


def extract_video_id(url):
    """Kembalikan video ID bila URL YouTube valid, selain itu None."""
    if not isinstance(url, str) or len(url) > 2048:
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    video_id = None
    if host == "youtu.be":
        video_id = path.lstrip("/").split("/")[0]
    elif host in YOUTUBE_HOSTS:
        if path == "/watch":
            values = parse_qs(parsed.query).get("v") or []
            video_id = values[0] if values else None
        else:
            match = re.match(r"^/(?:shorts|live|embed)/([^/?#]+)", path)
            if match:
                video_id = match.group(1)
    if video_id and VIDEO_ID_RE.match(video_id):
        return video_id
    return None


def safe_filename(title, video_id):
    text = unicodedata.normalize("NFKD", title or "")
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^A-Za-z0-9 _.-]+", "", text).strip(" .-")
    text = re.sub(r"\s+", "-", text)[:80].strip("-")
    if not text:
        text = f"video-{video_id}"
    return f"{text}.mp4"


def public_job(job):
    ready = job["status"] == "ready"
    file_url = None
    if ready:
        token = sign_download_token(
            f"job:{job['job_id']}", download_expiry(job))
        file_url = f"/api/jobs/{job['job_id']}/file?token={token}"
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "progress": job["progress"],
        "title": job["title"],
        "duration_seconds": job["duration_seconds"],
        "file_url": file_url,
        "filename": job["filename"] if ready else None,
        "size_bytes": job["size_bytes"] if ready else None,
        "error": job["error"],
    }


def set_job(job_id, **changes):
    with jobs_lock:
        job = jobs.get(job_id)
        if job is not None:
            job.update(changes)
    return job


def friendly_error(raw):
    """Ubah pesan yt-dlp menjadi Bahasa Indonesia yang jujur."""
    text = (raw or "").lower()
    if "sign in to confirm" in text or "not a bot" in text or "bot" in text and "confirm" in text:
        return ("YouTube memblokir permintaan server ini (pemeriksaan bot). "
                "Coba lagi nanti, atau unduh video dari YouTube Studio lalu upload file ke KlipKu.")
    if "private video" in text:
        return "Video ini privat, jadi tidak bisa diambil. Ubah jadi publik/tidak terdaftar, atau upload file-nya langsung."
    if "age" in text and ("confirm" in text or "restricted" in text or "sign in" in text):
        return "Video ini dibatasi umur dan butuh login, jadi tidak bisa diambil server. Upload file-nya langsung ke KlipKu."
    if "members-only" in text or "join this channel" in text:
        return "Video ini khusus member channel, jadi tidak bisa diambil server."
    if "copyright" in text or "blocked" in text and "country" in text:
        return "Video ini diblokir YouTube (hak cipta/wilayah), jadi tidak bisa diambil server."
    if "video unavailable" in text or "removed" in text or "does not exist" in text:
        return "Video tidak tersedia lagi di YouTube (dihapus atau link salah)."
    if "max-filesize" in text or "file is larger" in text or "larger than" in text:
        return "Ukuran video melebihi batas 200 MB."
    if "http error 403" in text or "403: forbidden" in text:
        return "YouTube menolak permintaan server ini (403). Coba lagi nanti, atau upload file-nya langsung."
    if "http error 429" in text or "too many requests" in text:
        return "YouTube membatasi permintaan dari server ini (terlalu banyak). Coba lagi nanti."
    if "timed out" in text or "timeout" in text:
        return "Koneksi ke YouTube kehabisan waktu. Coba lagi."
    return "Video tidak bisa diambil dari YouTube. Periksa link-nya, atau upload file-nya langsung ke KlipKu."


# Server sewaan (IP datacenter) sering kena pemeriksaan bot YouTube.
# Provider PO token lokal (bgutil, jalan di 127.0.0.1:4416 di dalam
# kontainer yang sama) membuat permintaan yt-dlp tampak sah tanpa
# memakai cookies akun siapa pun. Bila provider tidak ada (mis. jalan
# lokal), yt-dlp tetap mencoba tanpa token.
YTDLP_EXTRA_ARGS = [
    "--js-runtimes", "node",
    "--extractor-args",
    "youtubepot-bgutilhttp:base_url=http://127.0.0.1:4416",
    "--extractor-args",
    "youtube:player_client=android_vr,tv_downgraded,web",
]


def run_ytdlp(args, timeout):
    return subprocess.run(
        [sys.executable, "-m", "yt_dlp", *YTDLP_EXTRA_ARGS, *args],
        capture_output=True, text=True, timeout=timeout,
    )


def probe_metadata(url):
    result = run_ytdlp(
        ["--dump-single-json", "--no-playlist", "--no-warnings", url],
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(friendly_error(result.stderr))
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError("Data video dari YouTube tidak terbaca. Coba lagi.")


def download_video(job_id, url, output_path):
    # Maks 720p (sisi terpendek 720, jadi video vertikal dapat 720x1280)
    # dan H.264 didahulukan supaya file pasti terbaca browser HP Android.
    fmt = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
    command = [
        sys.executable, "-m", "yt_dlp", *YTDLP_EXTRA_ARGS,
        "--no-playlist", "--no-warnings", "--newline",
        "-f", fmt,
        "-S", "res:720,vcodec:h264",
        "--merge-output-format", "mp4",
        "--max-filesize", "200M",
        "-o", str(output_path),
        url,
    ]
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    stderr_lines = []
    percent_re = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
    deadline = time.time() + DOWNLOAD_TIMEOUT_SECONDS
    try:
        for line in process.stdout:
            if time.time() > deadline:
                process.kill()
                raise RuntimeError("Unduhan kehabisan waktu (lebih dari 20 menit). Coba video yang lebih pendek.")
            match = percent_re.search(line)
            if match:
                pct = float(match.group(1))
                set_job(job_id, progress=min(95, 5 + int(pct * 0.9)))
            elif "error" in line.lower():
                stderr_lines.append(line.strip())
        process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        raise RuntimeError("Unduhan kehabisan waktu. Coba lagi.")
    if process.returncode != 0:
        raise RuntimeError(friendly_error("\n".join(stderr_lines)))


def process_job(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if job is None:
            return
        url = job["url"]
        video_id = job["video_id"]
    set_job(job_id, status="downloading", progress=2)
    output_path = JOBS_DIR / f"{job_id}.mp4"
    try:
        meta = probe_metadata(url)
        if meta.get("is_live"):
            raise RuntimeError("Video ini sedang live. Tunggu live selesai, lalu coba lagi.")
        duration = meta.get("duration")
        title = meta.get("title") or ""
        if duration and duration > MAX_DURATION_SECONDS:
            raise RuntimeError(
                f"Video terlalu panjang ({int(duration // 60)} menit). Batasnya 30 menit.")
        set_job(job_id, title=title or None,
                duration_seconds=int(duration) if duration else None, progress=5)

        download_video(job_id, url, output_path)

        if not output_path.exists():
            # yt-dlp kadang menambahkan ekstensi lain bila merge gagal.
            candidates = sorted(JOBS_DIR.glob(f"{job_id}.*"))
            candidates = [c for c in candidates if c.suffix not in (".part", ".ytdl")]
            if not candidates:
                raise RuntimeError("File hasil unduhan tidak ditemukan. Coba lagi.")
            candidates[0].rename(output_path)
        size = output_path.stat().st_size
        if size > MAX_SIZE_BYTES:
            output_path.unlink(missing_ok=True)
            raise RuntimeError("Ukuran video melebihi batas 200 MB.")
        if size == 0:
            output_path.unlink(missing_ok=True)
            raise RuntimeError("File hasil unduhan kosong. Coba lagi.")
        set_job(job_id, status="ready", progress=100, error=None,
                filename=safe_filename(title, video_id), size_bytes=size,
                file_path=str(output_path), finished_at=time.time())
    except RuntimeError as exc:
        output_path.unlink(missing_ok=True)
        set_job(job_id, status="error", progress=0, error=str(exc),
                finished_at=time.time())
    except Exception:
        output_path.unlink(missing_ok=True)
        set_job(job_id, status="error", progress=0,
                error="Terjadi kesalahan di server. Coba lagi nanti.",
                finished_at=time.time())


def worker_loop():
    while True:
        kind, job_id = job_queue.get()
        try:
            if kind == "clips":
                process_clip_job(job_id)
            else:
                process_job(job_id)
        finally:
            job_queue.task_done()


def cleanup_loop():
    while True:
        time.sleep(60)
        now = time.time()
        with jobs_lock:
            expired = [
                job for job in jobs.values()
                if job.get("finished_at") and now - job["finished_at"] > FILE_TTL_SECONDS
            ]
        for job in expired:
            if job.get("file_path"):
                Path(job["file_path"]).unlink(missing_ok=True)
            if job["status"] == "ready":
                set_job(job["job_id"], status="error", progress=0, file_path=None,
                        error="File sudah dihapus otomatis dari server (lebih dari 30 menit). "
                              "Kirim ulang link-nya bila masih perlu.")
        with jobs_lock:
            expired_clips = [
                job for job in clip_jobs.values()
                if job.get("finished_at") and now - job["finished_at"] > FILE_TTL_SECONDS
                and job["status"] == "ready"
            ]
        for job in expired_clips:
            shutil.rmtree(JOBS_DIR / "clips" / job["job_id"], ignore_errors=True)
            set_clip_job(job["job_id"], status="error", progress=0, clips=[],
                         stage="Kedaluwarsa.",
                         error="Klip sudah dihapus otomatis dari server (lebih dari 30 menit). "
                               "Kirim ulang link-nya bila masih perlu.")


# ---------------------------------------------------------------------------
# Klip langsung dari link YouTube: server yang bekerja, pengguna hanya
# menerima klip hasil (tidak mengunduh video penuh ke HP).
# ---------------------------------------------------------------------------

clip_jobs = {}

HOOK_WORDS = {
    "kenapa", "mengapa", "bagaimana", "gimana", "rahasia", "ternyata",
    "jangan", "stop", "berhenti", "gagal", "salah", "bahaya", "penting",
    "wajib", "harus", "pertama", "terakhir", "paling", "mustahil",
    "mengejutkan", "kaget", "takut", "marah", "sedih", "senang", "lucu",
    "gila", "parah", "hebat", "luar", "biasa", "uang", "gratis", "kaya",
    "miskin", "sukses", "menang", "kalah", "mati", "hidup", "cinta",
    "why", "how", "secret", "never", "stop", "fail", "failed", "wrong",
    "danger", "important", "first", "last", "most", "impossible",
    "shocking", "scared", "angry", "sad", "happy", "funny", "crazy",
    "money", "free", "rich", "success", "win", "lose", "death", "love",
    "nobody", "everybody", "always", "truth", "lie", "mistake",
}
STOPWORDS = {
    "yang", "dan", "di", "ke", "dari", "ini", "itu", "ada", "tidak",
    "nggak", "gak", "aja", "saja", "juga", "untuk", "dengan", "pada",
    "adalah", "akan", "sudah", "udah", "bisa", "kamu", "saya", "aku",
    "dia", "mereka", "kita", "kami", "nya", "lah", "kah", "pun", "atau",
    "tapi", "tetapi", "karena", "kalau", "kalo", "jadi", "terus", "lalu",
    "the", "and", "for", "with", "that", "this", "you", "your", "are",
    "was", "were", "have", "has", "had", "not", "but", "they", "them",
    "then", "than", "just", "like", "what", "when", "where", "which",
    "there", "their", "about", "would", "could", "should", "into",
}
FORMAT_SIZE = {"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (720, 720)}


def set_clip_job(job_id, **changes):
    with jobs_lock:
        job = clip_jobs.get(job_id)
        if job is not None:
            job.update(changes)
    return job


def public_clip_job(job):
    clips = []
    for clip in job["clips"]:
        public = {k: v for k, v in clip.items() if not k.startswith("_")}
        token = sign_download_token(
            f"clip:{job['job_id']}:{clip['index']}", download_expiry(job))
        public["file_url"] = (
            f"/api/clip-jobs/{job['job_id']}/clips/{clip['index']}/file"
            f"?token={token}")
        clips.append(public)
    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "progress": job["progress"],
        "stage": job["stage"],
        "title": job["title"],
        "duration_seconds": job["duration_seconds"],
        "clips": clips,
        "error": job["error"] or "",
    }


def clean_caption_text(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = re.sub(r"\[[^\]]*\]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def fetch_captions(meta):
    """Ambil caption YouTube (manual dulu, Indonesia dulu). Tanpa video.

    Kembalikan (cues, bahasa) atau ([], None). cues: [{start,end,text}].
    """
    sources = []
    for kind in ("subtitles", "automatic_captions"):
        tracks = meta.get(kind) or {}
        for lang in ("id-orig", "id", "en-orig", "en"):
            if lang in tracks:
                sources.append((lang, tracks[lang]))
    # Manual Indonesia > manual Inggris > otomatis Indonesia > otomatis Inggris
    order = {"id-orig": 0, "id": 1, "en-orig": 2, "en": 3}
    manual = [(l, t) for l, t in sources[:4]]
    auto = [(l, t) for l, t in sources[4:]]
    ranked = sorted(manual, key=lambda x: order[x[0]]) + \
        sorted(auto, key=lambda x: order[x[0]])
    for lang, formats in ranked:
        chosen = None
        for ext in ("json3", "vtt", "srt"):
            for fmt in formats:
                if fmt.get("ext") == ext and fmt.get("url"):
                    chosen = fmt
                    break
            if chosen:
                break
        if not chosen:
            continue
        try:
            request = urllib.request.Request(
                chosen["url"], headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read(5 * 1024 * 1024)
        except Exception:
            continue
        cues = parse_captions(raw, chosen.get("ext"))
        if cues:
            return cues, ("en" if lang.startswith("en") else "id")
    return [], None


def parse_captions(raw, ext):
    cues = []
    try:
        text = raw.decode("utf-8", "replace")
    except Exception:
        return cues
    if ext == "json3":
        try:
            data = json.loads(text)
        except ValueError:
            return cues
        for event in data.get("events") or []:
            segs = event.get("segs") or []
            line = clean_caption_text("".join(s.get("utf8", "") for s in segs))
            if not line:
                continue
            start = (event.get("tStartMs") or 0) / 1000.0
            dur = (event.get("dDurationMs") or 2000) / 1000.0
            cues.append({"start": start, "end": start + max(dur, 0.5),
                         "text": line})
    else:  # vtt / srt
        stamp = re.compile(
            r"(\d+):(\d+):(\d+)[.,](\d+)\s*-->\s*(\d+):(\d+):(\d+)[.,](\d+)")
        blocks = re.split(r"\n\s*\n", text)
        for block in blocks:
            match = stamp.search(block)
            if not match:
                continue
            g = [int(x) for x in match.groups()]
            start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
            end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
            lines = [ln for ln in block.splitlines()
                     if "-->" not in ln and not ln.strip().isdigit()
                     and ln.strip() not in ("WEBVTT", "")]
            line = clean_caption_text(" ".join(lines))
            if line:
                cues.append({"start": start, "end": end, "text": line})
    # Caption otomatis sering bergulir (baris lama diulang). Buang duplikat
    # persis yang berurutan dan rapikan urutannya.
    cues.sort(key=lambda c: c["start"])
    deduped = []
    for cue in cues:
        if deduped and cue["text"] == deduped[-1]["text"]:
            deduped[-1]["end"] = max(deduped[-1]["end"], cue["end"])
            continue
        deduped.append(cue)
    # Caption otomatis bergulir: durasi cue sering tumpang tindih dengan
    # cue berikutnya. Potong akhir cue di awal cue berikutnya supaya
    # subtitle tidak tampil dua baris bertumpuk.
    for i, cue in enumerate(deduped):
        if i + 1 < len(deduped) and deduped[i + 1]["start"] > cue["start"]:
            cue["end"] = min(cue["end"], deduped[i + 1]["start"])
        if cue["end"] <= cue["start"]:
            cue["end"] = cue["start"] + 0.5
    return deduped


def cue_score(text):
    words = re.findall(r"[A-Za-zÀ-ÿ0-9']+", text.lower())
    score = 0.0
    reasons = []
    if "?" in text:
        score += 3
        reasons.append("Ada pertanyaan")
    if "!" in text:
        score += 2
        reasons.append("Nada menekankan")
    if re.search(r"\d", text):
        score += 2.5
        reasons.append("Menyebut angka")
    hooks = [w for w in words if w in HOOK_WORDS]
    if hooks:
        score += 2.0 * min(len(hooks), 3)
        reasons.append("Kata hook atau emosi")
    if any(w.isupper() and len(w) > 3 for w in text.split()):
        score += 1
    return score, reasons


FILLER_WORDS = {
    "eh", "um", "uh", "anu", "hmm", "eee", "emm", "like", "uhm",
}
PAYOFF_WORDS = {
    "ternyata", "akhirnya", "hasilnya", "makanya", "jadi", "kesimpulan",
    "intinya", "buktinya", "finally", "actually", "result", "so",
}


def group_sentences(cues):
    """Kelompokkan cue caption jadi kalimat/ucapan utuh.

    Caption otomatis YouTube sering berupa potongan frasa tanpa tanda
    baca. Kalimat ditutup bila ada tanda akhir (. ? !), jeda bicara
    cukup panjang, atau ucapan sudah cukup panjang. Hasilnya dipakai
    sebagai batas potong supaya klip tidak mulai/berakhir di tengah
    kalimat atau di tengah kata.
    """
    sentences = []
    current = []
    for cue in cues:
        if current:
            gap = cue["start"] - current[-1]["end"]
            span = current[-1]["end"] - current[0]["start"]
            if gap > 0.9 or span >= 6.0:
                sentences.append(current)
                current = []
        current.append(cue)
        if re.search(r"[.?!…][\"')\]]*\s*$", cue["text"].strip()):
            sentences.append(current)
            current = []
    if current:
        sentences.append(current)
    grouped = []
    for group in sentences:
        text = " ".join(c["text"].strip() for c in group).strip()
        if not text:
            continue
        grouped.append({
            "start": group[0]["start"],
            "end": group[-1]["end"],
            "text": text,
            "cues": group,
        })
    return grouped


def _moment_candidate(sentences, first, last, duration, length):
    chosen = sentences[first:last + 1]
    start = chosen[0]["start"]
    end = min(chosen[-1]["end"], duration)
    span = max(end - start, 0.1)
    cues = [c for sent in chosen for c in sent["cues"]]
    words = sum(len(c["text"].split()) for c in cues)
    density = words / span

    # Hook pembuka: omongan di 3,5 detik pertama klip menentukan apakah
    # penonton berhenti scroll, jadi bobotnya jauh lebih besar.
    opening = [sent for sent in chosen
               if sent["start"] < start + 3.5] or chosen[:1]
    opening_score = sum(cue_score(sent["text"])[0] for sent in opening)
    total_hook = sum(cue_score(sent["text"])[0] for sent in chosen)

    speech = sum(max(0.0, min(c["end"], end) - max(c["start"], start))
                 for c in cues)
    speech_ratio = min(speech / span, 1.0)
    all_words = re.findall(r"[A-Za-zÀ-ÿ']+",
                           " ".join(c["text"] for c in cues).lower())
    filler_ratio = (sum(1 for w in all_words if w in FILLER_WORDS)
                    / max(len(all_words), 1))

    last_text = chosen[-1]["text"].strip()
    ends_complete = bool(re.search(r"[.?!…][\"')\]]*\s*$", last_text))
    payoff = cue_score(last_text)[0]
    if any(w in PAYOFF_WORDS for w in
           re.findall(r"[A-Za-zÀ-ÿ']+", last_text.lower())):
        payoff += 1.5

    length_fit = 1.0 - min(abs(span - length) / max(length, 1), 1.0)
    raw = (opening_score * 6.0
           + total_hook * 1.6
           + min(density, 3.2) * 5.0
           + speech_ratio * 6.0
           + payoff * 2.0
           + length_fit * 4.0
           + (3.0 if ends_complete else 0.0)
           - filler_ratio * 30.0
           - max(0.0, 0.55 - speech_ratio) * 12.0)

    reasons = []
    if opening_score >= 3:
        reasons.append("Hook kuat di 3 detik pertama")
    if ends_complete:
        reasons.append("Berakhir di kalimat utuh")
    if density >= 2.0 and speech_ratio >= 0.7:
        reasons.append("Bicara padat tanpa jeda panjang")
    if payoff >= 3:
        reasons.append("Penutup momennya kuat")
    for sent in chosen:
        for reason in cue_score(sent["text"])[1]:
            if reason not in reasons:
                reasons.append(reason)
    if not reasons:
        reasons.append("Isi omongan paling kuat di bagian ini")
    return {
        "start": round(start, 2), "end": round(end, 2), "raw": raw,
        "cues": cues, "sentences": chosen, "reasons": reasons,
        "hook_sentence": opening[0]["text"] if opening else "",
    }


def pick_moments_from_cues(cues, duration, clip_seconds, max_clips):
    """Pilih momen dari caption: batas kalimat utuh + hook pembuka.

    Implementasi orisinal KlipKu (aturan ringan, tanpa LLM/API
    berbayar) yang terinspirasi pola umum alat clip open-source:
    klip membuka dengan hook, tidak memotong di tengah kalimat,
    dan hasil tidak menumpuk di satu bagian video.
    """
    length = min(float(clip_seconds), float(duration))
    sentences = group_sentences(cues)
    if not sentences:
        return []
    candidates = []
    for first in range(len(sentences)):
        best = None
        for last in range(first, len(sentences)):
            span = sentences[last]["end"] - sentences[first]["start"]
            if span > length + 2.5 and last > first:
                break
            if span < 0.55 * length and not (
                    first == 0 and last == len(sentences) - 1):
                # Terlalu pendek untuk durasi pilihan; kecuali memang
                # seluruh video lebih pendek dari durasi klip.
                if last < len(sentences) - 1:
                    continue
                break
            cand = _moment_candidate(
                sentences, first, last, duration, length)
            if best is None or cand["raw"] > best["raw"]:
                best = cand
            if span >= length:
                break
        if best is not None:
            candidates.append(best)
    if not candidates:
        return []
    top = max(c["raw"] for c in candidates) or 1.0
    for cand in candidates:
        cand["score"] = int(round(55 + 45 * max(cand["raw"], 0) / top))
    # Keragaman: pilih bertahap, kandidat yang banyak tumpang tindih
    # dengan yang sudah terpilih kena penalti besar (dan ditolak bila
    # tumpang tindihnya lebih dari 60%), supaya klip tersebar.
    chosen = []
    pool = list(candidates)
    while pool and len(chosen) < max_clips:
        def adjusted(cand):
            penalty = 0.0
            for picked in chosen:
                overlap = (min(cand["end"], picked["end"])
                           - max(cand["start"], picked["start"]))
                if overlap > 0:
                    frac = overlap / max(cand["end"] - cand["start"], 0.1)
                    penalty = max(penalty, frac)
            return cand["raw"] - penalty * top * 1.2, penalty
        ranked = sorted(pool, key=lambda c: (-adjusted(c)[0], c["start"]))
        picked = None
        for cand in ranked:
            if adjusted(cand)[1] <= 0.6:
                picked = cand
                break
        if picked is None:
            break
        chosen.append(picked)
        pool.remove(picked)
    chosen.sort(key=lambda c: -c["score"])
    return chosen


def audio_energy_per_second(job_dir, url):
    """Unduh audio saja kualitas rendah, hitung energi suara per detik."""
    audio_path = job_dir / "audio.wav"
    result = run_ytdlp(
        ["--no-playlist", "--no-warnings", "-f", "worstaudio/ba",
         "-x", "--audio-format", "wav",
         "--postprocessor-args", "ffmpeg:-ac 1 -ar 8000",
         "-o", str(job_dir / "audio.%(ext)s"), url],
        timeout=600)
    if result.returncode != 0 or not audio_path.exists():
        raise RuntimeError(friendly_error(result.stderr))
    import array
    import wave
    energies = []
    with wave.open(str(audio_path), "rb") as handle:
        rate = handle.getframerate()
        width = handle.getsampwidth()
        channels = handle.getnchannels()
        while True:
            frames = handle.readframes(rate)
            if not frames:
                break
            if width == 2:
                samples = array.array("h")
                samples.frombytes(frames[:len(frames) - len(frames) % 2])
            elif width == 1:
                samples = array.array("b", [b - 128 for b in frames])
            else:
                break
            if channels > 1:
                samples = samples[::channels]
            if not samples:
                energies.append(0.0)
                continue
            mean_square = sum(s * s for s in samples) / len(samples)
            energies.append(math.sqrt(mean_square))
    audio_path.unlink(missing_ok=True)
    return energies


def pick_moments_from_energy(energies, duration, clip_seconds, max_clips):
    length = min(float(clip_seconds), float(duration))
    last_start = max(0, int(duration - length))
    candidates = []
    for start in range(0, last_start + 1, 2):
        window = energies[start:start + int(length)] or [0.0]
        mean = sum(window) / len(window)
        peak = max(window)
        raw = mean + 0.5 * peak
        candidates.append({"start": float(start), "end": start + length,
                           "raw": raw, "cues": []})
    if not candidates:
        candidates = [{"start": 0.0, "end": length, "raw": 1.0, "cues": []}]
    top = max(c["raw"] for c in candidates) or 1.0
    for cand in candidates:
        cand["score"] = int(round(55 + 45 * cand["raw"] / top))
    candidates.sort(key=lambda c: (-c["raw"], c["start"]))
    chosen = []
    for cand in candidates:
        overlap = any(
            min(cand["end"], c["end"]) - max(cand["start"], c["start"])
            > 0.25 * length for c in chosen)
        if not overlap:
            chosen.append(cand)
        if len(chosen) >= max_clips:
            break
    chosen.sort(key=lambda c: -c["score"])
    return chosen


def extract_hashtags(text, lang, limit=5):
    words = re.findall(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ0-9]{2,}", (text or "").lower())
    counts = {}
    for word in words:
        if word in STOPWORDS:
            continue
        counts[word] = counts.get(word, 0) + 1
    ranked = sorted(counts, key=lambda w: (-counts[w], -len(w)))
    tags = []
    for word in ranked:
        tag = "#" + re.sub(r"[^a-z0-9]", "", unicodedata.normalize(
            "NFKD", word).encode("ascii", "ignore").decode())
        if len(tag) > 3 and tag not in tags:
            tags.append(tag)
        if len(tags) >= limit:
            break
    if "#shorts" not in tags:
        tags.append("#shorts")
    return tags


def clip_title_caption(moment, video_title, lang, has_captions):
    """Judul + caption + hashtag otomatis dari isi momen, tanpa mengarang."""
    cues = moment.get("cues") or []
    if has_captions and cues:
        sentences = moment.get("sentences") or []
        if sentences:
            strongest = max(
                sentences,
                key=lambda sent: cue_score(sent["text"])[0]
                + min(len(sent["text"].split()), 14) * 0.1)
            sentence = strongest["text"].strip()
        else:
            strongest = max(cues, key=lambda c: cue_score(c["text"])[0]
                            + len(c["text"].split()) * 0.1)
            sentence = strongest["text"].strip()
        title = sentence[:1].upper() + sentence[1:]
        if len(title) > 80:
            title = title[:77].rsplit(" ", 1)[0] + "..."
        full_text = " ".join(c["text"] for c in cues)
        hashtags = extract_hashtags(full_text + " " + (video_title or ""), lang)
        caption = sentence
        if video_title and video_title.lower() not in sentence.lower():
            caption = f"{sentence}\nDari video: {video_title}" \
                if lang != "en" else f"{sentence}\nFrom the video: {video_title}"
        caption = caption + "\n" + " ".join(hashtags)
        subtitle_text = full_text
    else:
        start = int(moment["start"])
        stamp = f"{start // 60:02d}:{start % 60:02d}"
        base = (video_title or "Video").strip()
        title = f"{base} | Momen {stamp}"[:90]
        hashtags = extract_hashtags(base, lang)
        if lang == "en":
            caption = (f"A moment from \"{base}\" at {stamp}. "
                       "Captions were not available for this video.\n"
                       + " ".join(hashtags))
        else:
            caption = (f"Potongan dari video \"{base}\" di menit {stamp}. "
                       "Caption video ini tidak tersedia, jadi klip ini "
                       "tanpa subtitle.\n" + " ".join(hashtags))
        subtitle_text = ""
    return title, caption, hashtags, subtitle_text


def moment_reason(moment, has_captions):
    if not has_captions:
        return ("Caption video tidak tersedia, momen dipilih dari bagian "
                "suara paling ramai. Klip ini tanpa subtitle.")
    if moment.get("reasons"):
        return ", ".join(moment["reasons"][:4]) + "."
    reasons = []
    for cue in moment.get("cues") or []:
        for reason in cue_score(cue["text"])[1]:
            if reason not in reasons:
                reasons.append(reason)
    words = sum(len(c["text"].split()) for c in moment.get("cues") or [])
    length = max(moment["end"] - moment["start"], 1)
    if words / length >= 2:
        reasons.append("Bicara padat")
    if not reasons:
        reasons.append("Isi omongan paling kuat di bagian ini")
    return ", ".join(reasons[:4]) + "."


def ass_time(seconds):
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int(seconds % 3600 // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def write_ass(path, cues, clip_start, width, height):
    font_size = max(28, int(height * 0.042))
    margin_v = int(height * 0.16)
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: KlipKu,DejaVu Sans,{font_size},&H00FFFFFF,&H0000FFFF,"
        f"&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,3,1,2,40,40,"
        f"{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, "
        "MarginV, Effect, Text",
    ]
    for cue in cues:
        start = cue["start"] - clip_start
        end = cue["end"] - clip_start
        if end <= 0:
            continue
        text = cue["text"].replace("{", "(").replace("}", ")")
        # Kata kunci pertama diwarnai kuning.
        words = text.split()
        for i, word in enumerate(words):
            plain = re.sub(r"[^A-Za-zÀ-ÿ0-9']", "", word).lower()
            if plain in HOOK_WORDS or re.search(r"\d", word):
                words[i] = "{\\c&H0000FFFF&}" + word + "{\\c&H00FFFFFF&}"
                break
        text = " ".join(words)
        # Pecah baris manual supaya maks 2 baris terbaca.
        if len(text) > 42 and "\\N" not in text:
            mid = len(words) // 2
            text = " ".join(words[:mid]) + "\\N" + " ".join(words[mid:])
        lines.append(
            f"Dialogue: 0,{ass_time(start)},{ass_time(end)},KlipKu,,0,0,0,,{text}")
    path.write_text("\n".join(lines), encoding="utf-8")


def find_font():
    for candidate in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"):
        if Path(candidate).exists():
            return candidate
    return None


def render_clip(job_dir, url, moment, index, fmt_name, has_captions):
    width, height = FORMAT_SIZE[fmt_name]
    start, end = moment["start"], moment["end"]
    section_path = job_dir / f"section-{index}.mp4"
    result = run_ytdlp(
        ["--no-playlist", "--no-warnings",
         "-f", "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b",
         "-S", "res:720,vcodec:h264",
         "--merge-output-format", "mp4",
         "--download-sections", f"*{start:.2f}-{end:.2f}",
         "--force-keyframes-at-cuts",
         "-o", str(section_path), url],
        timeout=900)
    if result.returncode != 0 or not section_path.exists():
        raise RuntimeError(friendly_error(result.stderr))

    ass_path = None
    if has_captions and moment.get("cues"):
        ass_path = job_dir / f"clip-{index}.ass"
        write_ass(ass_path, moment["cues"], start, width, height)

    filters = [
        f"crop='min(iw,ih*{width}/{height})':'min(ih,iw*{height}/{width})'",
        f"scale={width}:{height}",
        "setsar=1",
    ]
    if ass_path:
        filters.append(f"ass='{ass_path}'")
    font = find_font()
    drawtext = ("drawtext=text='KlipKu':fontsize=" + str(max(20, int(height * 0.026)))
                + ":fontcolor=white@0.9:box=1:boxcolor=black@0.35:boxborderw=8"
                + ":x=w-tw-16:y=16")
    if font:
        drawtext += f":fontfile='{font}'"
    filters.append(drawtext)

    output_path = job_dir / f"clip-{index}.mp4"
    command = [
        "ffmpeg", "-y", "-v", "error", "-i", str(section_path),
        "-vf", ",".join(filters),
        "-t", f"{end - start:.2f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(output_path),
    ]
    result = subprocess.run(command, capture_output=True, text=True,
                            timeout=900)
    section_path.unlink(missing_ok=True)
    if ass_path:
        ass_path.unlink(missing_ok=True)
    if result.returncode != 0 or not output_path.exists() \
            or output_path.stat().st_size == 0:
        raise RuntimeError("Render klip gagal di server. Coba lagi.")
    return output_path


def process_clip_job(job_id):
    with jobs_lock:
        job = clip_jobs.get(job_id)
        if job is None:
            return
        url = job["url"]
        video_id = job["video_id"]
        clip_seconds = job["clip_seconds"]
        max_clips = job["max_clips"]
        fmt_name = job["format"]
    job_dir = JOBS_DIR / "clips" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    set_clip_job(job_id, status="analyzing", progress=5,
                 stage="Membaca data dan caption video...")
    try:
        meta = probe_metadata(url)
        if meta.get("is_live"):
            raise RuntimeError("Video ini sedang live. Tunggu live selesai, lalu coba lagi.")
        duration = meta.get("duration")
        title = meta.get("title") or ""
        if not duration:
            raise RuntimeError("Durasi video tidak terbaca. Coba link lain.")
        if duration > MAX_DURATION_SECONDS:
            raise RuntimeError(
                f"Video terlalu panjang ({int(duration // 60)} menit). Batasnya 30 menit.")
        set_clip_job(job_id, title=title or None,
                     duration_seconds=int(duration), progress=15,
                     stage="Mencari momen terbaik dari isi video...")

        cues, lang = fetch_captions(meta)
        has_captions = bool(cues)
        if has_captions:
            moments = pick_moments_from_cues(
                cues, duration, clip_seconds, max_clips)
        else:
            set_clip_job(
                job_id, progress=25,
                stage="Caption video tidak tersedia. Momen dipilih dari "
                      "suara paling ramai, klip tanpa subtitle.")
            energies = audio_energy_per_second(job_dir, url)
            moments = pick_moments_from_energy(
                energies, duration, clip_seconds, max_clips)
            lang = "id"
        if not moments:
            raise RuntimeError("Tidak ada momen yang bisa dipotong dari video ini.")

        set_clip_job(job_id, status="rendering", progress=40,
                     stage=f"Memotong {len(moments)} klip di server...")
        clips = []
        for index, moment in enumerate(moments, start=1):
            set_clip_job(
                job_id,
                progress=40 + int(55 * (index - 1) / len(moments)),
                stage=f"Memotong klip {index} dari {len(moments)}...")
            output_path = render_clip(
                job_dir, url, moment, index, fmt_name, has_captions)
            c_title, c_caption, c_hashtags, c_subtitle = clip_title_caption(
                moment, title, lang, has_captions)
            filename = safe_filename(
                f"{title} klip {index}", video_id)
            clips.append({
                "index": index,
                "start_seconds": round(moment["start"], 2),
                "end_seconds": round(moment["end"], 2),
                "score": moment["score"],
                "reason": moment_reason(moment, has_captions),
                "title": c_title,
                "caption": c_caption,
                "hashtags": c_hashtags,
                "subtitle_text": c_subtitle,
                "file_url": f"/api/clip-jobs/{job_id}/clips/{index}/file",
                "filename": filename,
                "size_bytes": output_path.stat().st_size,
                "_path": str(output_path),
            })
        set_clip_job(job_id, status="ready", progress=100, error=None,
                     stage="Selesai. Klip siap diunduh.",
                     clips=clips, finished_at=time.time())
    except RuntimeError as exc:
        shutil.rmtree(job_dir, ignore_errors=True)
        set_clip_job(job_id, status="error", progress=0, error=str(exc),
                     stage="Gagal.", finished_at=time.time())
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        set_clip_job(job_id, status="error", progress=0,
                     error="Terjadi kesalahan di server. Coba lagi nanti.",
                     stage="Gagal.", finished_at=time.time())


class Handler(BaseHTTPRequestHandler):
    server_version = "KlipKuBackend/1.0"
    sys_version = ""

    def log_message(self, fmt, *args):
        # Jangan pernah menulis token unduhan ke log: buang query string.
        message = fmt % args
        message = re.sub(r"(\?token=)[^&\s\"]+", r"\1[disembunyikan]", message)
        sys.stderr.write("%s - %s\n" % (self.address_string(), message))

    def client_ip(self):
        forwarded = self.headers.get("X-Forwarded-For") or ""
        if forwarded:
            return forwarded.split(",")[0].strip()
        return self.client_address[0]

    def send_cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.send_header("Access-Control-Expose-Headers",
                         "Content-Length, Content-Range, Content-Disposition")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")

    def send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _method_not_allowed(self):
        return self.send_json(405, {"error": "Metode tidak diizinkan."})

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        token = (parse_qs(parsed.query).get("token") or [""])[0]
        if path == "/health":
            return self.send_json(200, {"ok": True, "service": "klipku-backend"})
        match = re.match(r"^/api/jobs/([a-f0-9]{32})(/file)?$", path)
        if match:
            job_id, is_file = match.group(1), match.group(2)
            with jobs_lock:
                job = jobs.get(job_id)
                snapshot = dict(job) if job else None
            if snapshot is None:
                return self.send_json(404, {"error": "Job tidak ditemukan atau sudah kedaluwarsa."})
            if is_file:
                if not verify_download_token(f"job:{job_id}", token):
                    return self.send_json(403, {
                        "error": "Tautan unduhan tidak valid atau sudah "
                                 "kedaluwarsa. Buka lagi status job-nya "
                                 "untuk mendapat tautan baru."})
                return self.send_file(snapshot)
            return self.send_json(200, public_job(snapshot))
        match = re.match(r"^/api/clip-jobs/([a-f0-9]{32})$", path)
        if match:
            with jobs_lock:
                job = clip_jobs.get(match.group(1))
                snapshot = dict(job) if job else None
            if snapshot is None:
                return self.send_json(404, {"error": "Job klip tidak ditemukan atau sudah kedaluwarsa."})
            return self.send_json(200, public_clip_job(snapshot))
        match = re.match(r"^/api/clip-jobs/([a-f0-9]{32})/clips/(\d+)/file$", path)
        if match:
            job_id, index = match.group(1), int(match.group(2))
            with jobs_lock:
                job = clip_jobs.get(job_id)
                snapshot = dict(job) if job else None
            if snapshot is None:
                return self.send_json(404, {"error": "Job klip tidak ditemukan atau sudah kedaluwarsa."})
            clip = next((c for c in snapshot["clips"]
                         if c["index"] == index), None)
            if not verify_download_token(f"clip:{job_id}:{index}", token):
                return self.send_json(403, {
                    "error": "Tautan unduhan tidak valid atau sudah "
                             "kedaluwarsa. Buka lagi status job-nya "
                             "untuk mendapat tautan baru."})
            if snapshot["status"] != "ready" or clip is None:
                return self.send_json(409, {
                    "error": snapshot.get("error") or "Klip belum siap diunduh."})
            return self.serve_path(Path(clip["_path"]), clip["filename"])
        return self.send_json(404, {"error": "Alamat tidak ditemukan."})

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/api/youtube", "/api/youtube/clips"):
            return self.send_json(404, {"error": "Alamat tidak ditemukan."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            return self.send_json(400, {"error": "Isi permintaan tidak valid."})
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self.send_json(400, {"error": "Isi permintaan harus JSON yang valid."})
        if not isinstance(payload, dict) or payload.get("rights") is not True:
            return self.send_json(400, {
                "error": "Centang dulu pernyataan hak: hanya video milikmu sendiri "
                         "atau yang kamu punya izin memotongnya."})
        video_id = extract_video_id(payload.get("url"))
        if video_id is None:
            return self.send_json(400, {
                "error": "Link bukan link YouTube yang valid. "
                         "Contoh: youtube.com/watch, youtu.be, shorts, live, atau embed."})
        if path == "/api/youtube/clips":
            return self.create_clip_job(payload, video_id)
        if not allow_new_job(self.client_ip()):
            return self.send_json(429, {
                "error": "Terlalu banyak permintaan dari jaringanmu. "
                         "Batasnya 5 video per jam, coba lagi nanti."})
        job_id = uuid.uuid4().hex
        job = {
            "job_id": job_id, "status": "queued", "progress": 0,
            "title": None, "duration_seconds": None, "filename": None,
            "size_bytes": None, "error": None,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "video_id": video_id, "file_path": None,
            "created_at": time.time(), "finished_at": None,
        }
        with jobs_lock:
            jobs[job_id] = job
        job_queue.put(("video", job_id))
        return self.send_json(202, {"job_id": job_id, "status": "queued"})

    def create_clip_job(self, payload, video_id):
        clip_seconds = payload.get("clip_seconds", 30)
        max_clips = payload.get("max_clips", 5)
        fmt_name = payload.get("format", "9:16")
        if clip_seconds not in (15, 30, 45, 60):
            return self.send_json(400, {
                "error": "clip_seconds harus salah satu dari 15, 30, 45, 60."})
        if not isinstance(max_clips, int) or isinstance(max_clips, bool) \
                or not 1 <= max_clips <= 8:
            return self.send_json(400, {
                "error": "max_clips harus angka 1 sampai 8."})
        if fmt_name not in FORMAT_SIZE:
            return self.send_json(400, {
                "error": 'format harus "9:16", "16:9", atau "1:1".'})
        if not allow_new_job(self.client_ip()):
            return self.send_json(429, {
                "error": "Terlalu banyak permintaan dari jaringanmu. "
                         "Batasnya 5 video per jam, coba lagi nanti."})
        job_id = uuid.uuid4().hex
        job = {
            "job_id": job_id, "status": "queued", "progress": 0,
            "stage": "Antre di server...", "title": None,
            "duration_seconds": None, "clips": [], "error": None,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "video_id": video_id, "clip_seconds": clip_seconds,
            "max_clips": max_clips, "format": fmt_name,
            "created_at": time.time(), "finished_at": None,
        }
        with jobs_lock:
            clip_jobs[job_id] = job
        job_queue.put(("clips", job_id))
        return self.send_json(202, {"job_id": job_id, "status": "queued"})

    def send_file(self, job):
        if job["status"] != "ready" or not job.get("file_path"):
            return self.send_json(409, {
                "error": job.get("error") or "File belum siap diunduh."})
        return self.serve_path(Path(job["file_path"]),
                               job.get("filename") or "video.mp4")

    def serve_path(self, file_path, filename):
        if not file_path.exists():
            return self.send_json(410, {
                "error": "File sudah dihapus otomatis dari server. Kirim ulang link-nya."})
        size = file_path.stat().st_size
        start, end, status = 0, size - 1, 200
        range_header = self.headers.get("Range") or ""
        match = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
        if match and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
                end = int(match.group(2)) if match.group(2) else size - 1
            else:
                suffix = int(match.group(2))
                start = max(0, size - suffix)
            if start > end or start >= size:
                self.send_response(416)
                self.send_cors()
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_cors()
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header(
            "Content-Disposition",
            f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}")
        self.end_headers()
        with open(file_path, "rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                chunk = handle.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)


_workers_started = False
_workers_lock = threading.Lock()


def start_pot_provider():
    """Jalankan provider PO token bgutil lokal bila tersedia di kontainer.

    Hanya mendengarkan 127.0.0.1, tidak terbuka ke internet. Kegagalan
    di sini tidak menghentikan server; yt-dlp tetap jalan tanpa token.
    """
    provider = pathlib.Path("/opt/bgutil-provider/build/main.js")
    if not provider.exists():
        return
    try:
        subprocess.Popen(
            ["node", str(provider), "--host", "127.0.0.1",
             "--port", "4416"],
            cwd=str(provider.parent.parent),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        print("provider PO token lokal jalan di 127.0.0.1:4416",
              flush=True)
    except Exception:
        print("provider PO token gagal jalan; lanjut tanpa token",
              flush=True)


def ensure_workers():
    """Jalankan antrean job sekali saja.

    Platform yang mengimpor app.py sebagai modul (bukan menjalankan
    `python app.py`) tidak pernah memanggil main(), jadi pekerja antrean
    harus ikut hidup saat modul diimpor. Tanpa ini job macet di "queued".
    """
    global _workers_started
    with _workers_lock:
        if _workers_started:
            return
        _workers_started = True
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    start_pot_provider()
    threading.Thread(target=worker_loop, daemon=True).start()
    threading.Thread(target=cleanup_loop, daemon=True).start()


def main():
    ensure_workers()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"klipku-backend jalan di port {PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
else:
    ensure_workers()
