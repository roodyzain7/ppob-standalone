#!/usr/bin/env python3
"""ppob-cli.py — Script terminal PPOB (DigiFlazz) untuk admin.

Script TERPISAH dari bot jualan Telegram dan panel PPOB. Hanya untuk
admin (Saitama sendiri) di terminal — BUKAN untuk pembeli, BUKAN bot,
BUKAN server. Tidak diinstal di mana pun untuk saat ini; disimpan di
GitHub untuk dipakai nanti.

Perintah:
  init             Buat config.json contoh (placeholder, mode 600)
  saldo            Cek deposit DigiFlazz
  sync             Sinkron katalog dari daftar-harga ke SQLite lokal
  harga [cari]     Tampilkan katalog (SKU, nama, modal, jual, untung)
  beli <SKU> <nomor>   Beli 1 produk (konfirmasi YA dulu)
  status <ref_id> [SKU] [nomor]   Cek status transaksi (ref_id sama)
  cekpln <meter>   Cek nama pelanggan PLN (gratis, cache 5 menit)
  laporan [hari]   Ringkasan transaksi dari DB lokal

DigiFlazz: SATU Production Key untuk semua endpoint (toggle di
dashboard DigiFlazz HARUS di Production — kalau masih Development,
semua sign ditolak rc 41). Tanda tangan MD5:
  depo       md5(username + key + "depo")
  pricelist  md5(username + key + "pricelist")
  transaksi  md5(username + key + ref_id)
  inquiry    md5(username + key + customer_no)
Transaksi selalu "testing": false = UANG ASLI. Cek deposit dulu
sebelum beli. Pending -> cek ulang pakai `status`, BUKAN kirim
transaksi baru. Status unknown (timeout) -> JANGAN beli ulang;
cek manual di dashboard DigiFlazz.

Keamanan: API key TIDAK PERNAH tampil di output/log. config.json
mode 600. Nomor tujuan boleh tampil (itu input admin sendiri).

Python stdlib saja. Target Python 3.10 (VPS).
"""

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

VERSION = "1.0.0"
DIGIFLAZZ_BASE = "https://api.digiflazz.com/v1"
PLN_CACHE_TTL = 300          # 5 menit (rc 86 = limit cek PLN)
PRICE_LIST_MIN_INTERVAL = 300  # maks 1 panggilan daftar-harga / 5 menit
STATUS_MIN_INTERVAL = 60     # maks 1 cek status / menit per ref_id
DEFAULT_MARKUP_PERCENT = 5
DEFAULT_MARKUP_MIN = 500
DB_FILENAME = "ppob-cli.db"
CONFIG_FILENAME = "config.json"


def rp(n):
    """1234567 -> 'Rp1.234.567'."""
    try:
        v = int(n)
    except (TypeError, ValueError):
        v = 0
    return "Rp" + format(v, ",").replace(",", ".")


def mask_key(key):
    """Tampilkan hanya 4 karakter terakhir kunci (untuk diagnosa)."""
    k = str(key or "")
    if len(k) <= 4:
        return "****"
    return "****" + k[-4:]


