#!/usr/bin/env bash
# install.sh — Instalasi Bot Telegram PPOB (DigiFlazz) v1.0.0
# Dijalankan di VPS (Ubuntu 22.04/24.04 atau Debian 12) sebagai root:
#   sudo bash install.sh
#
# Yang dilakukan (idempotent — aman dijalankan ulang):
#   1. Salin bot.py + README ke /opt/ppob-bot
#   2. Buat config.json dari config.example.json bila belum ada (mode 600);
#      bila sudah ada, nilai lama (token, admin, DigiFlazz) dipertahankan
#      dan kunci baru dari contoh digabungkan tanpa menimpa.
#   3. Minta TOKEN bot Telegram + ADMIN_CHAT_ID (atau dari env
#      PPOB_BOT_TOKEN / PPOB_ADMIN_ID), simpan HANYA di config.json
#      (opsional) Username + Production Key DigiFlazz untuk PPOB —
#      Enter = lewati, PPOB nonaktif sampai keduanya terisi (env
#      PPOB_DIGIFLAZZ_USER / PPOB_DIGIFLAZZ_KEY). Development Key
#      tidak lagi dipakai (satu Production Key untuk semua endpoint
#      setelah toggle dashboard ke Production) — bila config lama
#      masih punya dev_key, nilainya dipertahankan tapi tidak dipakai.
#   4. Tulis systemd unit ppob-bot.service, enable + restart
#   5. Coba pasang tesseract-ocr (best-effort) untuk verifikasi otomatis
#      via OCR; gagal pun tidak masalah — bot tetap jalan dan verifikasi
#      kembali manual ke admin.
#
# File QR (qr-dana.jpg / qr-shopeepay.png) TIDAK disertakan di paket
# ini — salin manual ke /opt/ppob-bot/ sebelum bot dipakai. Bila
# belum ada, pilihan QRIS tidak tampil dan pembeli hanya bisa bayar
# pakai saldo atau transfer manual.
# Token + Production Key TIDAK PERNAH ditulis ke file lain dan tidak
# di-echo ke layar.

set -euo pipefail

INSTALL_DIR="${PPOB_INSTALL_DIR:-/opt/ppob-bot}"
SYSTEMD_DIR="${PPOB_SYSTEMD_DIR:-/etc/systemd/system}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE="ppob-bot"

log()  { echo -e "\e[1;32m[+]\e[0m $*"; }
warn() { echo -e "\e[1;33m[!]\e[0m $*" >&2; }
die()  { echo -e "\e[1;31m[x]\e[0m $*" >&2; exit 1; }

[[ "$(id -u)" -eq 0 ]] || die "Jalankan sebagai root (sudo)."
[[ -f "$SRC_DIR/bot.py" ]] || die "bot.py tidak ditemukan di $SRC_DIR."
[[ -f "$SRC_DIR/config.example.json" ]] || die "config.example.json tidak ditemukan di $SRC_DIR."
command -v python3 >/dev/null 2>&1 || die "python3 tidak ditemukan."
python3 -m py_compile "$SRC_DIR/bot.py" || die "bot.py gagal py_compile."

# --- tesseract (OCR verifikasi otomatis, best-effort) -------------------
if [[ "${PPOB_SKIP_TESSERACT:-0}" != "1" ]]; then
    if command -v tesseract >/dev/null 2>&1; then
        log "tesseract sudah terpasang (verifikasi otomatis aktif)."
    elif command -v apt-get >/dev/null 2>&1; then
        log "Memasang tesseract-ocr (untuk verifikasi otomatis)..."
        if (apt-get update -qq >/dev/null 2>&1 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq tesseract-ocr >/dev/null 2>&1); then
            log "tesseract-ocr terpasang."
        else
            warn "tesseract-ocr gagal dipasang — bot tetap jalan, verifikasi kembali manual (pasang manual: apt install tesseract-ocr)."
        fi
    else
        warn "tesseract tidak ditemukan dan apt tidak tersedia — verifikasi otomatis nonaktif (pasang manual: apt install tesseract-ocr)."
    fi
fi

mkdir -p "$INSTALL_DIR/data" "$SYSTEMD_DIR"
cp "$SRC_DIR/bot.py" "$INSTALL_DIR/bot.py"
chmod 755 "$INSTALL_DIR/bot.py"
cp "$SRC_DIR/config.example.json" "$INSTALL_DIR/config.example.json"
[[ -f "$SRC_DIR/README.md" ]] && cp "$SRC_DIR/README.md" "$INSTALL_DIR/README.md"
[[ -f "$SRC_DIR/ppob-bot.service" ]] && cp "$SRC_DIR/ppob-bot.service" "$INSTALL_DIR/ppob-bot.service"

# --- file QR (TIDAK disertakan di paket — salin manual) ---------------
if [[ -f "$INSTALL_DIR/qr-dana.jpg" ]]; then
    log "QR DANA Bisnis sudah ada di $INSTALL_DIR/qr-dana.jpg."
