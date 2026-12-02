# Bot Telegram PPOB (DigiFlazz) — v1.0.0

Bot Telegram yang HANYA menjual PPOB via DigiFlazz resmi: **Pulsa,
Paket Data, Token PLN**. Tanpa VPN, tanpa akun server, tanpa
panel pihak ketiga. Python stdlib saja (urllib, json, sqlite3,
subprocess) — tanpa dependensi pip.

> Bot ini disimpan dulu di GitHub dan TIDAK dipakai sekarang.
> Install hanya bila sudah siap dipakai (lihat "Cara pasang").

## Alur pembeli

1. `/ppob` (atau tombol ⚡ PPOB) → pilih kategori → operator → produk
   → ketik nomor tujuan.
2. Token PLN: bot mengecek nama pelanggan dulu (inquiry-pln, GRATIS,
   tidak memotong deposit) dan menampilkan nama + tarif + daya untuk
   dikonfirmasi pembeli ("Benar — Lanjut Bayar" / "Salah — Ketik Ulang").
3. Pilih cara bayar:
   - **Saldo bot** — top-up dulu (`/topup`), beli langsung diproses.
   - **QRIS** — pilih QRIS DANA atau QRIS ShopeePay, scan, kirim foto
     bukti. Bila nominal di struk terbaca cocok (OCR), tombol
     "Saya Sudah Bayar" muncul — ketuk, transaksi langsung diproses.
     Bila tidak terbaca, bukti diteruskan ke admin.
   - **Transfer manual** — transfer ke nomor DANA/bank admin (diatur
     lewat `/tambah_bayar`), kirim foto bukti seperti QRIS.
4. Setiap pembayaran punya **kode unik 2 digit (10–99)** — bayar
   tepat sesuai jumlah yang tampil. Satu struk hanya bisa dipakai
   sekali (dedup foto: file_unique_id + SHA-256).
5. Token/SN dikirim ke chat setelah transaksi berhasil.

## Pengaman uang

- Cek deposit DigiFlazz dulu sebelum kirim transaksi; deposit tidak
  cukup → transaksi tidak dikirim, uang kembali ke saldo bot.
- DigiFlazz **Gagal** → refund otomatis ke saldo bot pembeli.
- DigiFlazz **Pending** → dicek ulang berkala (tiap 60 detik, maks
  10 menit) dengan ref_id yang sama.
- Status **unknown** (timeout) → TANPA auto-refund; admin cek manual
  di dashboard DigiFlazz (menu Transaksi, cari ref_id). Jangan kirim
  transaksi baru untuk ref_id yang sama.
- `/cekstatus <ref_id>` — cek status order (kirim ulang transaksi
  dengan ref_id SAMA, maks 1 menit sekali per order).

## Perintah pembeli

| Perintah | Fungsi |
|---|---|
| `/start` | Menu utama |
| `/ppob` | Beli pulsa / paket data / token PLN |
| `/topup` | Isi saldo (10k/20k/50k/100k + nominal bebas) |
| `/saldo` | Cek saldo |
| `/pesanan` | Pesanan PPOB saya (dengan ref_id + SN) |
| `/cekstatus <ref_id>` | Cek status order |
| `/cekpln <meter>` | Cek nama pelanggan PLN (gratis) |
| `/hubungi` | Kirim pesan ke admin |
| `/batal` | Batalkan langkah yang sedang berjalan |
| `/bantuan` | Bantuan |

Saldo tidak kedaluwarsa dan tidak bisa ditarik/refund.

## Perintah admin

| Perintah | Fungsi |
|---|---|
| `/ppob_sync` | Sinkron katalog dari DigiFlazz |
| `/ppob_saldo` | Cek deposit DigiFlazz + penjualan hari ini |
| `/ppob_laporan` | Laporan penjualan PPOB |
| `/ppob_markup <persen>` | Ubah markup (default 5%, min Rp500) |
| `/harga_ppob <produk> <harga>` | Harga khusus per produk (override, tersimpan di DB) |
| `/harga_ppob <produk> reset` | Hapus harga khusus |
| `/harga_ppob` | Daftar semua harga khusus |
| `/bayar` | Daftar metode transfer manual |
| `/tambah_bayar <label> <nomor> <nama>` | Tambah metode transfer (id otomatis m1, m2, …) |
| `/hapus_bayar <id>` | Hapus/nonaktifkan metode transfer |
| `/users` | Siapa saja yang mengakses bot |
| `/transaksi` | Transaksi lunas + pemasukan (tanpa kode unik) |
| `/kasih_saldo <id> <jumlah>` | Beri saldo gratis (dicatat, bukan pemasukan) |
| `/pengumuman <teks>` | Simpan + siarkan pengumuman ke semua user |
| `/log [jumlah]` | Log aktivitas (20 default, maks 50) |
| `/set_log <chat_id>` | Atur grup/channel tujuan log (`hapus` = matikan) |

Harga jual = modal + max(modal × markup% / 100, markup_min).
Harga terkunci di order saat dibuat. Harga di bawah modal minta
konfirmasi tombol dulu (jual rugi).

## Cara pasang

Di VPS (Ubuntu 22.04/24.04 atau Debian 12), sebagai root:

