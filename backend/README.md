# KlipKu Backend

Backend kecil untuk KlipKu: pengguna menempel link YouTube **video miliknya
sendiri atau yang ia punya izin memotongnya**, server mengambil file MP4-nya
(maks 720p), lalu frontend KlipKu memotongnya di browser pengguna.

- Frontend: GitHub Pages (gratis)
- Backend: Render free (gratis)
- Kunci rahasia server hanya di environment `KLIPKU_SECRET`, tidak di kode

## API

| Metode | Alamat | Keterangan |
| --- | --- | --- |
| GET | `/health` | `{"ok":true,"service":"klipku-backend"}` |
| POST | `/api/youtube` | Body `{"url":"...","rights":true}` → `202 {"job_id":"...","status":"queued"}` |
| GET | `/api/jobs/{job_id}` | Status: `queued`, `downloading`, `ready`, atau `error`, plus progres 0–100 |
| GET | `/api/jobs/{job_id}/file` | File MP4, mendukung Range |

Aturan server: link harus YouTube valid (watch, youtu.be, shorts, live,
embed), `rights` wajib `true`, durasi maks 30 menit, ukuran maks 200 MB,
satu unduhan berjalan pada satu waktu (sisanya antre), file sementara
dihapus otomatis sesudah 30 menit.

## Deploy gratis dari HP (Render + GitHub)

1. Upload folder ini ke repo GitHub kamu (boleh repo yang sama dengan
   frontend, taruh di folder `klipku-backend`).
2. Buka **render.com** di browser HP, daftar/masuk pakai akun GitHub.
3. Ketuk **New +** → **Web Service**.
4. Pilih repo yang berisi folder ini, ketuk **Connect**.
5. Isi:
   - **Name**: `klipku-backend`
   - **Region**: Singapore (paling dekat Indonesia)
   - **Root Directory**: `klipku-backend` (kosongkan bila folder ini di akar repo)
   - **Runtime/Language**: Docker
   - **Instance Type**: Free
6. Ketuk **Create Web Service**. Tunggu build selesai (beberapa menit).
7. Render memberi alamat seperti `https://klipku-backend.onrender.com`.
   Buka `alamat-itu/health` di browser: harus muncul
   `{"ok":true,"service":"klipku-backend"}`.
8. Alamat itu yang dipasang di frontend KlipKu sebagai alamat backend.

Setiap kali kode di GitHub berubah, Render deploy ulang otomatis
(`autoDeploy: true` di `render.yaml`). File `render.yaml` juga bisa dipakai
lewat menu **New + → Blueprint** bila mau semua pengaturan otomatis.

## Batasan paket gratis Render

- **Tidur sesudah 15 menit tidak dipakai.** Permintaan pertama sesudah tidur
  butuh waktu bangun, bisa sekitar 1 menit. Frontend harus menampilkan
  status "server sedang bangun, tunggu" dan mengulang permintaan.
- **RAM 512 MB, CPU sangat kecil (0.1).** Karena itu satu unduhan saja yang
  berjalan pada satu waktu, maks 720p, maks 30 menit, maks 200 MB.
- **Bandwidth 5 GB/bulan.** Video diambil server lalu dikirim ke pengguna,
  jadi tiap video memakai bandwidth dua kali. Kalau pengguna sudah ramai,
  kuota ini cepat habis dan layanan berhenti sampai bulan berikutnya.
- **Disk tidak permanen.** File hasil hanya sementara dan hilang saat server
  restart, selain dihapus otomatis sesudah 30 menit.
- **YouTube bisa memblokir IP server** (pemeriksaan bot). Bila itu terjadi,
  API mengembalikan pesan error yang jujur dan pengguna diarahkan upload
  file langsung. Server ini tidak memakai cookies atau akun siapa pun untuk
  mengakali blokir.

## Keamanan