else
    warn "qr-dana.jpg tidak ada — salin manual ke $INSTALL_DIR/qr-dana.jpg sebelum bot dipakai (pilihan QRIS DANA tidak tampil sampai file ada)."
fi
if [[ -f "$INSTALL_DIR/qr-shopeepay.png" ]]; then
    log "QRIS ShopeePay sudah ada di $INSTALL_DIR/qr-shopeepay.png."
else
    warn "qr-shopeepay.png tidak ada — pilihan QRIS ShopeePay tidak akan tampil sampai file disalin ke $INSTALL_DIR/qr-shopeepay.png (bot tetap jalan dengan QRIS DANA saja, bila file itu ada)."
fi

# --- config.json (jangan timpa nilai lama; gabungkan kunci baru) --------
if [[ ! -f "$INSTALL_DIR/config.json" ]]; then
    cp "$INSTALL_DIR/config.example.json" "$INSTALL_DIR/config.json"
    chmod 600 "$INSTALL_DIR/config.json"
    log "config.json dibuat dari contoh (mode 600)."
else
    chmod 600 "$INSTALL_DIR/config.json"
    log "config.json sudah ada — nilai lama dipertahankan."
    PPOB_MERGE_EXAMPLE="$INSTALL_DIR/config.example.json" python3 - \
        "$INSTALL_DIR/config.json" <<'PYEOF' || \
        warn "Gagal gabungkan kunci baru — config lama tetap dipakai."
import json, os, sys
p = sys.argv[1]
example = json.load(open(os.environ["PPOB_MERGE_EXAMPLE"]))
cfg = json.load(open(p))

def deep_merge(base, add):
    changed = []
    for k, v in add.items():
        if k not in base:
            base[k] = v
            changed.append(k)
        elif isinstance(base[k], dict) and isinstance(v, dict):
            changed += [f"{k}.{sub}" for sub in deep_merge(base[k], v)]
    return changed

changed = deep_merge(cfg, example)
if changed:
    json.dump(cfg, open(p, "w"), indent=2, ensure_ascii=False)
    print("[+] Kunci baru digabungkan ke config.json: " + ", ".join(changed))
PYEOF
fi

# --- minta token + admin id (env didahulukan, lalu prompt) --------------
TOKEN="${PPOB_BOT_TOKEN:-}"
ADMIN_ID="${PPOB_ADMIN_ID:-}"
if python3 -c "import json,sys; sys.exit(0 if json.load(open('$INSTALL_DIR/config.json')).get('bot_token') else 1)"; then
    need_token=0
else
    need_token=1
fi
if python3 -c "import json,sys; sys.exit(0 if json.load(open('$INSTALL_DIR/config.json')).get('admin_chat_id') else 1)"; then
    need_admin=0
else
    need_admin=1
fi

if [[ "$need_token" -eq 1 ]]; then
    if [[ -z "$TOKEN" ]]; then
        if [[ -t 0 ]]; then
            echo "Masukkan TOKEN bot Telegram (dari @BotFather, tidak ditampilkan saat diketik):"
            read -r -s -p "Token: " TOKEN; echo
        else
            warn "bot_token kosong dan tidak ada input interaktif — set env PPOB_BOT_TOKEN lalu jalankan ulang, atau isi manual di $INSTALL_DIR/config.json."
        fi
    fi
    if [[ -n "$TOKEN" ]]; then
        PPOB_TOKEN_SET="$TOKEN" python3 - "$INSTALL_DIR/config.json" <<'PYEOF'
import json, os, sys
p = sys.argv[1]
cfg = json.load(open(p))
cfg["bot_token"] = os.environ["PPOB_TOKEN_SET"]
json.dump(cfg, open(p, "w"), indent=2, ensure_ascii=False)
PYEOF
        chmod 600 "$INSTALL_DIR/config.json"
        unset TOKEN PPOB_TOKEN_SET
        log "Token bot disimpan ke config.json (mode 600)."
    fi
fi

if [[ "$need_admin" -eq 1 ]]; then
    if [[ -z "$ADMIN_ID" ]]; then
        if [[ -t 0 ]]; then
            read -r -p "ADMIN_CHAT_ID Telegram kamu (angka, dari @userinfobot): " ADMIN_ID || true
        else
            warn "admin_chat_id kosong dan tidak ada input interaktif — set env PPOB_ADMIN_ID atau isi manual di $INSTALL_DIR/config.json."
        fi
    fi
    if [[ -n "$ADMIN_ID" ]]; then
        if [[ "$ADMIN_ID" =~ ^[0-9]+$ ]]; then
            PPOB_ADMIN_SET="$ADMIN_ID" python3 - "$INSTALL_DIR/config.json" <<'PYEOF'
import json, os, sys
p = sys.argv[1]
cfg = json.load(open(p))
cfg["admin_chat_id"] = int(os.environ["PPOB_ADMIN_SET"])
json.dump(cfg, open(p, "w"), indent=2, ensure_ascii=False)
PYEOF
            chmod 600 "$INSTALL_DIR/config.json"
            log "admin_chat_id disimpan ke config.json."
        else
            warn "ADMIN_CHAT_ID harus angka — dilewati, isi manual di config.json."
        fi
    fi