```bash
cd /root
# (unduh / salin folder bot ini ke VPS dulu)
cd ppob-bot
bash install.sh
systemctl restart ppob-bot
```

`install.sh` akan:
- Menyalin `bot.py` + README ke `/opt/ppob-bot` (data di
  `/opt/ppob-bot/data/ppob.db`).
- Membuat `config.json` (mode 600) dari contoh bila belum ada;
  nilai lama dipertahankan saat install ulang.
- Meminta TOKEN bot Telegram (dari @BotFather) + ADMIN_CHAT_ID
  (angka, dari @userinfobot) — atau lewat env `PPOB_BOT_TOKEN` /
  `PPOB_ADMIN_ID`. Token diketik blind, tidak di-echo.
- Meminta Username + Production Key DigiFlazz (opsional, Enter =
  lewati) — atau lewat env `PPOB_DIGIFLAZZ_USER` /
  `PPOB_DIGIFLAZZ_KEY`.
- Menulis systemd unit `ppob-bot.service` dan menjalankannya.
- Mencoba memasang `tesseract-ocr` (best-effort) untuk verifikasi
  otomatis via OCR; tanpa tesseract, semua bukti bayar diteruskan
  ke admin (bot tetap jalan).

### File QR (WAJIB disalin manual)

Paket ini TIDAK berisi file QR. Salin sendiri ke `/opt/ppob-bot/`:

- `qr-dana.jpg` — QRIS DANA (dari DANA Bisnis)
- `qr-shopeepay.png` — QRIS ShopeePay

Bila file tidak ada, pilihan QR itu tidak tampil. Tanpa kedua file,
pembeli hanya bisa bayar pakai saldo atau transfer manual.

### DigiFlazz — yang wajib disiapkan

1. Akun Buyer DigiFlazz terverifikasi + deposit.
2. Dashboard DigiFlazz → Pengaturan Koneksi API → toggle
   **Production** (bukan Development) + verifikasi OTP + Simpan.
   Yang menentukan key adalah toggle ini: selama di Development,
   transaksi hanya sandbox dan tidak pernah masuk sistem DigiFlazz.
3. **Production Key** dimasukkan ke config (username + api_key).
   SATU Production Key untuk semua endpoint (cek-saldo, daftar-harga,
   inquiry-pln, transaksi). Development Key tidak dipakai lagi.
4. Whitelist IP VPS di dashboard DigiFlazz (rc 45 = IP belum whitelist).
5. Jalankan `/ppob_sync` di bot untuk mengisi katalog (katalog HANYA
   produk di price list buyer sendiri; tambah produk lewat Buyer Area
   → Produk → Prabayar → Tambah Produk, lalu `/ppob_sync` lagi).

### Cek setelah install

```bash
systemctl status ppob-bot
journalctl -u ppob-bot -n 50 --no-pager
```

Di Telegram: `/start` ke bot → beli produk tes murah lewat saldo
(dengan DigiFlazz deposit kecil) atau cukup `/ppob_saldo` untuk
memastikan koneksi DigiFlazz jalan.

## Konfigurasi (config.json)

| Kunci | Isi |
|---|---|
| `bot_token` | Token bot Telegram (dari @BotFather) |
| `admin_chat_id` | ID Telegram admin (angka) |
| `log_chat_id` | Grup/channel tujuan log (angka atau @username; null = mati) |
| `qr_path` | Lokasi qr-dana.jpg (default `/opt/ppob-bot/qr-dana.jpg`) |
| `qr_shopeepay_path` | Lokasi qr-shopeepay.png |
| `auto_verify` | true = OCR otomatis aktif (butuh tesseract) |
| `topup_amounts` | Nominal top-up preset (default 10k/20k/50k/100k) |
| `manual_payments` | List metode transfer {id, label, number, name, active} — diatur lewat `/tambah_bayar` |
| `digiflazz.username` | Username DigiFlazz |
| `digiflazz.api_key` | Production Key DigiFlazz |
| `digiflazz.dev_key` | Development Key (disimpan saja, tidak dipakai) |
| `digiflazz.enabled` | true = PPOB aktif |
| `digiflazz.markup_percent` | Markup % (default 5) |
| `digiflazz.markup_min` | Markup minimum Rupiah (default 500) |
| `digiflazz.check_interval` | Interval cek Pending, detik (default 60) |
| `digiflazz.check_max_age` | Jendela cek Pending, detik (default 600) |

## Batasan (v1.0.0)

- Prepaid saja: Pulsa, Paket Data, Token PLN. Produk pascabayar
  (PLN pascabayar, dll.) tidak dijual.
- Tanpa login myXL/operator, tanpa OTP operator, tanpa cek sisa
  kuota — DigiFlazz tidak punya API untuk itu, dan bot ini tidak
  login ke aplikasi operator mana pun.
- Refund otomatis hanya ke saldo bot. Refund tunai ke DANA/bank
  dilakukan manual oleh admin.
- Log aktivitas tidak pernah mencatat token, API key, password,
  SN/token PPOB, atau isi bukti bayar.
- Bot ini TIDAK menjual VPN dan tidak memanggil layanan lain —
  hanya DigiFlazz + Telegram.