Server memakai **kunci rahasia** untuk menandatangani tautan unduhan
klip/file. Tautan unduhan dari API berisi token bertanda tangan
(HMAC-SHA256) yang kedaluwarsa bersama job-nya (30 menit); tanpa token
yang valid, endpoint file menolak dengan 403. Jadi orang lain yang
menebak alamat file tidak bisa mengunduh klip pengguna lain.

Cara memasang kunci di Render (wajib sebelum publik):

1. Kunci pemilik tersimpan di file `.env.local` di komputer/HP pemilik
   (baris `KLIPKU_SECRET=...`). File itu **jangan** diupload ke GitHub;
   sudah diblokir `.gitignore`.
2. Di Render, buka layanan `klipku-backend` → **Environment** →
   **Add Environment Variable**.
3. **Key**: `KLIPKU_SECRET`, **Value**: nilai dari `.env.local` pemilik.
4. Simpan, lalu **Manual Deploy → Deploy latest commit** supaya server
   membaca kunci itu.

Aturan kunci:

- **Jangan dibagikan** ke siapa pun dan **jangan ditulis di kode**,
  README, chat publik, atau repo GitHub.
- Bila kunci bocor, buat kunci baru, ganti di Render dan `.env.local`.
  Tautan unduhan lama otomatis tidak berlaku lagi.
- Bila `KLIPKU_SECRET` belum diset, server membuat kunci acak sementara
  saat start (tetap aman, tetapi tautan unduhan lama gugur setiap server
  restart) dan menulis peringatan di log.
- Aktifkan **2FA (autentikasi dua faktor)** di akun GitHub pemilik,
  supaya repo dan deploy tidak bisa diambil alih orang lain.

Pengaman lain yang sudah aktif: maks 5 job baru per jam per alamat IP,
isi permintaan JSON dibatasi kecil, header keamanan dasar
(`X-Content-Type-Options: nosniff`, `Cache-Control: no-store`), CORS
hanya GET/POST/OPTIONS, dan token unduhan tidak pernah ditulis ke log.

## Riset pemotong otomatis dari GitHub (jujur)

Pemilih momen KlipKu diriset dari alat clip open-source di GitHub,
terutama **Anil-matcha/AI-Youtube-Shorts-Generator** (lisensi MIT):
alternatif open-source Opus Clip dengan penilaian highlight oleh
LLM, transkripsi Whisper, dan crop vertikal otomatis.

Yang **tidak** dipakai KlipKu, karena tidak cocok dengan jalur
gratis (GitHub Pages + Render free 512 MB, tanpa GPU, tanpa API
key berbayar):

- Penilaian momen oleh LLM mereka: mode API memakai MuAPI berbayar,
  mode local tetap butuh kunci OpenAI/Gemini berbayar untuk ranking.
  KlipKu **tidak** memakai API mereka dan tidak butuh API key apa
  pun; ranking momennya aturan ringan orisinal di `app.py`.
- Transkripsi faster-whisper dan crop wajah OpenCV di server:
  terlalu berat untuk RAM gratis 512 MB dan CPU 0.1. KlipKu memakai
  caption YouTube yang sudah ada dan crop tengah ffmpeg; pelacak
  wajah hanya ada di alur upload file di browser pengguna.

Yang diambil hanya **pola umumnya**, diimplementasikan ulang secara
orisinal (bukan menyalin kode mereka): klip harus membuka dengan
hook di detik-detik pertama, tidak boleh memotong di tengah
kalimat, klip hasil tidak boleh saling tumpang tindih menumpuk,
dan tiap klip diberi skor plus alasan yang bisa dibaca pengguna.

Keterbatasan jujur: tanpa LLM, pemilih momen KlipKu membaca sinyal
kata (pertanyaan, angka, kata hook/emosi, kepadatan), bukan memahami
makna cerita sedalam LLM. Caption otomatis YouTube yang salah
dengar juga ikut memengaruhi pilihan momen dan subtitle.

## Peringatan hak cipta dan izin