fi
unset ADMIN_ID PPOB_ADMIN_SET 2>/dev/null || true

# --- DigiFlazz (PPOB) ---------------------------------------------------
# Username + Production Key DigiFlazz. SATU Production Key untuk
# SEMUA endpoint (cek-saldo, daftar-harga, inquiry-pln, transaksi)
# — yang menentukan key adalah toggle Development/Production di
# dashboard DigiFlazz (harus di Production). Kosong = PPOB nonaktif
# (bot tetap jalan, tombol PPOB memberi tahu pembeli).
DG_USER="${PPOB_DIGIFLAZZ_USER:-}"
DG_KEY="${PPOB_DIGIFLAZZ_KEY:-}"
DG_DEVKEY="${PPOB_DIGIFLAZZ_DEVKEY:-}"
dg_has() { python3 -c "import json,sys; d=json.load(open('$INSTALL_DIR/config.json')).get('digiflazz') or {}; sys.exit(0 if d.get('$1') else 1)" 2>/dev/null; }
need_dg_user=1; need_dg_key=1
dg_has username && need_dg_user=0
dg_has api_key && need_dg_key=0
if [[ "$need_dg_user" -eq 1 || "$need_dg_key" -eq 1 ]]; then
    if [[ -t 0 ]]; then
        echo "DigiFlazz (PPOB) — opsional, Enter untuk lewati (PPOB nonaktif sampai username + Production Key terisi):"
        if [[ "$need_dg_user" -eq 1 && -z "$DG_USER" ]]; then
            read -r -p "Username DigiFlazz: " DG_USER || true
        fi
        if [[ "$need_dg_user" -eq 0 || -n "$DG_USER" ]]; then
            if [[ "$need_dg_key" -eq 1 && -z "$DG_KEY" ]]; then
                read -r -s -p "Production Key DigiFlazz: " DG_KEY; echo
            fi
        fi
    fi
    PPOB_DG_USER="$DG_USER" PPOB_DG_KEY="$DG_KEY" PPOB_DG_DEVKEY="$DG_DEVKEY" python3 - "$INSTALL_DIR/config.json" <<'PYEOF' || \
        warn "Gagal menyimpan DigiFlazz — config lama tetap dipakai."
import json, os, sys
p = sys.argv[1]
cfg = json.load(open(p))
dg = cfg.setdefault("digiflazz", {})
if os.environ.get("PPOB_DG_USER"):
    dg["username"] = os.environ["PPOB_DG_USER"]
if os.environ.get("PPOB_DG_KEY"):
    dg["api_key"] = os.environ["PPOB_DG_KEY"]
if os.environ.get("PPOB_DG_DEVKEY"):
    dg["dev_key"] = os.environ["PPOB_DG_DEVKEY"]
if dg.get("username") and dg.get("api_key"):
    dg["enabled"] = True
    print("[+] DigiFlazz lengkap (username + Production Key) — PPOB aktif.")
else:
    missing = [k for k in ("username", "api_key") if not dg.get(k)]
    print("[!] DigiFlazz belum lengkap (kurang: " + ", ".join(missing) + ") — PPOB tetap nonaktif (isi yang kurang di config.json).")
json.dump(cfg, open(p, "w"), indent=2, ensure_ascii=False)
PYEOF
    chmod 600 "$INSTALL_DIR/config.json"
    unset DG_USER DG_KEY DG_DEVKEY PPOB_DG_USER PPOB_DG_KEY PPOB_DG_DEVKEY 2>/dev/null || true
fi

# --- systemd -----------------------------------------------------------
cat > "$SYSTEMD_DIR/$SERVICE.service" <<EOF
[Unit]
Description=Bot Telegram PPOB (DigiFlazz) v1.0.0
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$INSTALL_DIR
ExecStart=/usr/bin/python3 $INSTALL_DIR/bot.py $INSTALL_DIR/config.json
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

if [[ "${PPOB_SKIP_SYSTEMD:-0}" != "1" ]] && command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload
    systemctl enable --now "$SERVICE" 2>/dev/null || systemctl restart "$SERVICE" || true
    sleep 2
    if systemctl is-active --quiet "$SERVICE"; then
        log "Service $SERVICE AKTIF."
    else
        warn "Service $SERVICE belum aktif. Cek: journalctl -u $SERVICE -n 50 --no-pager"
        journalctl -u "$SERVICE" -n 20 --no-pager 2>/dev/null || true
    fi
else
    warn "systemctl dilewati (mode tes / tidak tersedia). Jalankan manual di VPS: systemctl daemon-reload && systemctl enable --now $SERVICE"
fi

echo
log "Selesai. File di $INSTALL_DIR, config di $INSTALL_DIR/config.json (mode 600)."
log "Perintah cek: systemctl status $SERVICE | journalctl -u $SERVICE -f"
