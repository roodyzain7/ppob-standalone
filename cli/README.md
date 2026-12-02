# ppob-cli — Script Terminal PPOB (DigiFlazz)

Script terminal PPOB yang berdiri sendiri, untuk **admin saja**
(Saitama). Bukan bot, bukan server, bukan untuk pembeli.
Terpisah dari bot jualan Telegram (`bot-jualan/`) dan panel PPOB
(`panel-ppob/`). Disimpan di GitHub untuk dipakai nanti — tidak
diinstal di mana pun untuk saat ini.

Python stdlib saja, tanpa dependensi. Target Python 3.10.

## Cara pakai

```bash
# 1. Buat config contoh (mode 600)
python3 ppob-cli.py init

# 2. Isi username + Production Key DigiFlazz di config.json
#    (BUKAN Development Key.)
nano config.json

# 3. Pastikan di dashboard DigiFlazz:
#    - Toggle Buyer Area -> Pengaturan Koneksi API sudah PRODUCTION
#    - IP publik mesin ini sudah di-whitelist
#    - Deposit sudah terisi

# 4. Cek deposit
python3 ppob-cli.py saldo

# 5. Sinkron katalog (maks 1x per 5 menit)
python3 ppob-cli.py sync

# 6. Lihat harga
python3 ppob-cli.py harga
python3 ppob-cli.py harga edukasi

# 7. Beli (minta konfirmasi YA dulu)
python3 ppob-cli.py beli EDU11 087725314243

# 8. Cek status transaksi
python3 ppob-cli.py status PPOBCLI-20261202-120000-a1b2c3d4

# 9. Cek nama pelanggan PLN (gratis, cache 5 menit)
python3 ppob-cli.py cekpln 24163335607

# 10. Laporan 7 hari terakhir
python3 ppob-cli.py laporan
python3 ppob-cli.py laporan 30
```

Opsi global (boleh di mana saja): `--config <file>`,
`--db <file>` — default `config.json` dan `ppob-cli.db` di folder
yang sama dengan script.

## Perintah

| Perintah | Fungsi |
|---|---|
| `init [--force]` | Buat `config.json` contoh (placeholder, mode 600) |
| `saldo` | Cek deposit DigiFlazz |
| `sync [--force]` | Ambil daftar harga, simpan katalog ke SQLite lokal |
| `harga [cari] [--semua]` | Katalog lokal: SKU, nama, modal, jual, untung |
| `beli <SKU> <nomor>` | Beli 1 produk (cek deposit dulu, konfirmasi YA) |
| `status <ref_id> [SKU] [nomor]` | Cek status (kirim ulang, ref_id sama, maks 1/menit) |
| `cekpln <meter>` | Nama pelanggan PLN via inquiry-pln (gratis) |
| `laporan [hari]` | Ringkasan transaksi lokal: sukses/gagal/pending, modal, untung |

## Harga jual

Harga jual = modal + `max(modal * markup_percent / 100, markup_min)`.
Default: 5% dengan minimum Rp500. Ubah di `config.json`
(`markup_percent`, `markup_min`). Harga dikunci saat transaksi
dibuat (tersimpan di DB lokal).

## Yang penting — baca dulu

- **Transaksi = uang asli.** `beli` selalu mengirim dengan
  `"testing": false`. Selalu cek deposit dulu (script melakukannya
  otomatis) dan baca ringkasan harga + untung sebelum ketik YA.
- **Pending bukan gagal.** Kalau hasil `beli` Pending, jangan kirim
  transaksi baru — cek dengan `ppob-cli.py status <ref_id>`.
- **Status tidak jelas (timeout).** Kalau respons tidak sampai,
  transaksi dicatat `unknown`. JANGAN beli ulang — cek manual di
  dashboard DigiFlazz (menu Transaksi, cari ref_id) atau
  `ppob-cli.py status <ref_id>`. Beli ulang bisa membuat produk
  terkirim dua kali.
- **Cek status = kirim ulang transaksi yang sama** (ref_id sama).
  Maks 1 kali per menit per ref_id. Jangan dipakai untuk transaksi
  yang sudah >90 hari (akan dianggap transaksi baru).
- **Katalog hanya produk di price list buyer sendiri.** Produk baru
  ditambahkan lewat Buyer Area DigiFlazz (Produk -> Prabayar ->
  Tambah Produk), lalu `sync` lagi.
- **API key tidak pernah tampil** di output/log manapun. `config.json`
  mode 600. Jangan pernah kirim `config.json` ke siapa pun.
- **Cek PLN gratis** (`inquiry-pln`) — tidak memotong deposit, tidak
  menerbitkan token. Hasil di-cache 5 menit (DigiFlazz membatasi
  jumlah pengecekan, rc 86).
- **rc yang mungkin muncul:** 41 = sign salah (cek username +
  Production Key + toggle Production di dashboard), 45 = IP belum
  whitelist, 83 = rate limit daftar harga (1x/5 menit), 86 = limit
  cek PLN, 02 = nomor meter tidak ditemukan.

## Data lokal

`ppob-cli.db` (SQLite, dibuat otomatis) berisi:

- `products` — katalog hasil `sync` (SKU, nama, kategori, merek,
  modal, aktif)
- `transactions` — riwayat beli (ref_id unik, SKU, tujuan, modal,
  jual, untung, status, SN/token, pesan DigiFlazz)
- `pln_cache` — cache cek nama PLN (5 menit)
- `meta` — penanda waktu sync/cek status (rate limit lokal)

DB ini terpisah dari DB bot jualan — jangan dicampur.