def ppob_sell_price(modal, markup_percent, markup_min):
    """Harga jual = modal + max(modal * persen / 100, markup min)."""
    try:
        m = int(modal)
    except (TypeError, ValueError):
        m = 0
    try:
        pct = int(markup_percent)
    except (TypeError, ValueError):
        pct = 0
    try:
        mn = int(markup_min)
    except (TypeError, ValueError):
        mn = 0
    return m + max(m * pct // 100, mn)


def ppob_group(category):
    """'Pulsa' -> 'pulsa', 'Data' -> 'data', 'PLN' -> 'pln', lain None."""
    c = (category or "").strip().lower()
    if "pulsa" in c:
        return "pulsa"
    if "data" in c:
        return "data"
    if "pln" in c or "token" in c:
        return "pln"
    return None


def valid_ppob_target(group, target):
    """(ok, alasan) — pulsa/data: 08..., 10-13 digit; PLN: 11-12 digit."""
    t = (target or "").strip().replace(" ", "").replace("-", "")
    if group == "pln":
        if not t.isdigit():
            return False, "Nomor meter PLN hanya boleh angka."
        if not 11 <= len(t) <= 12:
            return False, "Nomor meter PLN 11-12 digit angka."
        return True, ""
    if not t.isdigit():
        return False, "Nomor HP hanya boleh angka (diawali 08)."
    if not t.startswith("08"):
        return False, "Nomor HP harus diawali 08."
    if not 10 <= len(t) <= 13:
        return False, "Nomor HP 10-13 digit."
    return True, ""


def new_ref_id():
    """ref_id unik per transaksi: PPOBCLI-YYYYMMDD-HHMMSS-acak."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return "PPOBCLI-" + stamp + "-" + secrets.token_hex(4)


class DigiflazzError(Exception):
    """Error DigiFlazz. kind: 'network' | 'api' | 'ip' | 'invalid'."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind
        self.message = message


class DigiflazzClient:
    """Client API DigiFlazz (JSON, sign MD5) — stdlib saja.

    Satu Production Key untuk SEMUA endpoint. Yang menentukan key
    adalah toggle Development/Production di dashboard DigiFlazz
    (Buyer Area -> Pengaturan Koneksi API), BUKAN endpoint.
    """

    def __init__(self, username, api_key, base_url=None, timeout=30):
        self.username = username or ""
        self.api_key = api_key or ""
        self.base_url = (base_url or DIGIFLAZZ_BASE).rstrip("/")
        self.timeout = timeout

    @staticmethod
    def _sign(*parts):
        return hashlib.md5("".join(parts).encode("utf-8")).hexdigest()

    def _post(self, path, payload):
        url = self.base_url + path
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read().decode("utf-8", "replace"))
            except Exception:
                body = {}
            msg = self._message_from_body(body) or ("HTTP " + str(e.code))
            rc = ""
            if isinstance(body, dict) and isinstance(body.get("data"), dict):
                rc = str(body["data"].get("rc") or "")
            raise DigiflazzError(self._classify_message(msg, rc), msg)
        except DigiflazzError:
            raise
        except Exception as e:
            raise DigiflazzError(
                "network", "Tidak bisa menghubungi DigiFlazz: " + str(e))

    @staticmethod
    def _message_from_body(body):
        if not isinstance(body, dict):
            return ""
        data = body.get("data")
        if isinstance(data, dict):
            return str(data.get("message") or "")
        if isinstance(body.get("message"), str):
            return body["message"]
        return ""

    @staticmethod
    def _classify_message(msg, rc=None):
        if str(rc or "") == "45":
            return "ip"
        m = (msg or "").lower()
        if "ip" in m and any(w in m for w in
                             ("whitelist", "terdaftar", "registered",
                              "not registered", "belum", "tidak dikenal",
                              "kenali", "dikenal", "tidak terdaftar")):
            return "ip"
        return "api"

    def cek_saldo(self):
        """Kembalikan deposit (int Rupiah). Raise DigiflazzError."""
        body = self._post("/cek-saldo", {
            "cmd": "deposit",
            "username": self.username,
            "sign": self._sign(self.username, self.api_key, "depo"),
        })
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and str(data.get("rc") or "") == "45":
            raise DigiflazzError(
                "ip",
                str(data.get("message") or "IP Anda tidak kami kenali"))
        if not isinstance(data, dict) or data.get("deposit") is None:
            msg = self._message_from_body(body)
            raise DigiflazzError(
                "api", msg or "Respons cek saldo DigiFlazz tidak dikenal.")
        try:
            return int(float(data["deposit"]))
        except (TypeError, ValueError):
            raise DigiflazzError(
                "api", "Respons cek saldo DigiFlazz tidak dikenal.")

    def daftar_harga(self, cmd="prepaid"):
        """Kembalikan list produk (dict mentah dari API)."""
        body = self._post("/price-list", {
            "cmd": cmd,
            "username": self.username,
            "sign": self._sign(self.username, self.api_key, "pricelist"),
        })
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and str(data.get("rc") or "") == "45":
            raise DigiflazzError(
                "ip",
                str(data.get("message") or "IP Anda tidak kami kenali"))
        if isinstance(data, dict) and str(data.get("rc") or "") == "83":
            raise DigiflazzError(
                "api",
                "Rate limit daftar harga (maks 1 panggilan per 5 menit)"
                " — tunggu lalu coba lagi.")
        if not isinstance(data, list):
            msg = self._message_from_body(body)
            raise DigiflazzError(
                "api",
                msg or "Respons daftar harga DigiFlazz tidak dikenal.")
        return data

    def transaksi(self, sku, customer_no, ref_id):
        """Kirim transaksi prepaid. Kembalikan dict data
        (status Sukses/Gagal/Pending, sn, price, ...).
        Raise DigiflazzError — kind 'network' berarti status TIDAK
        diketahui (jangan kirim transaksi baru; cek status dengan
        ref_id yang sama)."""
        payload = {
            "username": self.username,
            "buyer_sku_code": sku,
            "customer_no": customer_no,
            "ref_id": ref_id,
            "sign": self._sign(self.username, self.api_key, ref_id),
            "testing": False,
        }
        body = self._post("/transaction", payload)
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and str(data.get("rc") or "") == "45":
            raise DigiflazzError(
                "ip",
                str(data.get("message") or "IP Anda tidak kami kenali"))
        if not isinstance(data, dict) or not data.get("status"):
            msg = self._message_from_body(body)
            raise DigiflazzError(
                self._classify_message(msg),
                msg or "Respons transaksi DigiFlazz tidak dikenal.")
        return data

    def cek_status(self, sku, customer_no, ref_id):
        """Cek status = kirim ulang transaksi yang sama (ref_id sama).
        JANGAN dipakai untuk transaksi >90 hari (akan jadi
        transaksi baru)."""
        return self.transaksi(sku, customer_no, ref_id)

    def cek_pln(self, customer_no):
        """Cek nama pelanggan PLN (inquiry-pln). Inquiry SAJA — bukan
        pembelian: tidak ada token diterbitkan, tidak memotong
        deposit. Kembalikan dict {customer_name, tarif, daya,
        subscriber_id}. Raise DigiflazzError kind 'invalid' bila
        nomor meter tidak ditemukan (status Gagal / rc 02)."""
        customer_no = str(customer_no or "").strip()
        body = self._post("/inquiry-pln", {
            "username": self.username,
            "customer_no": customer_no,
            "sign": self._sign(self.username, self.api_key, customer_no),
        })
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, dict) and str(data.get("rc") or "") == "45":
            raise DigiflazzError(
                "ip",
                str(data.get("message") or "IP Anda tidak kami kenali"))
        if not isinstance(data, dict) or not data.get("status"):
            msg = self._message_from_body(body)
            raise DigiflazzError(
                self._classify_message(msg),
                msg or "Respons cek PLN DigiFlazz tidak dikenal.")
        rc = str(data.get("rc") or "")
        if rc == "86":
            raise DigiflazzError(
                "api",
                "Limit pengecekan nomor PLN dari DigiFlazz tercapai"
                " — coba lagi beberapa saat lagi.")
        status = str(data.get("status") or "").strip()
        if status == "Sukses" and rc == "00":
            name = str(data.get("name") or "").strip()
            meter_no = str(data.get("meter_no") or "").strip()
            cust_echo = str(data.get("customer_no") or "").strip()
            if not name:
                raise DigiflazzError(
                    "api", "Respons cek PLN DigiFlazz tidak dikenal.")
            if meter_no and meter_no != customer_no \
                    and cust_echo != customer_no:
                raise DigiflazzError(
                    "api", "Respons cek PLN DigiFlazz tidak dikenal.")
            seg = str(data.get("segment_power") or "").strip()
            if "/" in seg:
                tarif, daya = seg.split("/", 1)
            else:
                tarif, daya = seg, ""
            return {"customer_name": name,
                    "tarif": tarif.strip(),
                    "daya": daya.strip(),
                    "subscriber_id": cust_echo or meter_no}
        if status == "Gagal" or rc == "02":
            raise DigiflazzError(
                "invalid",
                str(data.get("message") or "")
                or "Nomor meter tidak ditemukan di PLN.")
        msg = self._message_from_body(body)
        raise DigiflazzError(
            self._classify_message(msg),
            msg or "Respons cek PLN DigiFlazz tidak dikenal.")


