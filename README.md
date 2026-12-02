# ppob-standalone

Script PPOB (DigiFlazz) yang berdiri sendiri — terpisah dari bot jualan VPN.
Disimpan dulu, belum dipakai di mana pun.

## Isi

- [`bot/`](bot/) — Bot Telegram khusus PPOB (tanpa VPN). Pembeli pesan pulsa,
  paket data, dan token PLN lewat Telegram: bayar pakai saldo, QRIS
  (DANA/ShopeePay), atau transfer manual. Lihat [`bot/README.md`](bot/README.md).
- [`cli/`](cli/) — Script terminal PPOB untuk admin: cek saldo, lihat harga,
  beli, cek status, cek nama PLN, dan laporan. Lihat
  [`cli/README.md`](cli/README.md).

## Catatan

- Semua file memakai placeholder — **tidak ada token Telegram, kunci
  DigiFlazz, atau file QR asli** di repo ini. Isi kredensial sendiri di
  `config.json` (mode 600) di server masing-masing.
- Satu Production Key DigiFlazz untuk semua endpoint, harga jual = modal +
  markup `max(5%, Rp500)`.
- Python 3.10 (VPS), stdlib saja, tanpa dependensi pip.