Layanan ini hanya untuk video **milik pengguna sendiri** atau video yang
pengguna **punya izin** untuk memotong dan mempublikasikannya ulang.
Pengguna wajib mencentang pernyataan hak (`rights: true`) sebelum server
bekerja. Memotong dan mengunggah ulang karya orang lain tanpa izin bisa
melanggar hak cipta dan aturan YouTube, dan tanggung jawabnya ada pada
pengguna yang melakukannya.

## Jalankan lokal

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python app.py
# server jalan di http://localhost:8000
```

Butuh `ffmpeg` terpasang di sistem.

## Klip langsung dari link (tanpa unduh video penuh)

Alur utama sekarang: pengguna menempel link YouTube, server langsung
memotongnya jadi klip. Pengguna **tidak mengunduh video penuh ke HP**,
hanya menerima klip hasil.

| Metode | Alamat | Keterangan |
| --- | --- | --- |
| POST | `/api/youtube/clips` | Body `{"url":"...","rights":true,"clip_seconds":30,"max_clips":5,"format":"9:16"}` → `202 {"job_id":"...","status":"queued"}` |
| GET | `/api/clip-jobs/{job_id}` | Status `queued`, `analyzing`, `rendering`, `ready`, `error` + progres, teks tahap, dan daftar klip |
| GET | `/api/clip-jobs/{job_id}/clips/{index}/file` | MP4 klip hasil, mendukung Range |

Aturan: `clip_seconds` salah satu 15/30/45/60, `max_clips` 1–8,
`format` `9:16`, `16:9`, atau `1:1`. Aturan lama tetap berlaku
(link YouTube valid, `rights` wajib `true`, durasi maks 30 menit,
satu job berjalan pada satu waktu, file dihapus sesudah 30 menit).

Cara server bekerja:

1. Server membaca metadata dan **caption YouTube** (manual atau
   otomatis, Bahasa Indonesia dulu lalu Inggris) tanpa mengunduh
   video penuh. Momen terbaik dipilih dari isi omongan dengan aturan
   ringan KlipKu sendiri: hook kuat di 3 detik pertama diberi bobot
   terbesar, klip mulai dan berakhir di batas kalimat utuh (tidak
   memotong di tengah kalimat/kata), pertanyaan/angka/kata emosi,
   kepadatan bicara tanpa jeda panjang, penutup momen yang kuat,
   dan hasil klip disebar supaya tidak menumpuk di satu bagian
   video. Tiap klip membawa skor dan alasan pemilihannya.
2. Bila caption tidak tersedia, server mengunduh **audio saja**
   kualitas rendah dan memilih momen dari suara paling ramai.
   Klipnya **tanpa subtitle**, dan itu ditulis jujur di hasil.
   Server tidak mengarang teks omongan, dan tidak menjalankan
   Whisper (terlalu berat untuk RAM gratis 512 MB).
3. Untuk tiap momen, server mengunduh **hanya potongan itu**
   (maks 720p), memotongnya ke format pilihan, membakar subtitle
   dari caption (kata kunci kuning, zona aman), menambah watermark
   kecil "KlipKu" (versi Gratis), lalu menyajikan MP4-nya.
4. Tiap klip otomatis berisi **judul, caption, dan hashtag**
   (field `title`, `caption`, dan `hashtags`) yang diturunkan dari
   kalimat terkuat momen itu, mengikuti bahasa caption video,
   tanpa clickbait bohong. Bila caption tidak tersedia, judul dan
   caption dibuat jujur dari judul video asli + menit momennya.

Batasan tambahan jalur langsung ini:

- **Caption YouTube tidak selalu ada** dan caption otomatis bisa
  salah dengar. Subtitle klip mengikuti caption itu apa adanya.
- **Render di server gratis lambat** (CPU 0.1). Satu klip bisa
  butuh beberapa menit; frontend harus menampilkan status tahap
  dan progres dari API, bukan membiarkan pengguna menebak.
- Video yang sudah punya subtitle menempel dari aslinya akan
  menampilkan subtitle asli itu juga di klip hasil.