# ------------------------------------------------------------------ store
class Store:
    """SQLite lokal (ppob-cli.db): katalog + riwayat transaksi +
    cache cek PLN + meta. Terpisah dari DB bot jualan."""

    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS products("
            "buyer_sku_code TEXT PRIMARY KEY, product_name TEXT,"
            "category TEXT, brand TEXT, price INTEGER, active INTEGER,"
            "updated_at INTEGER);"
            "CREATE TABLE IF NOT EXISTS transactions("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "ref_id TEXT UNIQUE, sku TEXT, product_name TEXT,"
            "target TEXT, modal INTEGER, sell_price INTEGER,"
            "profit INTEGER, status TEXT, sn TEXT,"
            "digiflazz_message TEXT, created_at INTEGER,"
            "updated_at INTEGER);"
            "CREATE TABLE IF NOT EXISTS pln_cache("
            "meter TEXT PRIMARY KEY, name TEXT, tarif TEXT, daya TEXT,"
            "subscriber_id TEXT, checked_at INTEGER);"
            "CREATE TABLE IF NOT EXISTS meta("
            "key TEXT PRIMARY KEY, value TEXT);")
        self.db.commit()

    # -- meta --
    def meta_get(self, key):
        row = self.db.execute(
            "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def meta_set(self, key, value):
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)))
        self.db.commit()

    # -- products --
    def upsert_product(self, sku, name, category, brand, price, active):
        self.db.execute(
            "INSERT INTO products(buyer_sku_code, product_name, category,"
            " brand, price, active, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(buyer_sku_code) DO UPDATE SET"
            " product_name=excluded.product_name,"
            " category=excluded.category, brand=excluded.brand,"
            " price=excluded.price, active=excluded.active,"
            " updated_at=excluded.updated_at",
            (sku, name, category, brand, int(price), 1 if active else 0,
             int(time.time())))
        self.db.commit()

    def get_product(self, sku):
        row = self.db.execute(
            "SELECT * FROM products WHERE lower(buyer_sku_code)=lower(?)",
            (sku,)).fetchone()
        return dict(row) if row else None

    def find_products(self, query):
        """Cari produk: SKU persis dulu, lalu nama mengandung query."""
        q = (query or "").strip()
        exact = self.get_product(q)
        if exact:
            return [exact]
        like = "%" + q.lower() + "%"
        rows = self.db.execute(
            "SELECT * FROM products WHERE lower(product_name) LIKE ?"
            " ORDER BY product_name", (like,)).fetchall()
        return [dict(r) for r in rows]

    def list_products(self, active_only=True, search=""):
        sql = "SELECT * FROM products"
        conds = []
        params = []
        if active_only:
            conds.append("active=1")
        if search:
            conds.append("lower(product_name) LIKE ?")
            params.append("%" + search.lower() + "%")
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY category, brand, product_name"
        rows = self.db.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # -- transactions --
    def record_transaction(self, ref_id, sku, name, target, modal,
                           sell_price, status, sn="", message=""):
        now = int(time.time())
        profit = int(sell_price) - int(modal)
        self.db.execute(
            "INSERT INTO transactions(ref_id, sku, product_name, target,"
            " modal, sell_price, profit, status, sn, digiflazz_message,"
            " created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
            " ?, ?)",
            (ref_id, sku, name, target, int(modal), int(sell_price),
             profit, status, sn or "", message or "", now, now))
        self.db.commit()

    def get_transaction(self, ref_id):
        row = self.db.execute(
            "SELECT * FROM transactions WHERE ref_id=?",
            (ref_id,)).fetchone()
        return dict(row) if row else None

    def update_transaction(self, ref_id, status, sn="", message=""):
        self.db.execute(
            "UPDATE transactions SET status=?, sn=?, digiflazz_message=?,"
            " updated_at=? WHERE ref_id=?",
            (status, sn or "", message or "", int(time.time()), ref_id))
        self.db.commit()

    def transactions_since(self, days):
        since = int(time.time()) - int(days) * 86400
        rows = self.db.execute(
            "SELECT * FROM transactions WHERE created_at>=?"
            " ORDER BY created_at DESC", (since,)).fetchall()
        return [dict(r) for r in rows]

    # -- pln cache --
    def pln_get(self, meter):
        row = self.db.execute(
            "SELECT * FROM pln_cache WHERE meter=?", (meter,)).fetchone()
        if not row:
            return None
        d = dict(row)
        if int(time.time()) - int(d["checked_at"]) >= PLN_CACHE_TTL:
            return None
        return d

    def pln_put(self, meter, info):
        self.db.execute(
            "INSERT INTO pln_cache(meter, name, tarif, daya,"
            " subscriber_id, checked_at) VALUES(?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(meter) DO UPDATE SET name=excluded.name,"
            " tarif=excluded.tarif, daya=excluded.daya,"
            " subscriber_id=excluded.subscriber_id,"
            " checked_at=excluded.checked_at",
            (meter, info.get("customer_name", ""),
             info.get("tarif", ""), info.get("daya", ""),
             info.get("subscriber_id", ""), int(time.time())))
        self.db.commit()


# ------------------------------------------------------------------ config
def default_config_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        CONFIG_FILENAME)


def default_db_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        DB_FILENAME)


def load_config(path):
    """Kembalikan dict config. Raise SystemExit bila belum ada."""
    if not os.path.exists(path):
        print("Config tidak ditemukan: " + path)
        print("Jalankan dulu: ppob-cli.py init")
        print("Lalu isi username + Production Key DigiFlazz di config.json.")
        raise SystemExit(2)
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    try:
        mode = os.stat(path).st_mode & 0o777
    except OSError:
        mode = 0o600
    if mode != 0o600:
        print("PERINGATAN: config.json modenya "
              + oct(mode) + " — sebaiknya 600 (chmod 600 config.json).")
    dg = cfg.get("digiflazz") or {}
    if not str(dg.get("username") or "").strip() \
            or not str(dg.get("api_key") or "").strip():
        print("Config belum diisi: username / api_key DigiFlazz kosong.")
        print("Isi dulu di " + path + " (Production Key, bukan dev key).")
        raise SystemExit(2)
    if "ISI_" in str(dg.get("username")) \
            or "ISI_" in str(dg.get("api_key")):
        print("Config masih berisi placeholder — isi username + "
              "Production Key asli dulu.")
        raise SystemExit(2)
    cfg.setdefault("digiflazz", {}).setdefault(
        "markup_percent", DEFAULT_MARKUP_PERCENT)
    cfg["digiflazz"].setdefault("markup_min", DEFAULT_MARKUP_MIN)
    return cfg


def pln_lookup(client, store, meter):
    """(info, dari_cache) — cek PLN dengan cache 5 menit di DB lokal."""
    cached = store.pln_get(meter)
    if cached:
        info = {"customer_name": cached["name"],
                "tarif": cached["tarif"],
                "daya": cached["daya"],
                "subscriber_id": cached["subscriber_id"]}
        return info, True
    info = client.cek_pln(meter)
    store.pln_put(meter, info)
    return info, False


def digiflazz_hint(err):
    """Pesan tambahan sesuai jenis error DigiFlazz."""
    if err.kind == "ip":
        return ("IP mesin ini belum di-whitelist di DigiFlazz — tambahkan"
                " IP publik mesin ini di dashboard DigiFlazz"
                " (Buyer Area -> Pengaturan / API).")
    if err.kind == "network":
        return ("Periksa koneksi internet. Bila ini terjadi saat beli,"
                " status transaksi TIDAK diketahui — jangan beli ulang,"
                " cek dengan: ppob-cli.py status <ref_id>.")
    if "41" in (err.message or "") or "signature" in \
            (err.message or "").lower():
        return ("Kemungkinan sign salah — cek username + Production Key"
                " di config.json, dan pastikan toggle di dashboard"
                " DigiFlazz sudah di Production (bukan Development).")
    return ""


# ------------------------------------------------------------------ perintah
def cmd_init(args, cfg_path):
    if os.path.exists(cfg_path) and not args.force:
        print("config.json sudah ada: " + cfg_path)
        print("Pakai --force untuk menimpa (config lama hilang).")
        return 2
    example = {
        "digiflazz": {
            "username": "ISI_USERNAME_DIGIFLAZZ",
            "api_key": "ISI_PRODUCTION_KEY_DIGIFLAZZ",
            "markup_percent": DEFAULT_MARKUP_PERCENT,
            "markup_min": DEFAULT_MARKUP_MIN,
        }
    }
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(example, f, indent=2)
        f.write("\n")
    os.chmod(cfg_path, 0o600)
    print("Config contoh dibuat: " + cfg_path + " (mode 600).")
    print("Langkah berikut:")
    print("  1. Isi username + Production Key DigiFlazz di config.json.")
    print("     (Production Key — BUKAN Development Key.)")
    print("  2. Pastikan toggle di dashboard DigiFlazz sudah Production")
    print("     (Buyer Area -> Pengaturan Koneksi API).")
    print("  3. Whitelist IP publik mesin ini di dashboard DigiFlazz.")
    print("  4. Jalankan: ppob-cli.py saldo")
    return 0


def cmd_saldo(args, cfg, client, store):
    try:
        deposit = client.cek_saldo()
    except DigiflazzError as e:
        print("Gagal cek saldo: " + e.message)
        hint = digiflazz_hint(e)
        if hint:
            print(hint)
        return 1
    print("Deposit DigiFlazz: " + rp(deposit))
    return 0


def cmd_sync(args, cfg, client, store):
    last = store.meta_get("last_price_list_at")
    if last and not args.force:
        elapsed = int(time.time()) - int(last)
        if elapsed < PRICE_LIST_MIN_INTERVAL:
            wait = PRICE_LIST_MIN_INTERVAL - elapsed
            print("Daftar harga baru saja disinkron "
                  + str(elapsed) + " detik lalu.")
            print("DigiFlazz membatasi maks 1 panggilan per 5 menit —"
                  " tunggu " + str(wait) + " detik lagi"
                  " (atau pakai --force).")
            return 2
    try:
        items = client.daftar_harga("prepaid")
    except DigiflazzError as e:
        print("Gagal sync katalog: " + e.message)
        hint = digiflazz_hint(e)
        if hint:
            print(hint)
        return 1
    active = 0
    groups = {"pulsa": 0, "data": 0, "pln": 0}
    for it in items:
        sku = str(it.get("buyer_sku_code") or "").strip()
        if not sku:
            continue
        try:
            price = int(float(it.get("price")))
        except (TypeError, ValueError):
            continue
        is_active = bool(it.get("buyer_product_status")) and bool(
            it.get("seller_product_status"))
        store.upsert_product(
            sku, str(it.get("product_name") or sku),
            str(it.get("category") or ""), str(it.get("brand") or ""),
            price, is_active)
        if is_active:
            active += 1
            g = ppob_group(it.get("category"))
            if g in groups:
                groups[g] += 1
    store.meta_set("last_price_list_at", str(int(time.time())))
    print("Katalog diperbarui dari DigiFlazz.")
    print("Total produk: " + str(len(items))
          + " • Aktif dijual: " + str(active))
    print("Pulsa: " + str(groups["pulsa"])
          + " • Paket Data: " + str(groups["data"])
          + " • Token PLN: " + str(groups["pln"]))
    return 0


def cmd_harga(args, cfg, client, store):
    dg = cfg.get("digiflazz", {})
    pct = dg.get("markup_percent", DEFAULT_MARKUP_PERCENT)
    mn = dg.get("markup_min", DEFAULT_MARKUP_MIN)
    rows = store.list_products(active_only=not args.semua,
                               search=args.cari or "")
    if not rows:
        print("Katalog kosong — jalankan dulu: ppob-cli.py sync")
        return 2
    print("SKU        | Produk"
          "                                   | Modal     | Jual      | Untung")
    print("-" * 95)
    for r in rows:
        sell = ppob_sell_price(r["price"], pct, mn)
        name = str(r["product_name"])[:42]
        line = str(r["buyer_sku_code"])[:10].ljust(10) + " | " \
            + name.ljust(42) + " | " \
            + rp(r["price"]).rjust(9) + " | " \
            + rp(sell).rjust(9) + " | " \
            + rp(sell - int(r["price"])).rjust(9)
        print(line)
    print("-" * 95)
    print(str(len(rows)) + " produk"
          + (" (aktif saja — pakai --semua untuk semua)" if not args.semua
             else "")
          + ". Harga jual = modal + max(" + str(pct) + "%, "
          + rp(mn) + ").")
    return 0


def cmd_beli(args, cfg, client, store):
    dg = cfg.get("digiflazz", {})
    pct = dg.get("markup_percent", DEFAULT_MARKUP_PERCENT)
    mn = dg.get("markup_min", DEFAULT_MARKUP_MIN)
    matches = store.find_products(args.sku)
    if not matches:
        print("Produk tidak ditemukan: " + args.sku)
        print("Jalankan: ppob-cli.py sync — lalu cek SKU dengan"
              " ppob-cli.py harga <nama>.")
        return 2
    if len(matches) > 1:
        print("Ada " + str(len(matches))
              + " produk cocok — pakai SKU persisnya:")
        for m in matches[:10]:
            print("  " + str(m["buyer_sku_code"]) + " — "
                  + str(m["product_name"]))
        return 2
    prod = matches[0]
    sku = str(prod["buyer_sku_code"])
    group = ppob_group(prod.get("category"))
    ok, why = valid_ppob_target(group, args.nomor)
    if not ok:
        print("Nomor tujuan tidak valid: " + why)
        return 2
    target = args.nomor.strip().replace(" ", "").replace("-", "")
    pln_info = None
    if group == "pln":
        try:
            pln_info, _cached = pln_lookup(client, store, target)
        except DigiflazzError as e:
            print("Gagal cek nama PLN: " + e.message)
            hint = digiflazz_hint(e)
            if hint:
                print(hint)
            return 1
    try:
        deposit = client.cek_saldo()
    except DigiflazzError as e:
        print("Gagal cek deposit: " + e.message)
        hint = digiflazz_hint(e)
        if hint:
            print(hint)
        return 1
    modal = int(prod["price"])
    sell = ppob_sell_price(modal, pct, mn)
    print("Produk : " + str(prod["product_name"]) + " (" + sku + ")")
    print("Tujuan : " + target)
    if pln_info:
        line = "Pelanggan PLN: " + pln_info["customer_name"]
        if pln_info.get("tarif") or pln_info.get("daya"):
            line += " (" + pln_info.get("tarif", "") + "/"
            line += pln_info.get("daya", "") + ")"
        print(line)
    print("Modal  : " + rp(modal))
    print("Jual   : " + rp(sell) + "  (untung " + rp(sell - modal) + ")")
    print("Deposit: " + rp(deposit))
    if deposit < modal:
        print("DITOLAK: deposit kurang (butuh " + rp(modal)
              + ", deposit " + rp(deposit) + "). Isi deposit dulu.")
        return 2
    ans = input("Ketik YA untuk lanjut beli (kosongkan untuk batal): ")
    if ans.strip() != "YA":
        print("Dibatalkan — tidak ada transaksi dikirim.")
        return 0
    ref_id = new_ref_id()
    print("Mengirim transaksi... ref: " + ref_id)
    try:
        data = client.transaksi(sku, target, ref_id)
    except DigiflazzError as e:
        if e.kind == "network":
            store.record_transaction(
                ref_id, sku, str(prod["product_name"]), target,
                modal, sell, "unknown", "", e.message)
            print("STATUS TIDAK JELAS — transaksi mungkin sudah"
                  " terkirim tapi respons tidak sampai (timeout).")
            print("JANGAN beli ulang. Cek manual di dashboard"
                  " DigiFlazz (menu Transaksi, cari ref " + ref_id
                  + "), atau cek ulang dengan:")
            print("  ppob-cli.py status " + ref_id)
            return 1
        print("Gagal kirim transaksi: " + e.message)
        hint = digiflazz_hint(e)
        if hint:
            print(hint)
        return 1
    status = str(data.get("status") or "").strip()
    sn = str(data.get("sn") or "").strip()
    msg = str(data.get("message") or "")
    if status == "Sukses":
        store.record_transaction(
            ref_id, sku, str(prod["product_name"]), target,
            modal, sell, "sukses", sn, msg)
        print("SUKSES — " + msg)
        if sn:
            print("SN / Token: " + sn)
        print("Harga: " + rp(sell) + " (modal " + rp(modal)
              + ", untung " + rp(sell - modal) + ")")
        return 0
    if status == "Gagal":
        store.record_transaction(
            ref_id, sku, str(prod["product_name"]), target,
            modal, sell, "gagal", sn, msg)
        print("GAGAL — " + (msg or "DigiFlazz menolak transaksi."))
        print("Deposit tidak terpotong. Ref: " + ref_id)
        return 1
    # Pending (atau status lain yang belum final)
    store.record_transaction(
        ref_id, sku, str(prod["product_name"]), target,
        modal, sell, "pending", sn, msg)
    print("PENDING — " + (msg or "transaksi masih diproses DigiFlazz."))
    print("Jangan kirim transaksi baru. Cek status dengan:")
    print("  ppob-cli.py status " + ref_id)
    return 0


def cmd_status(args, cfg, client, store):
    ref_id = args.ref_id
    row = store.get_transaction(ref_id)
    sku = args.sku
    target = args.nomor
    if row:
        sku = str(row["sku"])
        target = str(row["target"])
        created = int(row["created_at"])
        age_days = (int(time.time()) - created) / 86400
        if age_days > 90:
            print("Transaksi ini sudah >90 hari — cek status ulang akan"
                  " dianggap transaksi BARU oleh DigiFlazz.")
            print("Cek manual di dashboard DigiFlazz saja.")
            return 2
    if not sku or not target:
        print("Transaksi tidak ada di DB lokal dan SKU/nomor tidak"
              " diberikan.")
        print("Pakai: ppob-cli.py status <ref_id> <SKU> <nomor>")
        return 2
    last_key = "last_status_" + ref_id
    last = store.meta_get(last_key)
    if last and not args.force:
        elapsed = int(time.time()) - int(last)
        if elapsed < STATUS_MIN_INTERVAL:
            wait = STATUS_MIN_INTERVAL - elapsed
            print("Cek status untuk ref ini baru saja dilakukan "
                  + str(elapsed) + " detik lalu.")
            print("Maks 1 cek per menit — tunggu " + str(wait)
                  + " detik lagi (atau pakai --force).")
            return 2
    try:
        data = client.cek_status(sku, target, ref_id)
    except DigiflazzError as e:
        if e.kind == "network":
            print("STATUS TIDAK JELAS — respons cek status tidak"
                  " sampai (timeout).")
            print("JANGAN beli ulang. Cek manual di dashboard"
                  " DigiFlazz (menu Transaksi, cari ref " + ref_id
                  + ").")
            return 1
        print("Gagal cek status: " + e.message)
        hint = digiflazz_hint(e)
        if hint:
            print(hint)
        return 1
    store.meta_set(last_key, str(int(time.time())))
    status = str(data.get("status") or "").strip()
    sn = str(data.get("sn") or "").strip()
    msg = str(data.get("message") or "")
    if row:
        mapped = {"Sukses": "sukses", "Gagal": "gagal",
                  "Pending": "pending"}.get(status, "pending")
        store.update_transaction(ref_id, mapped, sn, msg)
    if status == "Sukses":
        print("SUKSES — " + msg)
        if sn:
            print("SN / Token: " + sn)
        return 0
    if status == "Gagal":
        print("GAGAL — " + (msg or "transaksi gagal di DigiFlazz."))
        return 1
    print("PENDING — " + (msg or "transaksi masih diproses."))
    print("Cek lagi nanti: ppob-cli.py status " + ref_id)
    return 0


def cmd_cekpln(args, cfg, client, store):
    meter = args.meter.strip()
    ok, why = valid_ppob_target("pln", meter)
    if not ok:
        print("Nomor meter tidak valid: " + why)
        return 2
    try:
        info, cached = pln_lookup(client, store, meter)
    except DigiflazzError as e:
        print("Gagal cek PLN: " + e.message)
        hint = digiflazz_hint(e)
        if hint:
            print(hint)
        return 1
    print("Nama pelanggan : " + info["customer_name"])
    print("Nomor meter    : " + meter)
    if info.get("subscriber_id"):
        print("ID pelanggan   : " + info["subscriber_id"])
    if info.get("tarif") or info.get("daya"):
        print("Tarif / daya   : " + info.get("tarif", "") + " / "
              + info.get("daya", ""))
    if cached:
        print("(dari cache — cek gratis, tidak memotong deposit)")
    else:
        print("(cek gratis via inquiry-pln — tidak memotong deposit)")
    return 0


def cmd_laporan(args, cfg, client, store):
    days = args.hari
    rows = store.transactions_since(days)
    total = len(rows)
    sukses = [r for r in rows if r["status"] == "sukses"]
    gagal = [r for r in rows if r["status"] == "gagal"]
    pending = [r for r in rows if r["status"] == "pending"]
    unknown = [r for r in rows if r["status"] == "unknown"]
    modal = sum(int(r["modal"]) for r in sukses)
    omzet = sum(int(r["sell_price"]) for r in sukses)
    untung = sum(int(r["profit"]) for r in sukses)
    print("Laporan " + str(days) + " hari terakhir"
          + " (dari DB lokal " + DB_FILENAME + ")")
    print("Total transaksi : " + str(total))
    print("  Sukses  : " + str(len(sukses)))
    print("  Gagal   : " + str(len(gagal)))
    print("  Pending : " + str(len(pending)))
    print("  Unknown : " + str(len(unknown))
          + " (cek manual di dashboard DigiFlazz)")
    print("Total modal (sukses) : " + rp(modal))
    print("Total omzet (sukses) : " + rp(omzet))
    print("Total untung         : " + rp(untung))
    if rows:
        print("")
        print("Transaksi terakhir:")
        for r in rows[:10]:
            when = datetime.fromtimestamp(
                int(r["created_at"])).strftime("%d %b %H:%M")
            line = "  " + when + " | " + str(r["ref_id"]) + " | " \
                + str(r["product_name"])[:28] + " | " \
                + str(r["target"]) + " | " \
                + rp(r["sell_price"]) + " | " + str(r["status"])
            print(line)
    return 0


# ------------------------------------------------------------------ main
def build_parser():
    p = argparse.ArgumentParser(
        prog="ppob-cli.py",
        description="Script terminal PPOB (DigiFlazz) — admin saja.")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", help="Buat config.json contoh")
    pi.add_argument("--force", action="store_true",
                    help="Timpa config.json yang sudah ada")

    sub.add_parser("saldo", help="Cek deposit DigiFlazz")

    ps = sub.add_parser("sync", help="Sinkron katalog dari DigiFlazz")
    ps.add_argument("--force", action="store_true",
                    help="Abaikan jeda 5 menit antar sync")

    ph = sub.add_parser("harga", help="Tampilkan katalog lokal")
    ph.add_argument("cari", nargs="?", default="",
                    help="Filter nama produk (opsional)")
    ph.add_argument("--semua", action="store_true",
                    help="Tampilkan juga produk tidak aktif")

    pb = sub.add_parser("beli", help="Beli 1 produk ke nomor tujuan")
    pb.add_argument("sku", help="SKU produk (atau sebagian nama)")
    pb.add_argument("nomor", help="Nomor HP tujuan / meter PLN")

    pst = sub.add_parser("status", help="Cek status transaksi")
    pst.add_argument("ref_id", help="ref_id transaksi")
    pst.add_argument("sku", nargs="?", default="",
                     help="SKU (wajib bila transaksi tidak ada di DB)")
    pst.add_argument("nomor", nargs="?", default="",
                     help="Nomor tujuan (wajib bila tidak ada di DB)")
    pst.add_argument("--force", action="store_true",
                     help="Abaikan jeda 1 menit antar cek")

    pc = sub.add_parser("cekpln", help="Cek nama pelanggan PLN")
    pc.add_argument("meter", help="Nomor meter / ID pelanggan PLN")

    pl = sub.add_parser("laporan", help="Ringkasan transaksi lokal")
    pl.add_argument("hari", nargs="?", type=int, default=7,
                    help="Jumlah hari ke belakang (default 7)")
    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # Opsi global boleh di mana saja — saring dulu sebelum argparse.
    cfg_path = default_config_path()
    db_path = default_db_path()
    rest = []
    i = 0
    while i < len(argv):
        if argv[i] == "--config" and i + 1 < len(argv):
            cfg_path = argv[i + 1]
            i += 2
        elif argv[i].startswith("--config="):
            cfg_path = argv[i].split("=", 1)[1]
            i += 1
        elif argv[i] == "--db" and i + 1 < len(argv):
            db_path = argv[i + 1]
            i += 2
        elif argv[i].startswith("--db="):
            db_path = argv[i].split("=", 1)[1]
            i += 1
        else:
            rest.append(argv[i])
            i += 1
    parser = build_parser()
    args = parser.parse_args(rest)
    if args.cmd == "init":
        return cmd_init(args, cfg_path)
    try:
        cfg = load_config(cfg_path)
    except SystemExit as e:
        return int(e.code or 2)
    dg = cfg.get("digiflazz", {})
    client = DigiflazzClient(
        str(dg.get("username") or ""), str(dg.get("api_key") or ""))
    store = Store(db_path)
    try:
        if args.cmd == "saldo":
            return cmd_saldo(args, cfg, client, store)
        if args.cmd == "sync":
            return cmd_sync(args, cfg, client, store)
        if args.cmd == "harga":
            return cmd_harga(args, cfg, client, store)
        if args.cmd == "beli":
            return cmd_beli(args, cfg, client, store)
        if args.cmd == "status":
            return cmd_status(args, cfg, client, store)
        if args.cmd == "cekpln":
            return cmd_cekpln(args, cfg, client, store)
        if args.cmd == "laporan":
            return cmd_laporan(args, cfg, client, store)
    except KeyboardInterrupt:
        print("\nDibatalkan.")
        return 130
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
