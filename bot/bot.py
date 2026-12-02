#!/usr/bin/env python3
# bot.py — Bot Telegram PPOB (Pulsa, Paket Data, Token PLN) — DigiFlazz
# Versi: v1.0.0 (2 Des 2026) — bot PPOB standalone, TANPA VPN.
# Bot ini HANYA menjual PPOB via DigiFlazz resmi (prepaid):
#   Pulsa, Paket Data, Token PLN.
# Pembeli: /ppob (kategori -> operator -> produk -> ketik nomor ->
# bayar Saldo / QRIS / transfer manual) -> Token/SN dikirim ke chat.
# Bayar: saldo bot (/topup, /saldo) ATAU QRIS (DANA + ShopeePay,
# dua file QR) ATAU transfer manual (admin atur lewat /tambah_bayar).
# Bukti bayar foto -> OCR (tesseract) baca nominal -> cocok ->
# tombol "Saya Sudah Bayar" muncul -> produk langsung diproses;
# tidak cocok -> diteruskan ke admin untuk konfirmasi manual.
# Anti-fraud: dedup bukti foto (file_unique_id + SHA-256) + kode unik
# 2 digit (10-99) anti-tabrakan per pembayaran.
# Katalog disinkron dari DigiFlazz (/ppob_sync) ke tabel ppob_products;
# harga jual = modal + max(modal*markup%/100, markup_min) — default
# 5% / min Rp500 — terkunci di order saat dibuat. Harga khusus per
# produk (/harga_ppob): override di tabel ppob_price_overrides.
# Khusus Token PLN: setelah nomor meter diketik, bot mengecek nama
# pelanggan dulu (inquiry-pln, inquiry GRATIS — bukan pembelian,
# tidak memotong deposit) dan menampilkan nama + tarif + daya untuk
# dikonfirmasi pembeli. Perintah /cekpln <meter> mengecek nama meter
# kapan saja tanpa beli. /cekstatus <ref_id> mengecek status order
# (kirim ulang transaksi dengan ref_id SAMA, maks 1 menit sekali).
#
# DigiFlazz: SATU Production Key untuk semua endpoint (cek-saldo,
# daftar-harga, transaksi "testing": false, inquiry-pln). Yang
# menentukan key adalah toggle Development/Production di dashboard
# DigiFlazz (harus di Production), bukan endpointnya.
# Pengaman uang: cek deposit sebelum kirim transaksi; DigiFlazz
# Gagal -> refund otomatis ke saldo bot; Pending -> dicek ulang
# maks 10 menit dengan ref_id sama; status unknown -> TANPA
# auto-refund (admin cek manual di dashboard DigiFlazz).
#
# Hanya memakai Python stdlib (urllib, json, sqlite3, subprocess).
# Tanpa pip. Token bot + kredensial DigiFlazz TIDAK BOLEH ditulis di
# file ini — baca dari config.json (mode 600).
# Pembelian HANYA lewat DigiFlazz resmi — TIDAK ADA login myXL /
# operator, OTP, atau API operator tidak resmi di bot ini.

import functools
import hashlib
import html
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import string
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("ppob-bot")

TG_API = "https://api.telegram.org"

VERSION = "1.0.0"

# Nilai pay_method untuk bayar QRIS: "qris_dana" (QRIS DANA,
# qr-dana.jpg) dan "qris_shopeepay" (QRIS ShopeePay,
# qr-shopeepay.png). Nilai lama "qris" dari order sebelum v5.10.13
# bot lama tetap dikenali sebagai QRIS DANA (lihat _qris_label /
# _pay_method_text).
QRIS_DANA = "qris_dana"
QRIS_SHOPEEPAY = "qris_shopeepay"

# Batas baris tabel activity_log: hanya 10000 kejadian terbaru yang
# disimpan — baris lebih lama dihapus tiap penyisipan supaya ukuran
# tabel tidak membengkak.
ACTIVITY_LOG_LIMIT = 10000

STATUS_LABEL = {
    "pending_payment": "Menunggu pembayaran",
    "awaiting_proof": "Menunggu bukti bayar",
    "pending_confirm": "Menunggu konfirmasi admin",
    "confirmed": "Selesai",
    "rejected": "Ditolak",
    "cancelled": "Dibatalkan",
    "processing": "Sedang diproses",
    "failed": "Gagal",
    "refunded": "Gagal — uang dikembalikan",
    "unknown": "Menunggu konfirmasi admin",
}


def rp(n):
    """Format Rupiah: 10000 -> Rp10.000"""
    return "Rp" + f"{int(n):,}".replace(",", ".")


def now_ms():
    return int(time.time() * 1000)


def fmt_wib(ms):
    """Epoch ms -> '29 Nov 2026 10:35' (WIB, UTC+7, tanpa DST)."""
    try:
        return time.strftime("%d %b %Y %H:%M",
                             time.gmtime(int(ms) / 1000 + 7 * 3600))
    except (TypeError, ValueError):
        return "-"


def esc(s):
    return html.escape(str(s or ""), quote=False)


# ---------------------------------------------------------------- database
def _locked(fn):
    """Serialisasi akses Store: koneksi sqlite3 dipakai bersama oleh
    thread polling bot (dan pemanggil lain) — tanpa kunci, execute/commit
    yang berbarengan bisa merusak rowcount/transaksi."""
    @functools.wraps(fn)
    def wrap(self, *a, **kw):
        with self.lock:
            return fn(self, *a, **kw)
    return wrap


class Store:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_state(
                chat_id INTEGER PRIMARY KEY,
                state TEXT NOT NULL,
                order_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS meta(
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS balances(
                chat_id INTEGER PRIMARY KEY,
                balance INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS topups(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                buyer_chat_id INTEGER NOT NULL,
                buyer_username TEXT,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                pay_method TEXT,
                pay_code INTEGER,
                expected_amount INTEGER,
                proof_file_id TEXT,
                ocr_verified INTEGER DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS proof_hashes(
                fingerprint TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                ref_id INTEGER NOT NULL,
                buyer_chat_id INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS users(
                chat_id INTEGER PRIMARY KEY,
                username TEXT,
                first_seen INTEGER NOT NULL,
                last_seen INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS balance_grants(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                username TEXT,
                amount INTEGER NOT NULL,
                granted_by INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ppob_products(
                buyer_sku_code TEXT PRIMARY KEY,
                product_name TEXT NOT NULL,
                category TEXT NOT NULL,
                brand TEXT NOT NULL,
                price INTEGER NOT NULL,
                status TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ppob_price_overrides(
                buyer_sku_code TEXT PRIMARY KEY,
                custom_price INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ppob_orders(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                buyer_chat_id INTEGER NOT NULL,
                buyer_username TEXT,
                sku TEXT NOT NULL,
                product_name TEXT NOT NULL,
                category TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',
                modal_price INTEGER NOT NULL,
                sell_price INTEGER NOT NULL,
                pay_method TEXT,
                pay_code INTEGER,
                expected_amount INTEGER,
                ref_id TEXT NOT NULL,
                status TEXT NOT NULL,
                sn TEXT,
                digiflazz_message TEXT,
                proof_file_id TEXT,
                ocr_verified INTEGER DEFAULT 0,
                stale_notified INTEGER DEFAULT 0,
                customer_name TEXT,
                last_check_at INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS announcements(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS activity_log(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            """
        )
        self.db.commit()

    # -- kode unik anti-tabrakan --------------------------------------
    @_locked
    def pay_code_in_use(self, base_amount, code):
        """True bila ada top-up / order PPOB yang MASIH pending
        (pending_payment, awaiting_proof, pending_confirm) dengan
        nominal dasar dan kode yang sama. Yang sudah
        confirmed/rejected/cancelled boleh memakai kode yang sama
        lagi, jadi tidak dicek."""
        pending = ("pending_payment", "awaiting_proof", "pending_confirm")
        ph = ",".join("?" * len(pending))
        row = self.db.execute(
            "SELECT 1 FROM topups WHERE amount=? AND pay_code=?"
            f" AND status IN ({ph}) LIMIT 1",
            (base_amount, code, *pending)).fetchone()
        if row:
            return True
        row = self.db.execute(
            "SELECT 1 FROM ppob_orders WHERE sell_price=? AND pay_code=?"
            f" AND status IN ({ph}) LIMIT 1",
            (base_amount, code, *pending)).fetchone()
        return bool(row)

    # -- saldo ----------------------------------------------------------
    @_locked
    def get_balance(self, chat_id):
        row = self.db.execute(
            "SELECT balance FROM balances WHERE chat_id=?",
            (chat_id,)).fetchone()
        return int(row["balance"]) if row else 0

    @_locked
    def add_balance(self, chat_id, amount):
        self.db.execute(
            "INSERT INTO balances (chat_id, balance, updated_at)"
            " VALUES (?,?,?) ON CONFLICT(chat_id) DO UPDATE SET"
            " balance=balances.balance+excluded.balance,"
            " updated_at=excluded.updated_at",
            (chat_id, amount, now_ms()))
        self.db.commit()

    @_locked
    def deduct_balance(self, chat_id, amount):
        """Kurangi saldo secara atomik bila cukup; True bila berhasil."""
        cur = self.db.execute(
            "UPDATE balances SET balance=balance-?, updated_at=?"
            " WHERE chat_id=? AND balance>=?",
            (amount, now_ms(), chat_id, amount))
        self.db.commit()
        return cur.rowcount == 1

    @_locked
    def record_grant(self, chat_id, username, amount, granted_by):
        """Catat pemberian saldo gratis oleh admin (audit; BUKAN top-up
        — tidak masuk /transaksi)."""
        cur = self.db.execute(
            "INSERT INTO balance_grants (chat_id, username, amount,"
            " granted_by, created_at) VALUES (?,?,?,?,?)",
            (chat_id, username, amount, granted_by, now_ms()))
        self.db.commit()
        return cur.lastrowid

    # -- top-up ---------------------------------------------------------
    @_locked
    def create_topup(self, chat_id, username, amount, pay_code=None,
                     expected_amount=None, pay_method=None):
        cur = self.db.execute(
            "INSERT INTO topups (buyer_chat_id, buyer_username, amount,"
            " status, created_at, updated_at, pay_code, expected_amount,"
            " pay_method)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (chat_id, username, amount, "pending_payment",
             now_ms(), now_ms(), pay_code, expected_amount, pay_method))
        self.db.commit()
        return cur.lastrowid

    @_locked
    def get_topup(self, topup_id):
        row = self.db.execute(
            "SELECT * FROM topups WHERE id=?", (topup_id,)).fetchone()
        return dict(row) if row else None

    @_locked
    def set_topup_status(self, topup_id, status, **kw):
        sets = ["status=?", "updated_at=?"]
        vals = [status, now_ms()]
        for k, v in kw.items():
            sets.append(f"{k}=?")
            vals.append(v)
        vals.append(topup_id)
        self.db.execute(
            f"UPDATE topups SET {', '.join(sets)} WHERE id=?", vals)
        self.db.commit()

    @_locked
    def list_topups(self, status=None, limit=10):
        q = "SELECT * FROM topups"
        vals = []
        if status:
            q += " WHERE status IN (%s)" % ",".join("?" * len(status))
            vals.extend(status)
        q += " ORDER BY id DESC LIMIT ?"
        vals.append(limit)
        return [dict(r) for r in self.db.execute(q, vals).fetchall()]

    # -- pantauan admin: siapa yang mengakses bot ----------------------
    @_locked
    def record_user(self, chat_id, username):
        """Catat setiap update masuk: upsert ringan. Username kosong
        tidak menimpa username lama."""
        if not chat_id:
            return
        uname = (username or "").strip().lstrip("@") or None
        now = now_ms()
        row = self.db.execute(
            "SELECT username FROM users WHERE chat_id=?",
            (chat_id,)).fetchone()
        if row is None:
            self.db.execute(
                "INSERT INTO users (chat_id, username, first_seen,"
                " last_seen) VALUES (?,?,?,?)",
                (chat_id, uname, now, now))
        else:
            self.db.execute(
                "UPDATE users SET username=?, last_seen=? WHERE chat_id=?",
                (uname if uname else row["username"], now, chat_id))
        self.db.commit()

    @_locked
    def get_user(self, chat_id):
        row = self.db.execute(
            "SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()
        return dict(row) if row else None

    @_locked
    def list_users(self, limit=20):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM users ORDER BY last_seen DESC, chat_id DESC"
            " LIMIT ?", (limit,)).fetchall()]

    @_locked
    def count_users(self):
        return self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    @_locked
    def list_all_user_ids(self):
        return [r["chat_id"] for r in self.db.execute(
            "SELECT chat_id FROM users").fetchall()]

    # -- pengumuman -----------------------------------------------------
    @_locked
    def add_announcement(self, text):
        """Simpan pengumuman baru, kembalikan id-nya."""
        cur = self.db.execute(
            "INSERT INTO announcements (text, created_at) VALUES (?,?)",
            (text, now_ms()))
        self.db.commit()
        return cur.lastrowid

    @_locked
    def list_announcements(self, limit=5):
        """Pengumuman terbaru dulu (maks limit)."""
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM announcements ORDER BY id DESC"
            " LIMIT ?", (limit,)).fetchall()]

    @_locked
    def delete_announcements(self):
        self.db.execute("DELETE FROM announcements")
        self.db.commit()

    # -- log aktivitas --------------------------------------------------
    @_locked
    def add_activity_log(self, event_type, text):
        """Simpan satu kejadian ke activity_log, kembalikan id-nya.
        Tabel berbatas otomatis: hanya ACTIVITY_LOG_LIMIT baris
        terbaru yang disimpan — baris lebih lama dihapus tiap
        penyisipan supaya ukuran tabel tidak membengkak."""
        cur = self.db.execute(
            "INSERT INTO activity_log (event_type, text, created_at)"
            " VALUES (?,?,?)",
            (event_type, text, now_ms()))
        n = self.db.execute(
            "SELECT COUNT(*) FROM activity_log").fetchone()[0]
        if n > ACTIVITY_LOG_LIMIT:
            self.db.execute(
                "DELETE FROM activity_log WHERE id NOT IN "
                "(SELECT id FROM activity_log ORDER BY id DESC LIMIT ?)",
                (ACTIVITY_LOG_LIMIT,))
        self.db.commit()
        return cur.lastrowid

    @_locked
    def list_activity_log(self, limit=20):
        """Kejadian terbaru dulu (maks limit)."""
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM activity_log ORDER BY id DESC"
            " LIMIT ?", (limit,)).fetchall()]

    # -- katalog PPOB ---------------------------------------------------
    @_locked
    def upsert_ppob_product(self, sku, name, category, brand, price,
                            active):
        self.db.execute(
            "INSERT INTO ppob_products (buyer_sku_code, product_name,"
            " category, brand, price, status, updated_at)"
            " VALUES (?,?,?,?,?,?,?) ON CONFLICT(buyer_sku_code) DO UPDATE"
            " SET product_name=excluded.product_name,"
            " category=excluded.category, brand=excluded.brand,"
            " price=excluded.price, status=excluded.status,"
            " updated_at=excluded.updated_at",
            (sku, name, category, brand, int(price),
             "active" if active else "inactive", now_ms()))
        self.db.commit()

    @_locked
    def get_ppob_product(self, sku):
        row = self.db.execute(
            "SELECT * FROM ppob_products WHERE buyer_sku_code=?",
            (sku,)).fetchone()
        return dict(row) if row else None

    @_locked
    def list_ppob_brands(self, group):
        """Brand yang punya produk aktif di grup kategori ini."""
        rows = self.db.execute(
            "SELECT brand, category FROM ppob_products"
            " WHERE status='active'").fetchall()
        return sorted({r["brand"] for r in rows
                       if ppob_group(r["category"]) == group
                       and (r["brand"] or "").strip()})

    @_locked
    def list_ppob_products(self, group, brand, page=0, per_page=8):
        """(items halaman ini, total) — produk aktif grup+brand ini,
        termurah dulu."""
        rows = self.db.execute(
            "SELECT * FROM ppob_products WHERE status='active'"
            " ORDER BY price ASC, product_name ASC").fetchall()
        items = [dict(r) for r in rows
                 if ppob_group(r["category"]) == group
                 and r["brand"] == brand]
        total = len(items)
        return items[page * per_page:(page + 1) * per_page], total

    # -- harga khusus per produk PPOB (/harga_ppob) ---------------------
    @_locked
    def set_ppob_price_override(self, sku, price):
        self.db.execute(
            "INSERT INTO ppob_price_overrides (buyer_sku_code,"
            " custom_price, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(buyer_sku_code) DO UPDATE SET"
            " custom_price=excluded.custom_price,"
            " updated_at=excluded.updated_at",
            (sku, int(price), now_ms()))
        self.db.commit()

    @_locked
    def delete_ppob_price_override(self, sku):
        cur = self.db.execute(
            "DELETE FROM ppob_price_overrides"
            " WHERE buyer_sku_code=?", (sku,))
        self.db.commit()
        return cur.rowcount > 0

    @_locked
    def get_ppob_price_override(self, sku):
        row = self.db.execute(
            "SELECT custom_price FROM ppob_price_overrides"
            " WHERE buyer_sku_code=?", (sku,)).fetchone()
        return int(row["custom_price"]) if row else None

    @_locked
    def list_ppob_price_overrides(self):
        """Override + info produk (nama, modal). Produk yang sudah
        tidak ada di katalog tetap tampil (nama kosong)."""
        rows = self.db.execute(
            "SELECT o.buyer_sku_code, o.custom_price,"
            " p.product_name, p.price AS modal_price, p.status"
            " FROM ppob_price_overrides o LEFT JOIN ppob_products p"
            " ON p.buyer_sku_code=o.buyer_sku_code"
            " ORDER BY p.product_name ASC, o.buyer_sku_code ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    @_locked
    def find_ppob_products(self, query):
        """Cari produk PPOB: SKU persis (case-insensitive) dulu;
        bila tidak ada, substring nama (case-insensitive)."""
        q = (query or "").strip()
        if not q:
            return []
        row = self.db.execute(
            "SELECT * FROM ppob_products"
            " WHERE lower(buyer_sku_code)=?", (q.lower(),)).fetchone()
        if row:
            return [dict(row)]
        like = "%" + q.lower() + "%"
        rows = self.db.execute(
            "SELECT * FROM ppob_products"
            " WHERE lower(product_name) LIKE ?"
            " ORDER BY price ASC, product_name ASC",
            (like,)).fetchall()
        return [dict(r) for r in rows]

    @_locked
    def count_ppob_by_group(self):
        out = {"pulsa": 0, "data": 0, "pln": 0, "lain": 0}
        for r in self.db.execute(
                "SELECT category FROM ppob_products"
                " WHERE status='active'").fetchall():
            g = ppob_group(r["category"]) or "lain"
            out[g] = out.get(g, 0) + 1
        return out

    # -- order PPOB -----------------------------------------------------
    @_locked
    def create_ppob_order(self, chat_id, username, product, target,
                          sell_price, pay_code=None,
                          expected_amount=None):
        cur = self.db.execute(
            "INSERT INTO ppob_orders (buyer_chat_id, buyer_username, sku,"
            " product_name, category, target, modal_price, sell_price,"
            " pay_method, pay_code, expected_amount, ref_id, status,"
            " created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (chat_id, username, product["buyer_sku_code"],
             product["product_name"], product["category"], target,
             product["price"], sell_price, None, pay_code,
             expected_amount, "PPOB-pending", "pending_payment",
             now_ms(), now_ms()))
        self.db.commit()
        return cur.lastrowid

    @_locked
    def get_ppob_order(self, pid):
        row = self.db.execute(
            "SELECT * FROM ppob_orders WHERE id=?", (pid,)).fetchone()
        return dict(row) if row else None

    @_locked
    def get_ppob_order_by_ref(self, ref_id):
        row = self.db.execute(
            "SELECT * FROM ppob_orders WHERE ref_id=?",
            (ref_id,)).fetchone()
        return dict(row) if row else None

    @_locked
    def set_ppob_status(self, pid, status, **kw):
        sets = ["status=?", "updated_at=?"]
        vals = [status, now_ms()]
        for k, v in kw.items():
            sets.append(f"{k}=?")
            vals.append(v)
        vals.append(pid)
        self.db.execute(
            f"UPDATE ppob_orders SET {', '.join(sets)} WHERE id=?", vals)
        self.db.commit()

    @_locked
    def list_ppob_orders(self, status=None, buyer=None, limit=10):
        q = "SELECT * FROM ppob_orders"
        conds, vals = [], []
        if status:
            conds.append("status IN (%s)" % ",".join("?" * len(status)))
            vals.extend(status)
        if buyer is not None:
            conds.append("buyer_chat_id=?")
            vals.append(buyer)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY id DESC LIMIT ?"
        vals.append(limit)
        return [dict(r) for r in self.db.execute(q, vals).fetchall()]

    @_locked
    def ppob_confirmed_revenue(self):
        row = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(sell_price),0),"
            " COALESCE(SUM(modal_price),0) FROM ppob_orders"
            " WHERE status='confirmed'").fetchone()
        return {"count": row[0], "sell_sum": row[1], "modal_sum": row[2]}

    @_locked
    def ppob_report(self):
        conf = self.ppob_confirmed_revenue()
        row = self.db.execute(
            "SELECT COUNT(*) FROM ppob_orders"
            " WHERE status IN ('failed','refunded')").fetchone()
        proc = self.db.execute(
            "SELECT COUNT(*) FROM ppob_orders"
            " WHERE status IN ('processing','unknown')").fetchone()
        return {"confirmed": conf["count"], "sell_sum": conf["sell_sum"],
                "modal_sum": conf["modal_sum"],
                "profit": conf["sell_sum"] - conf["modal_sum"],
                "failed": row[0], "pending": proc[0]}

    @_locked
    def ppob_today_summary(self):
        """Penjualan PPOB confirmed sejak 00:00 WIB hari ini."""
        now_s = time.time() + 7 * 3600
        day_start = int(now_s // 86400) * 86400 - 7 * 3600
        row = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(sell_price),0),"
            " COALESCE(SUM(modal_price),0) FROM ppob_orders"
            " WHERE status='confirmed' AND created_at >= ?",
            (day_start * 1000,)).fetchone()
        return {"count": row[0], "sell_sum": row[1],
                "modal_sum": row[2], "profit": row[1] - row[2]}

    @_locked
    def ppob_pending_for_check(self, cutoff_ms):
        """Order PPOB processing/unknown yang masih dalam jendela
        pengecekan (dibuat setelah cutoff) dan belum ditandai basi."""
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM ppob_orders WHERE status IN ('processing',"
            "'unknown') AND created_at >= ? AND stale_notified=0"
            " ORDER BY created_at ASC", (cutoff_ms,)).fetchall()]

    @_locked
    def ppob_stale_orders(self, cutoff_ms):
        """Order PPOB processing/unknown yang sudah lewat jendela
        pengecekan dan belum diberitahu sekali pun."""
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM ppob_orders WHERE status IN ('processing',"
            "'unknown') AND created_at < ? AND stale_notified=0"
            " ORDER BY created_at ASC", (cutoff_ms,)).fetchall()]

    @_locked
    def confirmed_revenue(self):
        """Pemasukan top-up lunas (untuk /transaksi)."""
        row = self.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM topups"
            " WHERE status='confirmed'").fetchone()
        return {"topups": row[0], "topup_sum": row[1]}

    @_locked
    def count_transacting_buyers(self):
        row = self.db.execute(
            "SELECT COUNT(DISTINCT buyer_chat_id) FROM ("
            "SELECT buyer_chat_id FROM topups WHERE status='confirmed'"
            " UNION SELECT buyer_chat_id FROM ppob_orders"
            " WHERE status='confirmed')").fetchone()
        return row[0]

    @_locked
    def order_stats_by_buyer(self):
        """{chat_id: (total_order_ppob, lunas)} untuk /users."""
        out = {}
        for r in self.db.execute(
                "SELECT buyer_chat_id, COUNT(*),"
                " SUM(CASE WHEN status='confirmed' THEN 1 ELSE 0 END)"
                " FROM ppob_orders GROUP BY buyer_chat_id").fetchall():
            out[r["buyer_chat_id"]] = (r[1], r[2])
        return out

    # -- meta generik (dipakai sync PPOB + offset + hubungi) ----------
    @_locked
    def meta_get(self, key):
        row = self.db.execute(
            "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    @_locked
    def meta_set(self, key, value):
        self.db.execute(
            "INSERT INTO meta (key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)))
        self.db.commit()

    # -- anti-spam hubungi admin: 1 pesan per 60 detik per pembeli ----
    @_locked
    def contact_cooldown_remaining(self, chat_id, cooldown_ms=60000):
        row = self.db.execute(
            "SELECT value FROM meta WHERE key=?",
            (f"contact_last:{chat_id}",)).fetchone()
        if not row:
            return 0
        try:
            last = int(row["value"])
        except (TypeError, ValueError):
            return 0
        left = cooldown_ms - (now_ms() - last)
        return left if left > 0 else 0

    @_locked
    def touch_contact(self, chat_id):
        self.meta_set(f"contact_last:{chat_id}", str(now_ms()))

    # -- kandidat smart-attach (foto bukti tanpa state) ----------------
    @_locked
    def awaiting_proof_claims(self, chat_id):
        """Top-up + order PPOB milik chat ini yang masih berstatus
        awaiting_proof — kandidat smart-attach bila foto bukti
        dikirim tanpa menekan 'Saya Sudah Bayar' dulu, atau bila
        state chat sudah basi. Diurutkan terbaru dulu."""
        cands = []
        for r in self.db.execute(
                "SELECT * FROM topups WHERE buyer_chat_id=? AND status=?"
                " ORDER BY created_at DESC, id DESC LIMIT 10",
                (chat_id, "awaiting_proof")).fetchall():
            cands.append({"kind": "topup", "id": r["id"],
                          "product_name": "Top-up saldo",
                          "amount": r["amount"],
                          "created_at": r["created_at"]})
        for r in self.db.execute(
                "SELECT * FROM ppob_orders WHERE buyer_chat_id=?"
                " AND status=? ORDER BY created_at DESC, id DESC LIMIT 10",
                (chat_id, "awaiting_proof")).fetchall():
            cands.append({"kind": "ppob", "id": r["id"],
                          "product_name": r["product_name"],
                          "amount": r["sell_price"],
                          "created_at": r["created_at"]})
        cands.sort(key=lambda c: (c["created_at"], c["id"]), reverse=True)
        return cands

    # -- sidik foto bukti (anti-penipuan: satu struk, satu klaim) -----
    @_locked
    def find_proof(self, fingerprint):
        row = self.db.execute(
            "SELECT * FROM proof_hashes WHERE fingerprint=?",
            (fingerprint,)).fetchone()
        return dict(row) if row else None

    @_locked
    def record_proof(self, fingerprint, kind, ref_id, buyer_chat_id):
        """Catat sidik foto bukti (INSERT OR IGNORE: sidik yang sama
        untuk klaim yang sama cukup dicatat sekali; sidik yang sudah
        tercatat untuk klaim lain tetap milik klaim pertama)."""
        self.db.execute(
            "INSERT OR IGNORE INTO proof_hashes"
            " (fingerprint, kind, ref_id, buyer_chat_id, created_at)"
            " VALUES (?,?,?,?,?)",
            (fingerprint, kind, ref_id, buyer_chat_id, now_ms()))
        self.db.commit()

    # -- user state -----------------------------------------------------
    @_locked
    def set_state(self, chat_id, state, order_id=None):
        self.db.execute(
            "INSERT INTO user_state (chat_id, state, order_id)"
            " VALUES (?,?,?) ON CONFLICT(chat_id) DO UPDATE"
            " SET state=excluded.state, order_id=excluded.order_id",
            (chat_id, state, order_id),
        )
        self.db.commit()

    @_locked
    def get_state(self, chat_id):
        row = self.db.execute(
            "SELECT state, order_id FROM user_state WHERE chat_id=?",
            (chat_id,),
        ).fetchone()
        return (row["state"], row["order_id"]) if row else ("idle", None)

    @_locked
    def clear_state(self, chat_id):
        self.db.execute("DELETE FROM user_state WHERE chat_id=?", (chat_id,))
        self.db.commit()

    # -- offset ---------------------------------------------------------
    @_locked
    def get_offset(self):
        row = self.db.execute(
            "SELECT value FROM meta WHERE key='offset'"
        ).fetchone()
        return int(row["value"]) if row else 0

    @_locked
    def set_offset(self, offset):
        self.db.execute(
            "INSERT INTO meta (key, value) VALUES ('offset',?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(offset),),
        )
        self.db.commit()

# ---------------------------------------------------------------- telegram
class Telegram:
    def __init__(self, token):
        self.token = token

    def _url(self, method):
        return f"{TG_API}/bot{self.token}/{method}"

    def call(self, method, payload=None, timeout=30):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self._url(method), data=data, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            log.warning("Telegram %s HTTP %s: %s", method, e.code, body[:300])
            return {"ok": False, "error_code": e.code, "description": body[:300]}
        except Exception as e:  # jaringan putus, timeout, dsb.
            log.warning("Telegram %s error: %s", method, e)
            return {"ok": False, "description": str(e)}

    def get_updates(self, offset, timeout=30):
        return self.call(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]},
            timeout=timeout + 10,
        )

    def send_message(self, chat_id, text, reply_markup=None):
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", payload)

    def send_photo(self, chat_id, photo_path=None, file_id=None,
                   caption=None, reply_markup=None):
        """Kirim foto dari file lokal (multipart) atau file_id Telegram."""
        if file_id:
            payload = {"chat_id": chat_id, "photo": file_id}
            if caption:
                payload["caption"] = caption
                payload["parse_mode"] = "HTML"
            if reply_markup:
                payload["reply_markup"] = reply_markup
            return self.call("sendPhoto", payload)
        boundary = "----ppobbot" + uuid.uuid4().hex
        body = bytearray()
        fields = {"chat_id": str(chat_id)}
        if caption:
            fields["caption"] = caption
            fields["parse_mode"] = "HTML"
        if reply_markup:
            fields["reply_markup"] = json.dumps(reply_markup)
        for name, value in fields.items():
            body += f"--{boundary}\r\n".encode()
            body += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            body += value.encode("utf-8") + b"\r\n"
        fname = os.path.basename(photo_path)
        body += f"--{boundary}\r\n".encode()
        body += (
            f'Content-Disposition: form-data; name="photo"; filename="{fname}"\r\n'
            "Content-Type: image/jpeg\r\n\r\n"
        ).encode()
        with open(photo_path, "rb") as f:
            body += f.read()
        body += f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            self._url("sendPhoto"), data=bytes(body), method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            log.warning("Telegram sendPhoto HTTP %s: %s", e.code,
                        e.read().decode("utf-8", "replace")[:300])
            return {"ok": False, "error_code": e.code}
        except Exception as e:
            log.warning("Telegram sendPhoto error: %s", e)
            return {"ok": False, "description": str(e)}

    def answer_callback(self, callback_id, text=""):
        return self.call("answerCallbackQuery",
                         {"callback_query_id": callback_id, "text": text})

    def edit_caption(self, chat_id, message_id, caption, reply_markup=None):
        payload = {"chat_id": chat_id, "message_id": message_id,
                   "caption": caption, "parse_mode": "HTML"}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageCaption", payload)

    def edit_text(self, chat_id, message_id, text, reply_markup=None):
        payload = {"chat_id": chat_id, "message_id": message_id,
                   "text": text, "parse_mode": "HTML"}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("editMessageText", payload)

    def delete_message(self, chat_id, message_id):
        return self.call("deleteMessage",
                         {"chat_id": chat_id, "message_id": message_id})

    def get_file(self, file_id):
        """Info file Telegram (untuk unduh foto bukti)."""
        res = self.call("getFile", {"file_id": file_id})
        if res.get("ok"):
            return res.get("result") or {}
        return {}

    def download_file(self, file_path, timeout=30):
        """Unduh bytes file dari server file Telegram (untuk sidik
        SHA-256 foto bukti). Kembalikan bytes, atau None bila gagal."""
        url = f"{TG_API}/file/bot{self.token}/{file_path}"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            log.warning("Telegram download file gagal: %s", e)
            return None


def keyboard(rows):
    return {"inline_keyboard": rows}


def btn(text, data):
    return {"text": text, "callback_data": data}


# Batas aman panjang satu pesan Telegram (limit resmi 4096 karakter).
TG_MSG_LIMIT = 3900


def parse_amount(text):
    """'50.000' / '50,000' / 'Rp 50000' / '50000' -> 50000; None bila
    bukan bilangan bulat positif. Pemisah ribuan hanya valid sebagai
    kelompok 3 digit — '12.5' ditolak (bukan 125), '50.00,5' ditolak."""
    t = (text or "").strip()
    if t[:2].lower() == "rp":
        t = t[2:].strip()
    t = t.replace(" ", "")
    if not re.fullmatch(r"\d{1,3}([.,]\d{3})+|\d+", t):
        return None
    n = int(t.replace(".", "").replace(",", ""))
    return n if n > 0 else None


# ---------------------------------------------------------------- digiflazz (PPOB)
DIGIFLAZZ_BASE = "https://api.digiflazz.com/v1"
# TTL cache hasil cek nama PLN (detik) — 5 menit, supaya cek ulang
# nomor meter yang sama tidak membakar limit pengecekan DigiFlazz
# (rc 86: "Anda telah mencapai limitasi pengecekan nomor PLN").
_PLN_CACHE_TTL = 300

# Grup kategori PPOB yang dijual bot (prepaid saja). Kategori DigiFlazz
# lain (E-Money, Games, Voucher, ...) ikut tersimpan saat sync tapi
# tidak ditampilkan di menu.
PPOB_GROUPS = {
    "pulsa": "📱 Pulsa",
    "data": "🌐 Paket Data",
    "pln": "⚡ Token PLN",
}

PPOB_PAGE_SIZE = 8


def ppob_group(category):
    """'Pulsa' -> 'pulsa', 'Data' -> 'data', 'PLN'/'Token PLN' ->
    'pln'; kategori lain -> None (tidak dijual)."""
    c = (category or "").strip().lower()
    if "pulsa" in c:
        return "pulsa"
    if "data" in c:
        return "data"
    if "pln" in c or "token" in c:
        return "pln"
    return None


def ppob_sell_price(modal, markup_percent, markup_min):
    """Harga jual = modal + max(modal * persen / 100, markup minimum)."""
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


def valid_ppob_target(group, target):
    """(ok, alasan) — pulsa/data: diawali 08, 10-13 digit; PLN:
    11-12 digit angka (nomor meter / ID pelanggan)."""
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


class DigiflazzError(Exception):
    """Error dari API DigiFlazz. kind: 'network' (tidak bisa
    menghubungi / timeout — status transaksi TIDAK diketahui),
    'api' (DigiFlazz menolak: saldo kurang, produk tidak ada, ...),
    'ip' (IP server belum di-whitelist di dashboard DigiFlazz),
    'invalid' (nomor meter PLN tidak ditemukan / tidak valid)."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind
        self.message = message


class DigiflazzClient:
    """Client API DigiFlazz (JSON, sign MD5) — stdlib saja.
    Endpoint + rumus sign (terverifikasi dari developer.digiflazz.com):
      POST /v1/price-list  {cmd:'prepaid', username,
                            sign=md5(username+apiKey+'pricelist')}
      POST /v1/cek-saldo   {cmd:'deposit', username,
                            sign=md5(username+apiKey+'depo')}
      POST /v1/transaction {username, buyer_sku_code, customer_no,
                            ref_id, testing,
                            sign=md5(username+apiKey+ref_id)}
      POST /v1/inquiry-pln  {username, customer_no,
                            sign=md5(username+apiKey+customer_no)}
        — cek nama pelanggan PLN (inquiry saja, BUKAN pembelian:
        tidak ada token diterbitkan, tidak memotong deposit).
    Cek status prepaid = kirim ulang transaksi yang sama (ref_id sama).
    Satu tempat untuk endpoint + sign supaya mudah diperbaiki.

    PERHATIAN — yang menentukan API key BUKAN endpoint,
    melainkan toggle Development/Production di Buyer Area ->
    Pengaturan Koneksi API. Selama toggle di Development, API
    memvalidasi sign dengan Development Key: transaksi + Development
    Key memang diterima API tapi TIDAK PERNAH masuk sistem DigiFlazz
    (dev key = sandbox, bukan transaksi nyata). Setelah toggle
    digeser ke Production + verifikasi OTP + Simpan, SEMUA endpoint
    memakai Production Key (api_key): cek-saldo, daftar-harga,
    inquiry-pln, transaksi. Karena itu SEMUA method memakai api_key
    (Production); dev_key disimpan di config hanya demi
    kompatibilitas dan TIDAK dipakai untuk sign."""

    def __init__(self, username, api_key, base_url=None, timeout=30,
                 testing=False, dev_key=None):
        self.username = username or ""
        self.api_key = api_key or ""
        # Development Key — TIDAK dipakai lagi untuk sign. Disimpan
        # hanya demi config lama yang masih punya dev_key.
        self.dev_key = dev_key or ""
        self.base_url = (base_url or DIGIFLAZZ_BASE).rstrip("/")
        self.timeout = timeout
        self.testing = bool(testing)
        # Cache hasil cek nama PLN per nomor meter: (monotonic, info).
        # DigiFlazz membatasi jumlah pengecekan nomor PLN (rc 86),
        # jadi hasil sukses dipakai ulang selama _PLN_CACHE_TTL.
        self._pln_cache = {}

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
            msg = self._message_from_body(body) or f"HTTP {e.code}"
            rc = ""
            if isinstance(body, dict) and isinstance(body.get("data"), dict):
                rc = str(body["data"].get("rc") or "")
            raise DigiflazzError(self._classify_message(msg, rc), msg)
        except DigiflazzError:
            raise
        except Exception as e:
            raise DigiflazzError(
                "network", f"Tidak bisa menghubungi DigiFlazz: {e}")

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
        # rc 45 = "IP Anda tidak kami kenali" (IP server belum
        # di-whitelist di dashboard DigiFlazz).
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
        """Kembalikan deposit (int Rupiah). Raise DigiflazzError.
        Sign memakai Production Key (api_key)."""
        key = self.api_key
        body = self._post("/cek-saldo", {
            "cmd": "deposit",
            "username": self.username,
            "sign": self._sign(self.username, key, "depo"),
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
        """Kembalikan list produk (dict mentah dari API). Raise
        DigiflazzError."""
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
        if not isinstance(data, list):
            msg = self._message_from_body(body)
            raise DigiflazzError(
                "api",
                msg or "Respons daftar harga DigiFlazz tidak dikenal.")
        return data

    def transaksi(self, sku, customer_no, ref_id):
        """Kirim transaksi prepaid. Kembalikan dict data
        (status 'Sukses'/'Gagal'/'Pending', sn, price, ...).
        Raise DigiflazzError — kind 'network' berarti status TIDAK
        diketahui (jangan kirim transaksi baru; cek status dengan
        ref_id yang sama).
        Sign memakai Production Key (api_key) — transaksi REAL
        wajib Production Key. Field "testing" dikirim eksplisit
        (False di produksi) sesuai bentuk request terdokumentasi."""
        payload = {
            "username": self.username,
            "buyer_sku_code": sku,
            "customer_no": customer_no,
            "ref_id": ref_id,
            "sign": self._sign(self.username, self.api_key, ref_id),
            "testing": self.testing,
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
        JANGAN dipakai untuk transaksi >90 hari (akan jadi transaksi
        baru)."""
        return self.transaksi(sku, customer_no, ref_id)

    def cek_pln(self, customer_no):
        """Cek nama pelanggan PLN dari nomor meter (inquiry-pln).
        Inquiry/validasi SAJA — BUKAN pembelian: tidak ada token
        diterbitkan dan tidak memotong deposit DigiFlazz.
        Respons: data.status Sukses + rc 00 + data.name (nama
        pelanggan), data.meter_no (nomor meter yang dicek),
        data.subscriber_id (IDPEL), data.segment_power "TARIF/DAYA"
        (mis. "R1M/900"). Kembalikan dict {customer_name, tarif,
        daya}; hasil sukses di-cache 5 menit per nomor meter (rc 86
        = limit pengecekan nomor PLN). Raise DigiflazzError kind
        'invalid' bila nomor meter tidak ditemukan (status Gagal /
        rc 02); kind 'ip'/'api'/'network' untuk error lain."""
        customer_no = str(customer_no or "").strip()
        now = time.monotonic()
        cached = self._pln_cache.get(customer_no)
        if cached and now - cached[0] < _PLN_CACHE_TTL:
            return dict(cached[1])
        try:
            body = self._post("/inquiry-pln", {
                "username": self.username,
                "customer_no": customer_no,
                "sign": self._sign(self.username, self.api_key,
                                   customer_no),
            })
        except DigiflazzError as e:
            # DigiFlazz bisa membalas Gagal-nomor-tidak-ditemukan
            # lewat HTTP 400 (bukan 200): kenali dari pesannya dan
            # naikkan sebagai 'invalid' supaya pemanggil bisa minta
            # ketik ulang, bukan menampilkan error API.
            if e.kind == "api" and any(
                    w in (e.message or "").lower() for w in
                    ("tidak ditemukan", "tidak valid", "tidak terdaftar",
                     "not found", "invalid")):
                raise DigiflazzError("invalid", e.message)
            raise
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
                "Limit pengecekan nomor PLN dari DigiFlazz tercapai "
                "— coba lagi beberapa saat lagi.")
        status = str(data.get("status") or "").strip()
        if status == "Sukses" and rc == "00":
            name = str(data.get("name") or "").strip()
            meter_no = str(data.get("meter_no") or "").strip()
            cust_echo = str(data.get("customer_no") or "").strip()
            if not name:
                raise DigiflazzError(
                    "api", "Respons cek PLN DigiFlazz tidak dikenal.")
            # Respons mengembalikan meter_no = nomor yang dicek dan
            # customer_no = IDPEL pelanggan (bisa beda dari input):
            # terima bila salah satu cocok dengan yang diminta.
            if meter_no and meter_no != customer_no \
                    and cust_echo != customer_no:
                raise DigiflazzError(
                    "api", "Respons cek PLN DigiFlazz tidak dikenal.")
            seg = str(data.get("segment_power") or "").strip()
            if "/" in seg:
                tarif, daya = seg.split("/", 1)
            else:
                tarif, daya = seg, ""
            info = {"customer_name": name,
                    "tarif": tarif.strip(),
                    "daya": daya.strip()}
            self._pln_cache[customer_no] = (now, dict(info))
            return info
        if status == "Gagal" or rc == "02":
            raise DigiflazzError(
                "invalid",
                str(data.get("message") or "")
                or "Nomor meter tidak ditemukan di PLN.")
        msg = self._message_from_body(body)
        raise DigiflazzError(
            self._classify_message(msg),
            msg or "Respons cek PLN DigiFlazz tidak dikenal.")


# ---------------------------------------------------------------- OCR
_AMOUNT_TOKEN_RE = re.compile(
    r'(?i)(?:rp\s*)?\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{2})?'
    r'|(?:rp\s*)?\d{4,6}')


def _norm_amount_token(tok):
    """Normalisasi satu token jumlah uang -> integer Rupiah, atau None.
    'Rp10.030' / '10.030' / '10,030' -> 10030; '10.030,00' -> 10030
    (bagian sen di belakang pemisah terakhir dibuang)."""
    t = (tok or "").strip()
    t = re.sub(r'(?i)^rp\s*', '', t).replace(' ', '')
    m = re.match(r'^(\d[\d.,]*?)([.,])(\d{2})$', t)
    if m and ('.' in m.group(1) or ',' in m.group(1)):
        t = m.group(1)
    t = t.replace('.', '').replace(',', '')
    return int(t) if t.isdigit() else None


def extract_amounts(text):
    """Semua nominal Rupiah yang terbaca dari teks OCR. Angka kecil
    tanpa 'Rp' dan tanpa pemisah ribuan (mis. '10 GoPay Coins',
    kode pos, tahun) sengaja tidak diambil supaya tidak jadi kandidat."""
    found = set()
    for tok in _AMOUNT_TOKEN_RE.findall(text or ""):
        val = _norm_amount_token(tok)
        if val is not None and val > 0:
            found.add(val)
    return found


def ocr_amounts(data):
    """Jalankan tesseract pada bytes gambar, kembalikan set nominal
    Rupiah yang ditemukan. Coba '--psm 6' dulu; bila tidak ada nominal
    sama sekali, coba '--psm 11'. Set kosong bila tesseract tidak ada,
    gambar kosong, atau OCR gagal — pemanggil menganggapnya 'tidak
    cocok' (fallback manual), bukan error."""
    if not data:
        return set()
    if not shutil.which("tesseract"):
        return set()
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(suffix=".jpg", prefix="ppob-ocr-")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        for psm in ("6", "11"):
            try:
                p = subprocess.run(
                    ["tesseract", tmp, "stdout", "--psm", psm],
                    capture_output=True, text=True, timeout=60)
            except Exception:
                continue
            if p.returncode != 0 or not p.stdout:
                continue
            amounts = extract_amounts(p.stdout)
            if amounts:
                return amounts
        return set()
    except Exception:
        log.warning("OCR gagal", exc_info=True)
        return set()
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass

# ---------------------------------------------------------------- bot
class PpobBot:
    def __init__(self, cfg, cfg_path):
        self.cfg = cfg
        self.cfg_path = cfg_path
        self.admin_id = int(cfg.get("admin_chat_id") or 0)
        # Tujuan log channel: id grup/channel atau @username channel;
        # None = log channel mati.
        self.log_chat_id = self._clean_log_chat_id(cfg.get("log_chat_id"))
        self._log_channel_broken = False
        self.qr_path = cfg.get("qr_path", "")
        # QRIS kedua: QRIS ShopeePay. Bila config lama belum punya
        # qr_shopeepay_path, pakai file qr-shopeepay.png di folder
        # yang sama dengan qr_path.
        self.qr_shopeepay_path = self._qr_shopeepay_path(cfg)
        self.topup_amounts = self._topup_amounts(cfg)
        self.auto_verify = bool(cfg.get("auto_verify", True))
        self.ocr_available = shutil.which("tesseract") is not None
        self.tg = Telegram(cfg["bot_token"])
        data_dir = os.path.join(
            os.path.dirname(os.path.abspath(cfg_path)), "data")
        self.store = Store(os.path.join(data_dir, "ppob.db"))
        # PPOB DigiFlazz: butuh username + Production Key (api_key).
        # Development Key (dev_key) tidak lagi dipakai untuk sign —
        # cukup ada di config lama. Tanpa username + api_key ->
        # PPOB nonaktif.
        dg = cfg.get("digiflazz", {}) or {}
        self.dg_username = (dg.get("username") or "").strip()
        self.dg_api_key = (dg.get("api_key") or "").strip()
        self.dg_dev_key = (dg.get("dev_key") or "").strip()
        self.dg_markup_percent = self._int_cfg(dg.get("markup_percent"), 5)
        self.dg_markup_min = self._int_cfg(dg.get("markup_min"), 500)
        # Metode transfer manual untuk PPOB: list dict {id, label,
        # number, name, active} di config.json (manual_payments);
        # config lama yang belum punya memakai [] (pilihan transfer
        # tidak muncul). Entri rusak dibersihkan saat baca, bukan
        # saat simpan.
        self.cfg["manual_payments"] = self._clean_manual_payments(
            cfg.get("manual_payments"))
        self.ppob_enabled = bool(self.dg_username and self.dg_api_key
                                 and dg.get("enabled", True))
        self.digiflazz = DigiflazzClient(
            self.dg_username, self.dg_api_key,
            base_url=dg.get("base_url") or None,
            timeout=self._int_cfg(dg.get("timeout"), 30) or 30,
            testing=bool(dg.get("testing", False)),
            dev_key=self.dg_dev_key)
        self.ppob_check_interval = self._int_cfg(
            dg.get("check_interval"), 60) or 60
        self.ppob_check_max_age = self._int_cfg(
            dg.get("check_max_age"), 600) or 60
        self._ppob_checker_started = False

    @staticmethod
    def _int_cfg(value, default):
        try:
            n = int(value)
        except (TypeError, ValueError):
            return default
        return n if n >= 0 else default

    @staticmethod
    def _qr_shopeepay_path(cfg):
        """Lokasi gambar QRIS ShopeePay: isi qr_shopeepay_path
        dari config; bila config lama belum punya, pakai file
        qr-shopeepay.png di folder yang sama dengan qr_path
        (DANA). Kosong bila qr_path pun kosong."""
        p = (cfg.get("qr_shopeepay_path") or "").strip()
        if p:
            return p
        dana = (cfg.get("qr_path") or "").strip()
        if dana:
            return os.path.join(os.path.dirname(dana),
                                "qr-shopeepay.png")
        return ""

    @staticmethod
    def _clean_log_chat_id(value):
        """Tujuan log channel dari config: id grup/channel (angka,
        boleh negatif, mis. -1001234567890) atau @username channel.
        Nilai lain / kosong -> None (log channel mati)."""
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value != 0 else None
        if isinstance(value, str):
            t = value.strip()
            if not t:
                return None
            if t.startswith("@") and len(t) > 1:
                return t
            try:
                n = int(t)
            except ValueError:
                return None
            return n if n != 0 else None
        return None

    @staticmethod
    def _topup_amounts(cfg):
        """Nominal top-up dari config; default bila tidak ada/rusak."""
        default = [10000, 20000, 50000, 100000]
        raw = cfg.get("topup_amounts")
        if not isinstance(raw, list):
            return default
        vals = []
        for v in raw:
            try:
                n = int(v)
            except (TypeError, ValueError):
                continue
            if n > 0 and n not in vals:
                vals.append(n)
        return sorted(vals) or default

    def save_config(self):
        """Simpan config.json (mode 600). True bila berhasil."""
        try:
            with open(self.cfg_path, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, indent=2, ensure_ascii=False)
            os.chmod(self.cfg_path, 0o600)
            return True
        except Exception:
            log.warning("Gagal menyimpan config.json", exc_info=True)
            return False

    # -- harga PPOB -----------------------------------------------------
    def ppob_sell_price(self, modal):
        return ppob_sell_price(modal, self.dg_markup_percent,
                               self.dg_markup_min)

    def ppob_sell_price_for(self, product):
        """Harga jual satu produk PPOB: harga khusus admin
        (/harga_ppob) bila ada; else rumus markup."""
        ov = self.store.get_ppob_price_override(
            product["buyer_sku_code"])
        if ov is not None:
            return ov
        return self.ppob_sell_price(product["price"])

    # -- transfer manual PPOB -------------------------------------------
    @staticmethod
    def _clean_manual_payments(raw):
        """manual_payments dari config -> list bersih dict {id, label,
        number, name, active}. Bukan list / entri tanpa id+label+
        nomor -> diabaikan; id duplikat -> yang pertama menang;
        active hilang -> True."""
        out = []
        if not isinstance(raw, list):
            return out
        seen = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            mid = item.get("id")
            label = item.get("label")
            number = item.get("number")
            if not (isinstance(mid, str) and mid.strip()):
                continue
            if not (isinstance(label, str) and label.strip()):
                continue
            if not (isinstance(number, str) and number.strip()):
                continue
            mid = mid.strip()
            if mid in seen:
                continue
            seen.add(mid)
            name = item.get("name")
            out.append({
                "id": mid,
                "label": label.strip(),
                "number": number.strip(),
                "name": name.strip() if isinstance(name, str) else "",
                "active": bool(item.get("active", True)),
            })
        return out

    @staticmethod
    def _manual_number_digits(number):
        """Digit saja dari nomor rekening/DANA — untuk cek duplikat
        (0812-345 vs 0812345 dianggap nomor yang sama)."""
        return "".join(ch for ch in str(number or "") if ch.isdigit())

    def _manual_methods(self, active_only=True):
        """Semua metode transfer manual (config); active_only=True
        hanya yang aktif (yang tampil ke pembeli)."""
        methods = self.cfg.get("manual_payments") or []
        if active_only:
            return [m for m in methods if m.get("active")]
        return list(methods)

    def _manual_method(self, mid):
        """Satu metode berdasarkan id (aktif maupun nonaktif — order
        pending yang sudah memilihnya tetap harus bisa diselesaikan);
        None bila tidak ada."""
        for m in self.cfg.get("manual_payments") or []:
            if m.get("id") == mid:
                return m
        return None

    def _next_manual_method_id(self):
        """Id baru berurutan: m1, m2, ... (suffix terbesar yang masih
        ada + 1)."""
        top = 0
        for m in self.cfg.get("manual_payments") or []:
            mid = m.get("id") or ""
            if mid.startswith("m") and mid[1:].isdigit():
                top = max(top, int(mid[1:]))
        return "m" + str(top + 1)

    def _qris_label(self, pay_method):
        """Label QRIS untuk satu nilai pay_method: 'QRIS DANA'
        untuk 'qris_dana' maupun 'qris' lama, 'QRIS ShopeePay'
        untuk 'qris_shopeepay'."""
        pm = (pay_method or "").strip()
        if pm in ("qris", QRIS_DANA):
            return "QRIS DANA"
        if pm == QRIS_SHOPEEPAY:
            return "QRIS ShopeePay"
        return pm or "-"

    def _qris_options(self):
        """Pilihan QRIS yang benar-benar tersedia: (pay_method,
        label, path) untuk tiap file QR yang ada di disk. Bila
        qr-shopeepay.png tidak ada, hanya QRIS DANA yang tampil."""
        opts = []
        if self.qr_path and os.path.isfile(self.qr_path):
            opts.append((QRIS_DANA, "QRIS DANA", self.qr_path))
        if (self.qr_shopeepay_path
                and os.path.isfile(self.qr_shopeepay_path)):
            opts.append((QRIS_SHOPEEPAY, "QRIS ShopeePay",
                         self.qr_shopeepay_path))
        return opts

    def _qris_path(self, pay_method):
        """Path gambar QR untuk satu nilai pay_method; None bila
        file-nya tidak ada (pilihan itu tidak boleh tampil)."""
        for method, _label, path in self._qris_options():
            if method == pay_method:
                return path
        return None

    def _pay_method_text(self, porder):
        """Label cara bayar untuk pesan admin/log: 'Saldo',
        'QRIS DANA', 'QRIS ShopeePay', atau label metode transfer
        manual (mis. 'DANA (m1)'). Nilai lama 'qris' = QRIS DANA.
        Dipakai juga untuk top-up (dict topup punya pay_method)."""
        pm = (porder or {}).get("pay_method") or ""
        if pm == "saldo":
            return "Saldo"
        if pm in ("qris", QRIS_DANA):
            return "QRIS DANA"
        if pm == QRIS_SHOPEEPAY:
            return "QRIS ShopeePay"
        m = self._manual_method(pm) if pm else None
        if m:
            return m["label"] + " (" + m["id"] + ")"
        return pm or "-"

    # -- kode unik + bukti bayar (anti-fraud) ---------------------------
    def _new_pay_code(self, base_amount):
        """Kode unik 2 digit (10-99) untuk satu pembayaran — tambahan
        harga maksimal Rp 99. Kode tidak boleh sama dengan kode milik
        top-up/order lain yang masih pending dengan nominal dasar yang
        sama; generate ulang bila bentrok (maks. 20 percobaan, lalu
        pakai kode terakhir)."""
        code = 0
        for _ in range(20):
            code = secrets.randbelow(90) + 10
            if not self.store.pay_code_in_use(base_amount, code):
                return code
        return code

    def _proof_fingerprints(self, photo):
        """Sidik foto bukti: file_unique_id + file_id + SHA-256 dari
        bytes file (diunduh via getFile). Bila unduh gagal, sidik yang
        tersisa tetap dipakai (file_unique_id saja sudah stabil per
        file yang sama). Kembalikan (sidik, bytes_gambar) — bytes
        dipakai juga untuk OCR, supaya tidak unduh dua kali."""
        fps = []
        data = None
        if not photo:
            return fps, data
        fuid = photo.get("file_unique_id")
        if fuid:
            fps.append("uid:" + str(fuid))
        fid = photo.get("file_id")
        if fid:
            fps.append("fid:" + str(fid))
            try:
                info = self.tg.get_file(fid)
                path = (info or {}).get("file_path")
                if path:
                    data = self.tg.download_file(path)
                    if data:
                        fps.append("sha256:" +
                                   hashlib.sha256(data).hexdigest())
            except Exception:
                log.warning("Gagal ambil sidik SHA-256 foto bukti",
                            exc_info=True)
        return fps, data

    def _ocr_matches(self, expected, img_data):
        """Verdict OCR: True bila nominal yang diharapkan ada di
        antara nominal yang terbaca dari foto. False bila auto_verify
        mati, tesseract tidak ada, OCR gagal, gambar kosong, atau
        nominal tidak cocok. Metode ini TIDAK memproses apa pun —
        pemanggil memakai hasilnya untuk memutuskan: cocok -> tombol
        "Saya Sudah Bayar" muncul ke pembeli (tanpa admin); tidak
        cocok -> bukti diteruskan ke admin untuk konfirmasi manual."""
        if not self.auto_verify or not expected or not img_data:
            return False
        amounts = ocr_amounts(img_data)
        matched = int(expected) in amounts
        log.info("OCR: nominal terbaca %s, diharapkan %s, cocok=%s",
                 sorted(amounts), expected, matched)
        return matched

    def _proof_reuse(self, fingerprints, kind, ref_id):
        """Cek apakah ada sidik yang sudah dipakai klaim LAIN.
        Kembalikan baris proof yang bentrok, atau None bila aman.
        Sidik untuk klaim yang sama (kirim ulang) bukan bentrok."""
        for fp in fingerprints:
            row = self.store.find_proof(fp)
            if row and (row["kind"], row["ref_id"]) != (kind, ref_id):
                return row
        return None

    def _record_proof(self, fingerprints, kind, ref_id, buyer_chat_id):
        for fp in fingerprints:
            self.store.record_proof(fp, kind, ref_id, buyer_chat_id)

    def _reuse_message(self, clash):
        if clash["kind"] == "ppob":
            where = f"PPOB #{clash['ref_id']}"
        else:
            where = f"Top-up #{clash['ref_id']}"
        return (
            "❌ Bukti bayar ini sudah pernah dipakai untuk "
            f"{where}.\nSatu struk pembayaran hanya bisa dipakai "
            "sekali. Kirim foto bukti transfer yang lain.")

    # -- helpers --------------------------------------------------------
    def buyer_name(self, user):
        u = user or {}
        if u.get("username"):
            return "@" + u["username"]
        return (u.get("first_name") or "Pembeli").strip()

    def _main_keyboard(self, chat_id=None):
        """Keyboard menu utama: PPOB, Saldo, Pengumuman, Hubungi
        Admin (semua pembeli)."""
        return keyboard([
            [btn("⚡ PPOB — Pulsa, Data, Token PLN", "ppob")],
            [btn("💰 Saldo", "menu:saldo")],
            [btn("💬 Hubungi Admin", "hubungi")],
            [btn("📢 Pengumuman", "menu:announce")],
        ])

    def _send_main_menu(self, chat_id):
        """Menu awal (/start): sambutan + keyboard. Dipakai juga
        setelah pembeli membatalkan order/topup, supaya pembeli bisa
        langsung pesan lagi tanpa ketik /start."""
        text = (
            "Selamat datang di <b>Bot PPOB</b> — pulsa, paket data, "
            "dan token PLN.\n\n"
            "Pilih menu di bawah:\n"
            "⚡ <b>PPOB</b> — pulsa, paket data, token PLN.\n"
            "💰 <b>Saldo</b> — top-up dan cek saldo.\n"
            "💬 <b>Hubungi Admin</b> — kirim pesan ke admin.\n"
            "📢 <b>Pengumuman</b> — info terbaru dari admin.\n\n"
            "Cara bayar ada tiga:\n"
            "💰 <b>Saldo</b> — top-up dulu (/topup), beli langsung "
            "diproses tanpa tunggu admin.\n"
            "📷 <b>QRIS</b> — bayar per order, kirim bukti; bila "
            "nominal di struk terbaca cocok, ketuk tombol "
            "\"Saya Sudah Bayar\" yang muncul — transaksi langsung "
            "diproses.\n"
            "🏦 <b>Transfer manual</b> — transfer ke nomor DANA/bank "
            "admin, kirim bukti seperti QRIS.\n"
            "Setiap pembayaran punya kode unik 2 digit — bayar tepat "
            "sesuai jumlah yang tampil.\n\n"
            "Perintah:\n"
            "/start — menu utama\n"
            "/ppob — beli pulsa / paket data / token PLN\n"
            "/topup — isi saldo\n"
            "/saldo — cek saldo\n"
            "/pesanan — pesanan PPOB saya\n"
            "/cekstatus — cek status order (ref_id)\n"
            "/cekpln — cek nama pelanggan PLN\n"
            "/hubungi — hubungi admin\n"
            "/bantuan — bantuan"
        )
        self.tg.send_message(chat_id, text,
                             reply_markup=self._main_keyboard(chat_id))

    def cmd_start(self, chat_id):
        self._send_main_menu(chat_id)

    @staticmethod
    def _saldo_keyboard():
        return keyboard([
            [btn("💰 Top Up", "menu:topup")],
            [btn("👛 Cek Saldo", "menu:balance")],
            [btn("⬅️ Kembali", "menu:main")],
        ])

    def _announcements_text(self):
        """Teks daftar pengumuman terbaru (maks 5, dengan tanggal)."""
        rows = self.store.list_announcements(limit=5)
        if not rows:
            return "📢 <b>Pengumuman</b>\n\nBelum ada pengumuman."
        lines = ["📢 <b>Pengumuman</b>\n"]
        for r in rows:
            date_txt = fmt_wib(r["created_at"])
            lines.append("<b>" + date_txt + " WIB</b>\n" + esc(r["text"]))
        return "\n\n".join(lines)

    def on_main_menu(self, query, arg):
        """Navigasi menu utama (semua pembeli)."""
        chat_id = query["message"]["chat"]["id"]
        message_id = query["message"]["message_id"]
        if arg == "saldo":
            text = ("💰 <b>Saldo</b>\n\n"
                    "Top-up dulu, lalu beli langsung diproses tanpa "
                    "tunggu admin. Saldo tidak kedaluwarsa dan tidak "
                    "bisa ditarik/refund.")
            self.tg.edit_text(chat_id, message_id, text,
                              reply_markup=self._saldo_keyboard())
            self.tg.answer_callback(query["id"], "Menu Saldo.")
        elif arg == "topup":
            self.tg.answer_callback(query["id"], "Top-up saldo.")
            self.cmd_topup(chat_id)
        elif arg == "balance":
            self.tg.answer_callback(query["id"], "Cek saldo.")
            self.cmd_saldo(chat_id)
        elif arg == "announce":
            text = self._announcements_text()
            back = keyboard([[btn("⬅️ Kembali", "menu:main")]])
            self.tg.edit_text(chat_id, message_id, text,
                              reply_markup=back)
            self.tg.answer_callback(query["id"], "Pengumuman.")
        elif arg == "main":
            self.store.clear_state(chat_id)
            self._send_main_menu(chat_id)
            self.tg.answer_callback(query["id"], "Menu utama.")
        else:
            self.tg.answer_callback(query["id"], "Aksi tidak dikenal.")

    def cmd_help(self, chat_id, is_admin):
        text = (
            "<b>Bantuan — Bot PPOB</b>\n\n"
            "/start — menu utama\n"
            "/ppob — beli pulsa / paket data / token PLN\n"
            "/topup — isi saldo\n"
            "/saldo — cek saldo saya\n"
            "/pesanan — lihat pesanan PPOB saya\n"
            "/cekstatus &lt;ref_id&gt; — cek status order\n"
            "/cekpln &lt;nomor meter&gt; — cek nama pelanggan PLN\n"
            "/hubungi — hubungi admin\n"
            "/batal — batalkan langkah yang sedang berjalan\n"
        )
        if is_admin:
            text += (
                "\n<b>Perintah admin:</b>\n"
                "/ppob_sync — sinkron katalog dari DigiFlazz\n"
                "/ppob_saldo — cek deposit DigiFlazz\n"
                "/ppob_laporan — laporan penjualan PPOB\n"
                "/ppob_markup &lt;persen&gt; — ubah markup\n"
                "/harga_ppob &lt;produk&gt; &lt;harga&gt; — harga khusus\n"
                "/bayar — daftar metode transfer manual\n"
                "/tambah_bayar &lt;label&gt; &lt;nomor&gt; &lt;nama&gt;\n"
                "/hapus_bayar &lt;id&gt; — hapus metode transfer\n"
                "/users — siapa saja yang mengakses bot\n"
                "/transaksi — transaksi lunas + pemasukan\n"
                "/kasih_saldo &lt;id&gt; &lt;jumlah&gt; — beri saldo gratis\n"
                "/pengumuman &lt;teks&gt; — siarkan pengumuman\n"
                "/log [jumlah] — log aktivitas\n"
                "/set_log &lt;chat_id&gt; — tujuan log channel\n"
            )
        self.tg.send_message(chat_id, text)

    # -- hubungi admin --------------------------------------------------
    def _enter_contact(self, chat_id, user):
        self.store.set_state(chat_id, "contact")
        self.tg.send_message(
            chat_id,
            "Tulis pesanmu untuk admin (satu pesan). Admin akan "
            "membalas lewat bot ini.\n\nKetik /batal untuk batalkan.")

    def cmd_hubungi(self, chat_id, user):
        left = self.store.contact_cooldown_remaining(chat_id)
        if left > 0:
            self.tg.send_message(
                chat_id,
                f"Tunggu {left // 1000 + 1} detik lagi sebelum kirim "
                "pesan ke admin.")
            return
        self._enter_contact(chat_id, user)

    def on_hubungi(self, query):
        chat_id = query["message"]["chat"]["id"]
        left = self.store.contact_cooldown_remaining(chat_id)
        if left > 0:
            self.tg.answer_callback(
                query["id"],
                f"Tunggu {left // 1000 + 1} detik lagi.")
            return
        self._enter_contact(chat_id, query.get("from", {}))
        self.tg.answer_callback(query["id"], "Tulis pesanmu.")

    def on_contact_message(self, message):
        chat_id = message["chat"]["id"]
        text = (message.get("text") or "").strip()
        if not text:
            self.tg.send_message(chat_id, "Tulis pesan teks untuk admin.")
            return
        self.store.clear_state(chat_id)
        self.store.touch_contact(chat_id)
        user = message.get("from", {})
        if not self.admin_id:
            self.tg.send_message(
                chat_id, "Admin belum diatur — pesan tidak terkirim.")
            return
        kb = keyboard([[btn("↩️ Balas",
                            "reply:" + str(chat_id))]])
        self.tg.send_message(
            self.admin_id,
            f"💬 <b>Pesan dari {esc(self.buyer_name(user))}</b> "
            f"(<code>{chat_id}</code>):\n\n{esc(text)}",
            reply_markup=kb)
        self.tg.send_message(chat_id, "Pesanmu terkirim ke admin.")

    def on_reply(self, query, buyer_chat_id):
        admin_chat = query["message"]["chat"]["id"]
        if query["from"]["id"] != self.admin_id:
            self.tg.answer_callback(query["id"], "Hanya admin.")
            return
        self.store.set_state(admin_chat, "reply", buyer_chat_id)
        self.tg.answer_callback(query["id"], "Tulis balasanmu.")
        self.tg.send_message(
            admin_chat,
            f"Tulis balasan untuk pembeli <code>{buyer_chat_id}</code>. "
            "Ketik /batal untuk batalkan.")

    def on_reply_message(self, message):
        chat_id = message["chat"]["id"]
        state, target = self.store.get_state(chat_id)
        if state != "reply" or chat_id != self.admin_id or not target:
            return
        text = (message.get("text") or "").strip()
        if not text:
            self.tg.send_message(chat_id, "Tulis balasan teks.")
            return
        self.store.clear_state(chat_id)
        self.tg.send_message(
            target, f"💬 <b>Balasan admin:</b>\n\n{esc(text)}")
        self.tg.send_message(chat_id, "Balasan terkirim.")

    # -- PPOB: katalog -> nomor tujuan -> cek meter PLN ------------------
    def cmd_ppob(self, chat_id):
        """Pembeli: /ppob — menu kategori PPOB."""
        if not self.ppob_enabled:
            self.tg.send_message(
                chat_id,
                "⚡ PPOB belum diaktifkan — hubungi admin.")
            return
        kb = keyboard([
            [btn("📱 Pulsa", "ppobcat:pulsa")],
            [btn("🌐 Paket Data", "ppobcat:data")],
            [btn("⚡ Token PLN", "ppobcat:pln")],
        ])
        self.tg.send_message(
            chat_id,
            "⚡ <b>PPOB — Pulsa, Paket Data, Token PLN</b>\n\n"
            "Pilih kategori, lalu produk, lalu ketik nomor tujuan. "
            "Bayar pakai Saldo, QRIS, atau transfer manual. Token/SN "
            "dikirim ke chat ini setelah transaksi berhasil.",
            reply_markup=kb)

    def on_ppob_menu(self, query):
        chat_id = query["message"]["chat"]["id"]
        self.store.clear_state(chat_id)
        self.cmd_ppob(chat_id)
        self.tg.answer_callback(query["id"], "Menu PPOB.")

    def on_ppob_category(self, query, group):
        chat_id = query["message"]["chat"]["id"]
        if not self.ppob_enabled:
            self.tg.answer_callback(query["id"], "PPOB belum diaktifkan.")
            return
        if group not in PPOB_GROUPS:
            self.tg.answer_callback(query["id"], "Kategori tidak dikenal.")
            return
        brands = self.store.list_ppob_brands(group)
        if not brands:
            self.tg.answer_callback(query["id"], "Belum ada produk.")
            self.tg.send_message(
                chat_id,
                f"Belum ada produk {PPOB_GROUPS[group]}. Minta admin "
                "jalankan /ppob_sync dulu.")
            return
        if len(brands) == 1:
            # Token PLN (brand cuma PLN): langsung daftar produk.
            self._send_ppob_products(chat_id, group, brands[0], 0,
                                     query["message"]["message_id"])
            self.tg.answer_callback(query["id"], "Pilih produk.")
            return
        rows = [[btn(b, f"ppobbrand:{group}:{b}")] for b in brands]
        rows.append([btn("⬅️ Kembali ke PPOB", "ppob")])
        self.tg.edit_text(
            chat_id, query["message"]["message_id"],
            f"{PPOB_GROUPS[group]} — pilih operator:",
            reply_markup=keyboard(rows))
        self.tg.answer_callback(query["id"], "Pilih operator.")

    def _send_ppob_products(self, chat_id, group, brand, page,
                            message_id=None):
        """Daftar produk (paginasi 8/halaman). Edit pesan bila
        message_id diberikan, else kirim baru."""
        items, total = self.store.list_ppob_products(group, brand, page)
        pages = max(1, (total + PPOB_PAGE_SIZE - 1) // PPOB_PAGE_SIZE)
        if page >= pages:
            page = pages - 1
            items, total = self.store.list_ppob_products(group, brand, page)
        if not items:
            text = (f"Belum ada produk {PPOB_GROUPS[group]} — "
                    f"{esc(brand)}. Minta admin jalankan /ppob_sync dulu.")
            if message_id:
                self.tg.edit_text(chat_id, message_id, text,
                                  reply_markup=None)
            else:
                self.tg.send_message(chat_id, text)
            return
        rows = []
        for p in items:
            label = p["product_name"]
            if len(label) > 34:
                label = label[:34] + "…"
            price = self.ppob_sell_price_for(p)
            rows.append([btn(
                f"{label} — {rp(price)}",
                f"ppobsku:{p['buyer_sku_code']}")])
        nav = []
        if page > 0:
            nav.append(btn("◀", f"ppobpage:{group}:{brand}:{page - 1}"))
        if page < pages - 1:
            nav.append(btn("▶", f"ppobpage:{group}:{brand}:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([btn("⬅️ Kembali", f"ppobcat:{group}")])
        text = (f"{PPOB_GROUPS[group]} — {esc(brand)} "
                f"(hal {page + 1}/{pages}):\n\nPilih produk:")
        if message_id:
            self.tg.edit_text(chat_id, message_id, text,
                              reply_markup=keyboard(rows))
        else:
            self.tg.send_message(chat_id, text, reply_markup=keyboard(rows))

    def on_ppob_brand(self, query, arg):
        chat_id = query["message"]["chat"]["id"]
        try:
            group, brand = arg.split(":", 1)
        except ValueError:
            self.tg.answer_callback(query["id"], "Data tidak valid.")
            return
        if group not in PPOB_GROUPS:
            self.tg.answer_callback(query["id"], "Kategori tidak dikenal.")
            return
        self._send_ppob_products(chat_id, group, brand, 0,
                                 query["message"]["message_id"])
        self.tg.answer_callback(query["id"], "Pilih produk.")

    def on_ppob_page(self, query, arg):
        chat_id = query["message"]["chat"]["id"]
        parts = arg.split(":")
        if len(parts) != 3:
            self.tg.answer_callback(query["id"], "Data tidak valid.")
            return
        group, brand, page_s = parts
        try:
            page = int(page_s)
        except ValueError:
            self.tg.answer_callback(query["id"], "Data tidak valid.")
            return
        if group not in PPOB_GROUPS:
            self.tg.answer_callback(query["id"], "Kategori tidak dikenal.")
            return
        self._send_ppob_products(chat_id, group, brand, page,
                                 query["message"]["message_id"])
        self.tg.answer_callback(query["id"], f"Halaman {page + 1}.")

    def on_ppob_sku(self, query, sku):
        chat_id = query["message"]["chat"]["id"]
        user = query.get("from", {})
        if not self.ppob_enabled:
            self.tg.answer_callback(query["id"], "PPOB belum diaktifkan.")
            return
        product = self.store.get_ppob_product(sku)
        if not product or product.get("status") != "active":
            self.tg.answer_callback(query["id"], "Produk tidak tersedia.")
            return
        group = ppob_group(product.get("category"))
        if group is None:
            self.tg.answer_callback(query["id"], "Produk tidak dijual.")
            return
        sell = self.ppob_sell_price_for(product)
        pid = self.store.create_ppob_order(
            chat_id, self.buyer_name(user), product, "", sell)
        ref_id = f"PPOB{pid}-{secrets.token_hex(4)}"
        self.store.set_ppob_status(pid, "pending_payment", ref_id=ref_id)
        self.log_event(
            "ppob",
            "PPOB #" + str(pid) + " dibuat: "
            + product["product_name"] + " " + rp(sell) + " (SKU "
            + product["buyer_sku_code"] + ") oleh "
            + self._who(chat_id, user.get("username")))
        self.store.clear_state(chat_id)
        self.store.set_state(chat_id, "ppob_target", pid)
        if group == "pln":
            prompt = ("Ketik <b>nomor meter / ID pelanggan PLN</b> "
                      "(11–12 digit angka).\nContoh: 530000000001")
        else:
            prompt = ("Ketik <b>nomor HP tujuan</b> (diawali 08, "
                      "10–13 digit).\nContoh: 081234567890")
        self.tg.send_message(
            chat_id,
            f"Kamu mau beli <b>{esc(product['product_name'])}</b>\n"
            f"Harga: <b>{rp(sell)}</b>\n\n"
            f"{prompt}\n\n"
            "Ketik nomornya lalu Enter. Ketik /batal untuk batalkan.")
        self.tg.answer_callback(query["id"], "Ketik nomor tujuan.")

    def on_ppob_target_message(self, message):
        chat_id = message["chat"]["id"]
        state, pid = self.store.get_state(chat_id)
        if state != "ppob_target" or not pid:
            return
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.store.clear_state(chat_id)
            self.tg.send_message(
                chat_id, "Pesanan PPOB tidak ditemukan. Ketik /ppob.")
            return
        if porder["status"] != "pending_payment":
            self.store.clear_state(chat_id)
            self.tg.send_message(
                chat_id,
                "Pesanan ini sudah tidak menunggu nomor. Ketik /ppob.")
            return
        target = (message.get("text") or "").strip()
        group = ppob_group(porder.get("category"))
        ok, reason = valid_ppob_target(group, target)
        if not ok:
            self.tg.send_message(
                chat_id,
                f"❌ {esc(reason)}\n\nKetik nomor yang benar, atau "
                "/batal untuk batalkan.")
            return
        target = target.replace(" ", "").replace("-", "")
        self.store.set_ppob_status(pid, "pending_payment", target=target)
        if group == "pln" and self.ppob_enabled:
            # Token PLN: cek nama pelanggan dulu (inquiry-pln,
            # inquiry gratis) supaya token tidak salah sasaran.
            self._ppob_check_meter(chat_id, pid)
            return
        self.store.clear_state(chat_id)
        self._show_ppob_payment_choices(chat_id, pid)

    def _ppob_check_meter(self, chat_id, pid):
        """Cek nama pelanggan PLN untuk order yang nomor meternya
        baru diketik. Sukses -> layar konfirmasi nama (state
        ppob_confirm_meter). Nomor tidak ditemukan -> minta ketik
        ulang (tetap state ppob_target). Error API/jaringan -> jangan
        blokir penjualan: tawarkan coba lagi / lanjut tanpa cek."""
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.store.clear_state(chat_id)
            self.tg.send_message(
                chat_id, "Pesanan PPOB tidak ditemukan. Ketik /ppob.")
            return
        try:
            info = self.digiflazz.cek_pln(porder["target"])
        except DigiflazzError as e:
            if e.kind == "invalid":
                self.tg.send_message(
                    chat_id,
                    "❌ Nomor meter tidak ditemukan / tidak valid di "
                    "PLN.\n\nCek lagi nomornya lalu ketik ulang, atau "
                    "/batal untuk batalkan.")
                return
            self.store.set_state(chat_id, "ppob_confirm_meter", pid)
            kb = keyboard([
                [btn("🔄 Coba Lagi", f"ppmeterretry:{pid}")],
                [btn("➡️ Lanjut Tanpa Cek", f"ppmeterskip:{pid}")],
                [btn("✏️ Ketik Nomor Lain", f"ppmeterretype:{pid}")],
            ])
            self.tg.send_message(
                chat_id,
                f"⚠️ Cek nama pelanggan gagal: {esc(e.message)}\n\n"
                "Kamu bisa coba lagi, atau lanjut bayar tanpa cek "
                "nama (pastikan nomor meter sudah benar).",
                reply_markup=kb)
            return
        name = info.get("customer_name") or ""
        tarif = info.get("tarif") or "-"
        daya = info.get("daya") or "-"
        daya_txt = f"{daya} VA" if daya != "-" else "-"
        self.store.set_ppob_status(pid, "pending_payment",
                                   customer_name=name)
        self.store.set_state(chat_id, "ppob_confirm_meter", pid)
        kb = keyboard([
            [btn("✅ Benar — Lanjut Bayar", f"ppmeterok:{pid}")],
            [btn("❌ Salah — Ketik Ulang", f"ppmeterno:{pid}")],
        ])
        self.tg.send_message(
            chat_id,
            f"🔍 <b>Cek nomor meter PLN</b>\n"
            f"Nomor meter: <code>{esc(porder['target'])}</code>\n"
            f"Nama pelanggan: <b>{esc(name) or '-'}</b>\n"
            f"Tarif: {esc(tarif)} • Daya: {esc(daya_txt)}\n\n"
            "Benar ini meteran yang dituju?",
            reply_markup=kb)

    @staticmethod
    def _ppob_name_suffix(porder):
        """' • Nama PLN: X' untuk pesan admin/laporan bila order PLN
        sudah punya nama pelanggan hasil cek meter; '' bila tidak."""
        if not porder or ppob_group(porder.get("category")) != "pln":
            return ""
        name = (porder.get("customer_name") or "").strip()
        return f" • Nama PLN: {esc(name)}" if name else ""

    def on_ppob_meter_ok(self, query, pid):
        """Tombol 'Benar — Lanjut Bayar' (konfirmasi meter PLN)."""
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Pesanan sudah {STATUS_LABEL.get(porder['status'])}.")
            return
        self.store.clear_state(chat_id)
        self.tg.answer_callback(query["id"], "Lanjut ke pembayaran.")
        self._show_ppob_payment_choices(chat_id, pid)

    def on_ppob_meter_no(self, query, pid):
        """Tombol 'Salah — Ketik Ulang' / 'Ketik Nomor Lain': kembali
        minta nomor meter (state ppob_target)."""
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Pesanan sudah {STATUS_LABEL.get(porder['status'])}.")
            return
        self.store.set_state(chat_id, "ppob_target", pid)
        self.tg.answer_callback(query["id"], "Ketik nomor meter yang benar.")
        self.tg.send_message(
            chat_id,
            "Ketik <b>nomor meter / ID pelanggan PLN</b> yang benar "
            "(11–12 digit angka).\nContoh: 530000000001\n\n"
            "Ketik /batal untuk batalkan.")

    def on_ppob_meter_retry(self, query, pid):
        """Tombol 'Coba Lagi' (cek nama gagal karena API): ulangi
        cek meter untuk nomor yang sama."""
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Pesanan sudah {STATUS_LABEL.get(porder['status'])}.")
            return
        self.tg.answer_callback(query["id"], "Mengecek nama lagi...")
        self._ppob_check_meter(chat_id, pid)

    def on_ppob_meter_skip(self, query, pid):
        """Tombol 'Lanjut Tanpa Cek' (cek nama gagal karena API):
        lewati konfirmasi nama, langsung ke pilihan bayar."""
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Pesanan sudah {STATUS_LABEL.get(porder['status'])}.")
            return
        self.store.clear_state(chat_id)
        self.tg.answer_callback(query["id"], "Lanjut tanpa cek nama.")
        self._show_ppob_payment_choices(chat_id, pid)

    def cmd_cekpln(self, chat_id, args):
        """Siapa saja: /cekpln <nomor meter> — cek nama pelanggan PLN
        tanpa beli (inquiry gratis, tidak memotong deposit)."""
        if not args:
            self.tg.send_message(
                chat_id,
                "Cara pakai: <code>/cekpln &lt;nomor meter&gt;</code>\n"
                "Contoh: <code>/cekpln 530000000001</code>")
            return
        target = args[0].strip().replace(" ", "").replace("-", "")
        ok, reason = valid_ppob_target("pln", target)
        if not ok:
            self.tg.send_message(
                chat_id,
                f"❌ {esc(reason)}\n\n"
                "Cara pakai: <code>/cekpln &lt;nomor meter&gt;</code>\n"
                "Contoh: <code>/cekpln 530000000001</code>")
            return
        if not self.ppob_enabled:
            self.tg.send_message(
                chat_id,
                "PPOB belum diaktifkan — isi username + Production "
                "Key DigiFlazz di config.json lalu restart bot.")
            return
        try:
            info = self.digiflazz.cek_pln(target)
        except DigiflazzError as e:
            if e.kind == "invalid":
                self.tg.send_message(
                    chat_id,
                    f"❌ Nomor meter <code>{esc(target)}</code> tidak "
                    "ditemukan / tidak valid di PLN.")
            elif e.kind == "ip":
                self.tg.send_message(
                    chat_id,
                    "❌ IP server belum di-whitelist di DigiFlazz — "
                    "tambahkan IP VPS di dashboard DigiFlazz.")
            else:
                self.tg.send_message(
                    chat_id, f"❌ Gagal cek nama: {esc(e.message)}")
            return
        name = info.get("customer_name") or "-"
        tarif = info.get("tarif") or "-"
        daya = info.get("daya") or "-"
        daya_txt = f"{daya} VA" if daya != "-" else "-"
        self.tg.send_message(
            chat_id,
            f"🔍 <b>Nomor meter: <code>{esc(target)}</code></b>\n"
            f"Nama pelanggan: <b>{esc(name)}</b>\n"
            f"Tarif: {esc(tarif)} • Daya: {esc(daya_txt)}\n\n"
            "Cek nama ini gratis (inquiry, tidak memotong deposit "
            "DigiFlazz).")

    def on_cancel_ppob_target(self, chat_id):
        state, pid = self.store.get_state(chat_id)
        if state not in ("ppob_target", "ppob_confirm_meter") or not pid:
            self.tg.send_message(
                chat_id,
                "Tidak ada yang sedang dibatalkan. Ketik /start.")
            return
        porder = self.store.get_ppob_order(pid)
        if (porder and porder["buyer_chat_id"] == chat_id
                and porder["status"] == "pending_payment"):
            self.store.set_ppob_status(pid, "cancelled")
        self.store.clear_state(chat_id)
        self._send_main_menu(chat_id)

    # -- PPOB: pilihan bayar -> QRIS / transfer / saldo -----------------
    def _show_ppob_payment_choices(self, chat_id, pid):
        porder = self.store.get_ppob_order(pid)
        if not porder:
            return
        bal = self.store.get_balance(chat_id)
        group = ppob_group(porder.get("category"))
        label = "Nomor meter" if group == "pln" else "Nomor tujuan"
        name_line = ""
        if group == "pln" and (porder.get("customer_name") or "").strip():
            name_line = (f"Nama pelanggan: "
                         f"<b>{esc(porder['customer_name'])}</b>\n")
        text = (
            f"<b>PPOB #{pid} — {esc(porder['product_name'])}</b>\n"
            f"{label}: <b>{esc(porder['target'])}</b>\n"
            f"{name_line}"
            f"Harga: <b>{rp(porder['sell_price'])}</b>\n"
            f"Saldo kamu: <b>{rp(bal)}</b>\n\n"
            "Pilih cara bayar:")
        rows = [
            [btn(f"💰 Bayar pakai Saldo ({rp(porder['sell_price'])})",
                 f"ppaybal:{pid}")],
            [btn("📷 Bayar pakai QRIS", f"ppayqris:{pid}")],
        ]
        # Transfer manual: satu tombol per metode aktif. Tanpa metode
        # aktif, pilihan ini tidak muncul (alur lama utuh).
        for m in self._manual_methods(active_only=True):
            rows.append([btn(
                "🏦 Transfer " + m["label"],
                "ppayman:" + str(pid) + ":" + m["id"])])
        rows.append([btn("❌ Batalkan Pesanan", f"ppcancel:{pid}")])
        kb = keyboard(rows)
        self.tg.send_message(chat_id, text, reply_markup=kb)

    def on_ppob_pay_balance(self, query, pid):
        """Bayar PPOB pakai saldo: potong saldo dulu, lalu transaksi
        DigiFlazz. Gagal -> uang dikembalikan penuh oleh _fulfill_ppob."""
        chat_id = query["message"]["chat"]["id"]
        self.store.clear_state(chat_id)
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Pesanan sudah {STATUS_LABEL.get(porder['status'])}.")
            return
        if not porder.get("target"):
            self.tg.answer_callback(query["id"], "Nomor tujuan belum diisi.")
            return
        bal = self.store.get_balance(chat_id)
        if bal < porder["sell_price"]:
            self.tg.answer_callback(
                query["id"], f"Saldo tidak cukup ({rp(bal)}). Top-up dulu.")
            self.tg.send_message(
                chat_id,
                f"Saldo kamu {rp(bal)} — tidak cukup untuk "
                f"{esc(porder['product_name'])} "
                f"({rp(porder['sell_price'])}).\n"
                "Top-up dulu dengan /topup, lalu beli lagi.")
            return
        if not self.store.deduct_balance(chat_id, porder["sell_price"]):
            self.tg.answer_callback(query["id"], "Saldo gagal dipotong.")
            self.tg.send_message(
                chat_id, "Saldo gagal dipotong. Coba lagi sebentar.")
            return
        self.store.set_ppob_status(pid, "pending_payment",
                                   pay_method="saldo")
        status, msg = self._fulfill_ppob(
            pid, f"✅ <b>PPOB #{pid} dibayar pakai saldo!</b>", "saldo")
        self._ppob_pay_result(query, pid, status, msg)

    def on_ppob_pay_qris(self, query, pid):
        """Bayar PPOB pakai QRIS: pilih dulu QRIS DANA atau QRIS
        ShopeePay (bila keduanya tersedia); bila hanya satu QR
        yang ada, langsung tampilkan QR itu (alur lama utuh)."""
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Pesanan sudah {STATUS_LABEL.get(porder['status'])}.")
            return
        if not porder.get("target"):
            self.tg.answer_callback(query["id"], "Nomor tujuan belum diisi.")
            return
        options = self._qris_options()
        if not options:
            self.tg.answer_callback(query["id"],
                                    "QR pembayaran belum dipasang.")
            self.tg.send_message(
                chat_id,
                "Maaf, QR pembayaran belum tersedia. Hubungi admin.")
            log.error("qr_path tidak ditemukan: %s", self.qr_path)
            return
        if len(options) == 1:
            self._send_ppob_qr(query, porder, options[0][0])
            return
        group = ppob_group(porder.get("category"))
        label = "Nomor meter" if group == "pln" else "Nomor tujuan"
        self.tg.edit_text(
            chat_id, query["message"]["message_id"],
            f"<b>PPOB #{pid} — {esc(porder['product_name'])}</b>\n"
            f"{label}: {esc(porder['target'])}\n"
            f"Harga: {rp(porder['sell_price'])}\n\n"
            "Pilih QRIS untuk bayar:",
            reply_markup=keyboard([
                [btn("📷 QRIS DANA", f"ppayqrisdana:{pid}")],
                [btn("📷 QRIS ShopeePay", f"ppayqrisshopee:{pid}")],
                [btn("❌ Batalkan Pesanan", f"ppcancel:{pid}")],
            ]))
        self.tg.answer_callback(query["id"],
                                "Pilih QRIS DANA atau QRIS ShopeePay.")

    def on_ppob_pay_qris_choice(self, query, pid, method):
        """Pembeli memilih QRIS DANA / QRIS ShopeePay untuk PPOB."""
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Pesanan sudah {STATUS_LABEL.get(porder['status'])}.")
            return
        if self._qris_path(method) is None:
            self.tg.answer_callback(
                query["id"],
                self._qris_label(method) + " belum tersedia.")
            self.on_ppob_pay_qris(query, pid)
            return
        self._send_ppob_qr(query, porder, method)

    def _send_ppob_qr(self, query, porder, method):
        """Kirim gambar QR yang dipilih + kunci cara bayar.
        Jalur bukti/OCR/admin setelahnya SAMA PERSIS untuk kedua QR."""
        chat_id = query["message"]["chat"]["id"]
        pid = porder["id"]
        qr_path = self._qris_path(method)
        if qr_path is None:
            self.tg.answer_callback(query["id"],
                                    "QR pembayaran belum dipasang.")
            self.tg.send_message(
                chat_id,
                "Maaf, QR pembayaran belum tersedia. Hubungi admin.")
            log.error("QR %s tidak ditemukan", method)
            return
        self.store.clear_state(chat_id)
        label = self._qris_label(method)
        code = porder.get("pay_code")
        expected = porder.get("expected_amount")
        if not code or not expected:
            code = self._new_pay_code(porder["sell_price"])
            expected = porder["sell_price"] + code
        self.store.set_ppob_status(pid, "awaiting_proof",
                                   pay_method=method, pay_code=code,
                                   expected_amount=expected)
        group = ppob_group(porder.get("category"))
        label2 = "Nomor meter" if group == "pln" else "Nomor tujuan"
        self.tg.edit_text(
            chat_id, query["message"]["message_id"],
            f"<b>PPOB #{pid} — {esc(porder['product_name'])}</b>\n"
            f"{label2}: {esc(porder['target'])}\n"
            f"Harga: {rp(porder['sell_price'])}\n"
            f"Bayar TEPAT: <b>{rp(expected)}</b> (kode unik {code})\n\n"
            f"Cara bayar: {label} (QR dikirim di bawah).",
            reply_markup=None)
        caption = (
            f"<b>PPOB #{pid} — {esc(porder['product_name'])}</b>\n"
            f"{label2}: <b>{esc(porder['target'])}</b>\n"
            f"Harga: <b>{rp(porder['sell_price'])}</b>\n"
            f"Bayar TEPAT: <b>{rp(expected)}</b> "
            f"(termasuk kode unik {code})\n\n"
            f"Bayar dengan scan {label} di atas.\n"
            "Setelah bayar, langsung kirim foto bukti bayar ke chat ini.")
        kb = keyboard([
            [btn("❌ Batalkan Pesanan", f"ppcancel:{pid}")],
        ])
        res = self.tg.send_photo(chat_id, photo_path=qr_path,
                                 caption=caption, reply_markup=kb)
        if not res.get("ok"):
            self.store.set_ppob_status(pid, "cancelled")
            self.tg.send_message(
                chat_id, "Gagal mengirim QR. Coba lagi atau hubungi admin.")
            return
        self.tg.answer_callback(query["id"], "Silakan bayar via " + label + ".")

    def on_ppob_pay_manual(self, query, pid, mid):
        """Bayar PPOB pakai transfer manual (DANA/bank): instruksi
        nomor + nama + nominal berkode unik, lalu bukti via foto —
        jalur bukti/OCR/admin SAMA PERSIS seperti QRIS (status
        awaiting_proof, pay_method = id metode, pay_code +
        expected_amount seperti biasa)."""
        chat_id = query["message"]["chat"]["id"]
        self.store.clear_state(chat_id)
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Pesanan sudah {STATUS_LABEL.get(porder['status'])}.")
            return
        if not porder.get("target"):
            self.tg.answer_callback(query["id"], "Nomor tujuan belum diisi.")
            return
        method = self._manual_method(mid)
        if not method or not method.get("active"):
            self.tg.answer_callback(
                query["id"], "Metode transfer ini sudah tidak aktif.")
            self.tg.send_message(
                chat_id,
                "Metode transfer itu sudah tidak aktif. Pilih cara "
                "bayar lain.")
            self._show_ppob_payment_choices(chat_id, pid)
            return
        code = porder.get("pay_code")
        expected = porder.get("expected_amount")
        if not code or not expected:
            code = self._new_pay_code(porder["sell_price"])
            expected = porder["sell_price"] + code
        self.store.set_ppob_status(pid, "awaiting_proof",
                                   pay_method=mid, pay_code=code,
                                   expected_amount=expected)
        self.store.set_state(chat_id, "ppob_awaiting_proof", pid)
        group = ppob_group(porder.get("category"))
        label = "Nomor meter" if group == "pln" else "Nomor tujuan"
        self.tg.edit_text(
            chat_id, query["message"]["message_id"],
            f"<b>PPOB #{pid} — {esc(porder['product_name'])}</b>\n"
            f"{label}: {esc(porder['target'])}\n"
            f"Harga: {rp(porder['sell_price'])}\n"
            f"Transfer TEPAT: <b>{rp(expected)}</b> (kode unik {code})\n"
            f"ke {esc(method['label'])} "
            f"<code>{esc(method['number'])}</code> "
            f"a.n. {esc(method['name'] or '-')}\n\n"
            "Setelah transfer, langsung kirim foto bukti bayar "
            "ke chat ini.",
            reply_markup=None)
        caption = (
            f"<b>PPOB #{pid} — {esc(porder['product_name'])}</b>\n"
            f"{label}: <b>{esc(porder['target'])}</b>\n"
            f"Harga: <b>{rp(porder['sell_price'])}</b>\n"
            f"Transfer TEPAT: <b>{rp(expected)}</b> "
            f"(termasuk kode unik {code})\n"
            f"ke {esc(method['label'])} "
            f"<code>{esc(method['number'])}</code>\n"
            f"a.n. <b>{esc(method['name'] or '-')}</b>\n\n"
            "Transfer tepat sampai digit terakhir (kode unik membedakan "
            "pembayaranmu). Setelah transfer, langsung kirim foto "
            "bukti bayar ke chat ini.")
        kb = keyboard([
            [btn("❌ Batalkan Pesanan", f"ppcancel:{pid}")],
        ])
        self.tg.send_message(chat_id, caption, reply_markup=kb)
        self.tg.answer_callback(
            query["id"], "Silakan transfer ke " + method["label"] + ".")

    def on_ppob_photo(self, message, pid):
        chat_id = message["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["status"] != "awaiting_proof":
            self.store.clear_state(chat_id)
            self.tg.send_message(
                chat_id,
                "Pesanan ini sudah tidak menunggu bukti bayar. "
                "Ketik /ppob.")
            return
        photos = message.get("photo") or []
        if not photos:
            self.tg.send_message(chat_id, "Kirim foto bukti bayar (gambar).")
            return
        file_id = photos[-1]["file_id"]
        fps, img_data = self._proof_fingerprints(photos[-1])
        clash = self._proof_reuse(fps, "ppob", pid)
        if clash:
            log.warning("Bukti PPOB #%s ditolak: sidik dipakai %s #%s",
                        pid, clash["kind"], clash["ref_id"])
            self.log_event(
                "proof",
                "Bukti bayar PPOB #" + str(pid) + " ditolak — foto "
                "sudah dipakai " + clash["kind"] + " #"
                + str(clash["ref_id"]))
            self.tg.send_message(chat_id, self._reuse_message(clash))
            return
        self._record_proof(fps, "ppob", pid, chat_id)
        expected = porder.get("expected_amount")
        ocr_ok = bool(self.auto_verify and expected
                      and self._ocr_matches(expected, img_data))
        self.store.set_ppob_status(pid, "pending_confirm",
                                   proof_file_id=file_id,
                                   ocr_verified=1 if ocr_ok else 0)
        self.store.clear_state(chat_id)
        if ocr_ok:
            log.info("OCR PPOB #%s: nominal %s cocok — tombol Sudah "
                     "Bayar dikirim ke pembeli", pid, rp(expected))
            self.log_event(
                "proof",
                "Bukti bayar PPOB #" + str(pid) + " diterima — OCR "
                "cocok " + rp(expected) + " ("
                + self._who(chat_id, porder.get("buyer_username"))
                + ")")
            self.tg.send_message(
                chat_id,
                f"✅ Bukti bayar PPOB #{pid} diterima — nominal "
                f"{rp(expected)} cocok (kode unik "
                f"{porder.get('pay_code')}).\n"
                "Ketuk tombol di bawah untuk proses transaksi.",
                reply_markup=keyboard([[btn(
                    "✅ Saya Sudah Bayar", f"ppaid:{pid}")]]))
            return
        ocr_note = ""
        if self.auto_verify and expected:
            ocr_note = (
                f"⚠️ OCR tidak menemukan nominal {rp(expected)} di "
                "struk ini — cek manual.\n")
        self.log_event(
            "proof",
            "Bukti bayar PPOB #" + str(pid) + " diterima — OCR "
            "tidak cocok, diteruskan ke admin ("
            + self._who(chat_id, porder.get("buyer_username")) + ")")
        self.tg.send_message(
            chat_id,
            f"Bukti bayar PPOB #{pid} diterima. Menunggu konfirmasi "
            "admin, mohon tunggu.")
        if not self.admin_id:
            log.error("admin_chat_id belum diisi — bukti PPOB #%s tidak "
                      "diteruskan ke admin.", pid)
            return
        code = porder.get("pay_code")
        exact = ""
        if code and expected:
            exact = (
                f"Jumlah yang harus dibayar: <b>{rp(expected)}</b> "
                f"(kode unik {code}) — cek nominal di struk harus sama "
                f"persis.\n")
        caption = (
            f"<b>Bukti bayar PPOB #{pid}</b>\n"
            f"Pembeli: {esc(porder.get('buyer_username') or '')} "
            f"(<code>{chat_id}</code>)\n"
            f"Produk: {esc(porder['product_name'])}\n"
            f"Cara bayar: <b>{esc(self._pay_method_text(porder))}</b>\n"
            f"Tujuan: <code>{esc(porder['target'])}</code>"
            f"{self._ppob_name_suffix(porder)}\n"
            f"Harga jual: {rp(porder['sell_price'])} "
            f"(modal {rp(porder['modal_price'])})\n"
            f"{exact}"
            f"{ocr_note}\n"
            "Ketuk ✅ untuk proses transaksi DigiFlazz, ❌ untuk menolak.")
        kb = keyboard([[
            btn("✅ Konfirmasi", f"pconfirm:{pid}"),
            btn("❌ Tolak", f"preject:{pid}"),
        ]])
        self.tg.send_photo(self.admin_id, file_id=file_id,
                           caption=caption, reply_markup=kb)

    def on_ppob_paid(self, query, pid):
        """Tombol "Saya Sudah Bayar" (PPOB): pending_confirm +
        ocr_verified=1 -> proses transaksi; pending_confirm +
        ocr_verified=0 -> tolak (menunggu admin); pending_payment
        -> minta foto bukti."""
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        status = porder["status"]
        if status == "confirmed":
            self.tg.answer_callback(query["id"], "Pesanan sudah diproses.")
            return
        if status == "pending_confirm":
            if porder.get("ocr_verified"):
                self.tg.answer_callback(query["id"], "Memproses transaksi...")
                self._buyer_fulfill_ppob(query, pid)
                return
            self.tg.answer_callback(
                query["id"], "Bukti kamu sedang menunggu konfirmasi admin.")
            self.tg.send_message(
                chat_id,
                f"Bukti bayar PPOB #{pid} sedang menunggu konfirmasi "
                "admin. Mohon tunggu.")
            return
        if status != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Pesanan sudah {STATUS_LABEL.get(status)}.")
            return
        self.store.set_ppob_status(pid, "awaiting_proof")
        self.store.set_state(chat_id, "ppob_awaiting_proof", pid)
        lines = [f"<b>PPOB #{pid} — {esc(porder['product_name'])}</b>",
                 f"Harga: {rp(porder['sell_price'])}"]
        if porder.get("pay_code") and porder.get("expected_amount"):
            lines.append(
                f"Bayar tepat <b>{rp(porder['expected_amount'])}</b> "
                f"(kode unik {porder['pay_code']}).")
        lines.append("")
        lines.append(
            "Silakan kirim <b>foto bukti pembayaran</b> ke chat ini.")
        self.tg.edit_text(
            chat_id, query["message"]["message_id"], "\n".join(lines),
            reply_markup=None)
        self.tg.answer_callback(query["id"], "Kirim foto bukti bayar.")

    def _buyer_fulfill_ppob(self, query, pid):
        """Pembeli menekan "Saya Sudah Bayar" setelah bukti
        terverifikasi OCR — proses transaksi tanpa admin."""
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder:
            return
        status, msg = self._fulfill_ppob(
            pid, f"✅ <b>Pembayaran PPOB #{pid} terverifikasi!</b>",
            porder.get("pay_method") or "qris")
        if status == "already":
            self.tg.answer_callback(query["id"], "Pesanan sudah diproses.")
            return
        self._ppob_pay_result(query, pid, status, msg)
        if status == "ok" and self.admin_id:
            self.tg.send_message(
                self.admin_id,
                f"✅ PPOB #{pid} dibayar pembeli "
                f"({esc(porder.get('buyer_username') or '')}) — "
                f"{esc(self._pay_method_text(porder))}, OCR cocok "
                f"{rp(porder.get('expected_amount'))} — transaksi "
                "DigiFlazz berhasil."
                f"{self._ppob_name_suffix(porder)}")
        log.info("PPOB #%s diproses via tombol Sudah Bayar pembeli", pid)

    def _ppob_pay_result(self, query, pid, status, msg):
        """Edit pesan tombol bayar sesuai hasil _fulfill_ppob."""
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        name = porder["product_name"] if porder else ""
        if status == "ok":
            text = (f"<b>PPOB #{pid} — {esc(name)}</b>\n"
                    "✅ Berhasil! Token/SN dikirim di bawah.")
            self.tg.answer_callback(query["id"], "Berhasil.")
        elif status == "processing":
            text = (f"<b>PPOB #{pid} — {esc(name)}</b>\n"
                    "⏳ Transaksi sedang diproses di DigiFlazz. "
                    "Token/SN akan dikirim begitu selesai.")
            self.tg.answer_callback(query["id"], "Sedang diproses.")
        elif status == "unknown":
            text = (f"<b>PPOB #{pid} — {esc(name)}</b>\n"
                    "⏳ Status transaksi belum bisa dipastikan — admin "
                    "akan memeriksa manual. Jangan beli ulang dulu.")
            self.tg.answer_callback(query["id"],
                                    "Menunggu konfirmasi admin.")
        elif status in ("already", "wrong-status"):
            text = (f"<b>PPOB #{pid} — {esc(name)}</b>\n"
                    "Pesanan sudah diproses.")
            self.tg.answer_callback(query["id"], "Sudah diproses.")
        else:
            text = (f"<b>PPOB #{pid} — {esc(name)}</b>\n"
                    f"❌ Gagal: {esc(msg)}\n"
                    "Uang sudah dikembalikan ke saldo bot kamu.")
            self.tg.answer_callback(query["id"],
                                    "Gagal — uang dikembalikan.")
        self.tg.edit_text(chat_id, query["message"]["message_id"],
                          text, reply_markup=None)

    def on_ppob_cancel(self, query, pid):
        chat_id = query["message"]["chat"]["id"]
        porder = self.store.get_ppob_order(pid)
        if not porder or porder["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] in ("confirmed", "rejected", "refunded"):
            self.tg.answer_callback(query["id"], "Pesanan sudah diproses.")
            return
        self.store.set_ppob_status(pid, "cancelled")
        self.store.clear_state(chat_id)
        try:
            self.tg.delete_message(
                chat_id, query["message"]["message_id"])
        except Exception:
            log.warning("Gagal hapus pesan batal PPOB #%s", pid)
        self._send_main_menu(chat_id)
        self.tg.answer_callback(query["id"], "Pesanan dibatalkan.")

    def on_ppob_confirm(self, query, pid):
        admin_chat = query["message"]["chat"]["id"]
        if query["from"]["id"] != self.admin_id:
            self.tg.answer_callback(query["id"], "Hanya admin.")
            return
        porder = self.store.get_ppob_order(pid)
        if not porder:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] == "confirmed":
            self.tg.answer_callback(query["id"], "Sudah diproses.")
            return
        if porder["status"] != "pending_confirm":
            self.tg.answer_callback(
                query["id"],
                f"Status pesanan: {STATUS_LABEL.get(porder['status'])}.")
            return
        self.tg.answer_callback(query["id"], "Memproses transaksi...")
        status, msg = self._fulfill_ppob(
            pid, f"✅ <b>Pembayaran PPOB #{pid} dikonfirmasi!</b>",
            porder.get("pay_method") or "qris")
        if status == "ok":
            self.tg.edit_caption(
                admin_chat, query["message"]["message_id"],
                query["message"].get("caption", "") +
                "\n\n✅ <b>Dikonfirmasi — transaksi DigiFlazz berhasil, "
                "SN terkirim ke pembeli.</b>",
                reply_markup=None)
        elif status == "processing":
            self.tg.edit_caption(
                admin_chat, query["message"]["message_id"],
                query["message"].get("caption", "") +
                "\n\n⏳ <b>Dikonfirmasi — transaksi masih Pending di "
                "DigiFlazz, bot akan cek berkala.</b>",
                reply_markup=None)
        elif status == "unknown":
            self.tg.send_message(
                admin_chat,
                f"⚠️ PPOB #{pid}: status transaksi tidak bisa dipastikan "
                "(timeout). Bot akan cek berkala dengan ref_id yang sama "
                "— JANGAN kirim transaksi baru manual.")
        else:
            self.tg.send_message(
                admin_chat,
                f"❌ PPOB #{pid} gagal: {esc(msg)}\n"
                "Uang pembeli sudah dikembalikan ke saldo bot.")

    def on_ppob_reject(self, query, pid):
        admin_chat = query["message"]["chat"]["id"]
        if query["from"]["id"] != self.admin_id:
            self.tg.answer_callback(query["id"], "Hanya admin.")
            return
        porder = self.store.get_ppob_order(pid)
        if not porder:
            self.tg.answer_callback(query["id"], "Pesanan tidak ditemukan.")
            return
        if porder["status"] in ("confirmed", "rejected"):
            self.tg.answer_callback(query["id"], "Pesanan sudah diproses.")
            return
        self.store.set_ppob_status(pid, "rejected")
        self.log_event(
            "ppob",
            "PPOB #" + str(pid) + " ditolak admin ("
            + porder["product_name"] + " "
            + rp(porder["sell_price"]) + ", "
            + self._who(porder["buyer_chat_id"],
                        porder.get("buyer_username")) + ")")
        self.tg.edit_caption(
            admin_chat, query["message"]["message_id"],
            query["message"].get("caption", "") +
            "\n\n❌ <b>Ditolak admin.</b>",
            reply_markup=None)
        self.tg.send_message(
            porder["buyer_chat_id"],
            f"❌ Pembayaran PPOB #{pid} ditolak admin.\n"
            "Bila merasa ini keliru, hubungi admin dan kirim ulang "
            "bukti bayar yang benar.")
        self.tg.answer_callback(query["id"], "Pesanan ditolak.")

    # -- inti transaksi PPOB (pengaman uang) ---------------------------
    def _fulfill_ppob(self, pid, header, via):
        """Inti transaksi PPOB untuk order yang sudah lunas (saldo:
        pending_payment; QRIS/transfer: pending_confirm). Kembalikan
        (status, pesan): 'ok', 'processing', 'unknown', 'error'
        (uang sudah dikembalikan), 'already' / 'wrong-status'.
        Aturan uang: kirim transaksi HANYA bila deposit DigiFlazz
        cukup; bila DigiFlazz Gagal / deposit tidak cukup / API
        menolak -> uang kembali ke saldo bot pembeli. Bila status
        tidak diketahui (timeout) -> cek status sekali dengan ref_id
        yang sama; bila masih tidak diketahui -> status 'unknown'
        (TANPA refund — uang mungkin sudah terpotong di DigiFlazz),
        admin diberitahu untuk cek manual."""
        porder = self.store.get_ppob_order(pid)
        if not porder:
            return "error", "Pesanan PPOB tidak ditemukan."
        if porder["status"] == "confirmed":
            return "already", "Sudah diproses."
        want = "pending_payment" if via == "saldo" else "pending_confirm"
        if porder["status"] != want:
            return "wrong-status", (
                f"Status pesanan: "
                f"{STATUS_LABEL.get(porder['status'])}.")
        if not self.ppob_enabled:
            self._ppob_refund(
                porder, "PPOB nonaktif (kredensial DigiFlazz belum "
                "lengkap — perlu username + Production Key).")
            return "error", "PPOB nonaktif."
        # 1) Cek deposit dulu — jangan kirim bila modal tidak cukup.
        try:
            deposit = self.digiflazz.cek_saldo()
        except DigiflazzError as e:
            if e.kind == "ip":
                self._ppob_refund(
                    porder, "IP server belum di-whitelist di DigiFlazz.")
                if self.admin_id:
                    self.tg.send_message(
                        self.admin_id,
                        f"⚠️ PPOB #{pid}: IP server belum di-whitelist di "
                        "DigiFlazz — tambahkan IP VPS di dashboard "
                        "DigiFlazz. Uang pembeli sudah dikembalikan ke "
                        "saldo bot.")
                return "error", "IP server belum di-whitelist di DigiFlazz."
            self._ppob_refund(
                porder, f"Tidak bisa cek deposit DigiFlazz: {e.message}")
            return "error", (
                f"Tidak bisa cek deposit DigiFlazz: {e.message}")
        if deposit < porder["modal_price"]:
            self._ppob_refund(porder, "Deposit DigiFlazz tidak cukup.")
            if self.admin_id:
                self.tg.send_message(
                    self.admin_id,
                    f"⚠️ PPOB #{pid} ({esc(porder['product_name'])} ke "
                    f"{esc(porder['target'])}"
                    f"{self._ppob_name_suffix(porder)}): deposit DigiFlazz "
                    f"{rp(deposit)} < modal {rp(porder['modal_price'])} — "
                    "transaksi TIDAK dikirim. Uang pembeli dikembalikan "
                    "ke saldo bot. Isi deposit DigiFlazz dulu.")
            return "error", "Deposit DigiFlazz tidak cukup."
        # 2) Kirim transaksi (sekali saja, ref_id unik).
        try:
            data = self.digiflazz.transaksi(
                porder["sku"], porder["target"], porder["ref_id"])
        except DigiflazzError as e:
            if e.kind == "network":
                return self._ppob_resolve_unknown(porder, header)
            if e.kind == "ip":
                self._ppob_refund(
                    porder, "IP server belum di-whitelist di DigiFlazz.")
                if self.admin_id:
                    self.tg.send_message(
                        self.admin_id,
                        f"⚠️ PPOB #{pid}: IP server belum di-whitelist di "
                        "DigiFlazz — tambahkan IP VPS di dashboard "
                        "DigiFlazz. Uang pembeli sudah dikembalikan ke "
                        "saldo bot.")
                return "error", "IP server belum di-whitelist di DigiFlazz."
            self._ppob_refund(porder, f"DigiFlazz menolak: {e.message}")
            return "error", f"DigiFlazz menolak: {e.message}"
        return self._ppob_apply_result(porder, data, header)

    def _ppob_apply_result(self, porder, data, header):
        """Terapkan hasil transaksi DigiFlazz (Sukses/Gagal/Pending)."""
        pid = porder["id"]
        status = (data.get("status") or "").strip()
        if status == "Sukses":
            self._ppob_deliver_success(porder, data, header)
            return "ok", "Transaksi berhasil."
        if status == "Gagal":
            self._ppob_refund(
                porder,
                f"DigiFlazz: {data.get('message') or 'Transaksi Gagal'}")
            return "error", data.get("message") or "Transaksi Gagal"
        if status == "Pending":
            self.store.set_ppob_status(
                pid, "processing",
                digiflazz_message=data.get("message") or "Pending")
            self.tg.send_message(
                porder["buyer_chat_id"],
                f"⏳ PPOB #{pid} ({esc(porder['product_name'])} ke "
                f"{esc(porder['target'])}) sedang diproses di DigiFlazz. "
                "Token/SN akan dikirim begitu selesai — jangan beli "
                "ulang dulu.")
            log.info("PPOB #%s Pending di DigiFlazz — masuk antrean cek "
                     "berkala", pid)
            return "processing", "Transaksi Pending."
        # Status tidak dikenal dari DigiFlazz -> perlakukan seperti unknown.
        return self._ppob_resolve_unknown(porder, header)

    def _ppob_resolve_unknown(self, porder, header):
        """Status transaksi tidak diketahui (timeout / respons aneh):
        cek status SEKALI dengan ref_id yang sama. Bila hasilnya
        Sukses/Gagal, terapkan. Bila masih tidak diketahui -> status
        'unknown' TANPA refund (uang mungkin sudah terpotong di
        DigiFlazz) + beri tahu pembeli dan admin."""
        pid = porder["id"]
        try:
            data = self.digiflazz.cek_status(
                porder["sku"], porder["target"], porder["ref_id"])
        except DigiflazzError as e:
            log.warning("PPOB #%s cek status gagal (%s): %s",
                        pid, e.kind, e.message)
            data = None
        if data is not None:
            status = (data.get("status") or "").strip()
            if status in ("Sukses", "Gagal", "Pending"):
                return self._ppob_apply_result(porder, data, header)
        self.store.set_ppob_status(
            pid, "unknown",
            digiflazz_message="Status tidak diketahui (timeout).")
        self.tg.send_message(
            porder["buyer_chat_id"],
            f"⏳ PPOB #{pid} ({esc(porder['product_name'])} ke "
            f"{esc(porder['target'])}) — status transaksi belum bisa "
            "dipastikan. Admin akan memeriksa manual. Jangan beli "
            "ulang dulu ya.")
        if self.admin_id:
            self.tg.send_message(
                self.admin_id,
                f"⚠️ PPOB #{pid} ({esc(porder['product_name'])} ke "
                f"{esc(porder['target'])}, ref {esc(porder['ref_id'])}): "
                "status TIDAK DIKETAHUI (timeout saat kirim/cek). JANGAN "
                "kirim transaksi baru — cek manual di dashboard "
                "DigiFlazz / laporan transaksi prepaid. Uang pembeli "
                "BELUM dikembalikan (mungkin sudah terpotong di "
                "DigiFlazz).")
        log.warning("PPOB #%s status unknown (ref %s)", pid,
                    porder["ref_id"])
        self.log_event(
            "ppob",
            "PPOB #" + str(pid) + " status tidak diketahui "
            "(timeout) — perlu cek manual ("
            + porder["product_name"] + " ke " + porder["target"]
            + ", " + self._who(porder["buyer_chat_id"],
                               porder.get("buyer_username")) + ")")
        return "unknown", "Status tidak diketahui."

    def _ppob_refund(self, porder, reason):
        """Kembalikan harga jual ke saldo bot pembeli + tandai refunded
        + beri tahu pembeli dan admin. Dipakai bila transaksi dipastikan
        TIDAK terjadi / gagal di DigiFlazz."""
        pid = porder["id"]
        self.store.add_balance(porder["buyer_chat_id"],
                               porder["sell_price"])
        self.store.set_ppob_status(pid, "refunded",
                                   digiflazz_message=reason)
        new_bal = self.store.get_balance(porder["buyer_chat_id"])
        self.tg.send_message(
            porder["buyer_chat_id"],
            f"❌ PPOB #{pid} ({esc(porder['product_name'])} ke "
            f"{esc(porder['target'])}) gagal: {esc(reason)}\n"
            f"Uang {rp(porder['sell_price'])} sudah dikembalikan ke "
            f"saldo bot kamu (saldo sekarang {rp(new_bal)}).")
        if self.admin_id:
            self.tg.send_message(
                self.admin_id,
                f"❌ PPOB #{pid} gagal ({esc(reason)})"
                f"{self._ppob_name_suffix(porder)}. Uang pembeli "
                f"({esc(porder.get('buyer_username') or '')}) "
                f"dikembalikan ke saldo bot {rp(porder['sell_price'])}.")
        log.info("PPOB #%s gagal — refund %s ke %s (%s)",
                 pid, porder["sell_price"], porder["buyer_chat_id"], reason)
        reason_txt = str(reason)[:120]
        self.log_event(
            "ppob",
            "PPOB #" + str(pid) + " gagal — refund "
            + rp(porder["sell_price"]) + " ke saldo "
            + self._who(porder["buyer_chat_id"],
                        porder.get("buyer_username"))
            + " (" + porder["product_name"] + " ke "
            + porder["target"] + ": " + reason_txt + ")")

    def _ppob_deliver_success(self, porder, data, header=None):
        """Tandai confirmed + kirim SN/token ke pembeli."""
        pid = porder["id"]
        sn = str(data.get("sn") or "").strip()
        self.store.set_ppob_status(
            pid, "confirmed", sn=sn,
            digiflazz_message=data.get("message") or "Sukses")
        if not header:
            header = f"✅ <b>PPOB #{pid} berhasil!</b>"
        group = ppob_group(porder.get("category"))
        label = "Nomor meter" if group == "pln" else "Nomor tujuan"
        name_line = ""
        if group == "pln" and (porder.get("customer_name") or "").strip():
            name_line = (f"\nNama pelanggan: "
                         f"{esc(porder['customer_name'])}")
        if group == "pln":
            sn_block = (
                f"\n\n⚡ <b>Token listrik kamu (20 digit):</b>\n"
                f"<code>{esc(sn)}</code>\n"
                "Masukkan token di atas ke meteran listrik."
                ) if sn else ""
        else:
            sn_block = f"\nSN: <code>{esc(sn)}</code>" if sn else ""
        self.tg.send_message(
            porder["buyer_chat_id"],
            f"{header}\n"
            f"Produk: {esc(porder['product_name'])}\n"
            f"{label}: <code>{esc(porder['target'])}</code>{name_line}\n"
            f"Harga: {rp(porder['sell_price'])}"
            f"{sn_block}")
        log.info("PPOB #%s Sukses — SN terkirim ke %s",
                 pid, porder["buyer_chat_id"])
        self.log_event(
            "ppob",
            "PPOB #" + str(pid) + " sukses: "
            + porder["product_name"] + " " + rp(porder["sell_price"])
            + " ke " + porder["target"] + " ("
            + self._who(porder["buyer_chat_id"],
                        porder.get("buyer_username")) + ")")

    # -- pemeriksa PPOB Pending/unknown (thread latar) -----------------
    def poll_ppob_processing(self):
        """Satu putaran pemeriksa: cek status order PPOB yang
        processing/unknown dan masih dalam jendela (maks 10 menit
        sejak dibuat). Order yang lewat jendela dan masih belum jelas
        -> beri tahu pembeli + admin sekali (stale_notified) dan
        ubah processing -> unknown (jangan kirim transaksi baru).
        Dipakai thread pemeriksa dan langsung oleh tes."""
        if not self.ppob_enabled:
            return
        cutoff = now_ms() - self.ppob_check_max_age * 1000
        for porder in self.store.ppob_pending_for_check(cutoff):
            pid = porder["id"]
            try:
                data = self.digiflazz.cek_status(
                    porder["sku"], porder["target"], porder["ref_id"])
            except DigiflazzError as e:
                log.warning("PPOB #%s cek berkala gagal (%s): %s",
                            pid, e.kind, e.message)
                continue
            status = (data.get("status") or "").strip()
            if status == "Sukses":
                self._ppob_deliver_success(porder, data)
            elif status == "Gagal":
                self._ppob_refund(
                    porder,
                    f"DigiFlazz: {data.get('message') or 'Transaksi Gagal'}")
            elif status == "Pending":
                continue
            else:
                log.warning("PPOB #%s cek berkala: status tidak dikenal %r",
                            pid, status)
        for porder in self.store.ppob_stale_orders(cutoff):
            pid = porder["id"]
            self.store.set_ppob_status(
                pid,
                "unknown" if porder["status"] == "processing"
                else porder["status"],
                stale_notified=1)
            self.log_event(
                "ppob",
                "PPOB #" + str(pid) + " masih belum jelas setelah "
                "10 menit — perlu cek manual ("
                + porder["product_name"] + " ke "
                + porder["target"] + ")")
            self.tg.send_message(
                porder["buyer_chat_id"],
                f"⏳ PPOB #{pid} ({esc(porder['product_name'])} ke "
                f"{esc(porder['target'])}) masih belum jelas statusnya "
                "setelah 10 menit. Admin akan memeriksa manual di "
                "DigiFlazz — jangan beli ulang dulu ya.")
            if self.admin_id:
                self.tg.send_message(
                    self.admin_id,
                    f"⚠️ PPOB #{pid} ({esc(porder['product_name'])} ke "
                    f"{esc(porder['target'])}"
                    f"{self._ppob_name_suffix(porder)}, ref "
                    f"{esc(porder['ref_id'])}): masih Pending/tidak "
                    "diketahui setelah 10 menit. Cek manual di dashboard "
                    "DigiFlazz.")
            log.warning("PPOB #%s basi setelah 10 menit — perlu cek manual",
                        pid)

    def _ppob_checker_loop(self):
        """Thread daemon: cek berkala order PPOB Pending/unknown."""
        while True:
            try:
                self.poll_ppob_processing()
            except Exception:
                log.exception("Pemeriksa PPOB gagal")
            time.sleep(self.ppob_check_interval)

    # -- cek status order (/cekstatus) ----------------------------------
    def cmd_cekstatus(self, chat_id, args, is_admin=False):
        """Pembeli/admin: /cekstatus <ref_id> — cek status order PPOB
        (kirim ulang transaksi dengan ref_id SAMA, maks 1 menit
        sekali per order). Pembeli hanya boleh cek order miliknya;
        admin boleh cek order siapa saja. Order yang belum dikirim
        ke DigiFlazz (belum bayar) atau sudah final (Sukses/Gagal/
        refund) dilaporkan dari DB tanpa panggil API."""
        if not args:
            self.tg.send_message(
                chat_id,
                "Cara pakai: <code>/cekstatus &lt;ref_id&gt;</code>\n"
                "Contoh: <code>/cekstatus PPOB12-ab12cd34</code>\n"
                "ref_id tampil di layar bayar dan di /pesanan.")
            return
        ref_id = args[0].strip()
        porder = self.store.get_ppob_order_by_ref(ref_id)
        if not porder:
            self.tg.send_message(
                chat_id, "Order dengan ref_id itu tidak ditemukan.")
            return
        if not is_admin and porder["buyer_chat_id"] != chat_id:
            self.tg.send_message(
                chat_id, "Order dengan ref_id itu tidak ditemukan.")
            return
        pid = porder["id"]
        status = porder["status"]
        if status in ("confirmed", "refunded"):
            sn_line = ""
            if porder.get("sn"):
                sn_line = f"\nSN/Token: <code>{esc(porder['sn'])}</code>"
            self.tg.send_message(
                chat_id,
                f"PPOB #{pid} — {esc(porder['product_name'])} ke "
                f"{esc(porder['target'])}\n"
                f"Status: <b>{STATUS_LABEL.get(status, status)}</b>"
                f"{sn_line}")
            return
        if status in ("rejected", "cancelled", "failed"):
            self.tg.send_message(
                chat_id,
                f"PPOB #{pid} — {esc(porder['product_name'])} ke "
                f"{esc(porder['target'])}\n"
                f"Status: <b>{STATUS_LABEL.get(status, status)}</b>")
            return
        if status in ("pending_payment", "awaiting_proof",
                      "pending_confirm"):
            self.tg.send_message(
                chat_id,
                f"PPOB #{pid} — {esc(porder['product_name'])} ke "
                f"{esc(porder['target'])}\n"
                f"Status: <b>{STATUS_LABEL.get(status, status)}</b>\n"
                "Transaksi belum dikirim ke DigiFlazz — selesaikan "
                "dulu pembayarannya.")
            return
        # processing / unknown: cek ke DigiFlazz (maks 1 menit sekali).
        left = 60000 - (now_ms() - int(porder.get("last_check_at") or 0))
        if left > 0:
            self.tg.send_message(
                chat_id,
                f"PPOB #{pid} — {esc(porder['product_name'])}\n"
                f"Status: <b>{STATUS_LABEL.get(status, status)}</b>\n"
                f"Cek status ke DigiFlazz baru bisa lagi dalam "
                f"{left // 1000 + 1} detik (maks 1 menit sekali).")
            return
        if not self.ppob_enabled:
            self.tg.send_message(
                chat_id, "PPOB belum diaktifkan — hubungi admin.")
            return
        self.store.set_ppob_status(pid, status,
                                   last_check_at=now_ms())
        try:
            data = self.digiflazz.cek_status(
                porder["sku"], porder["target"], porder["ref_id"])
        except DigiflazzError as e:
            log.warning("PPOB #%s /cekstatus gagal (%s): %s",
                        pid, e.kind, e.message)
            self.tg.send_message(
                chat_id,
                f"PPOB #{pid} — {esc(porder['product_name'])}\n"
                f"Status: <b>{STATUS_LABEL.get(status, status)}</b>\n"
                f"Gagal cek ke DigiFlazz: {esc(e.message)}")
            return
        fresh = self.store.get_ppob_order(pid)
        if not fresh:
            return
        st = (data.get("status") or "").strip()
        if st in ("Sukses", "Gagal", "Pending"):
            self._ppob_apply_result(
                fresh, data, f"✅ <b>PPOB #{pid} berhasil!</b>")
            after = self.store.get_ppob_order(pid)
            sn_line = ""
            if after and after.get("sn"):
                sn_line = f"\nSN/Token: <code>{esc(after['sn'])}</code>"
            self.tg.send_message(
                chat_id,
                f"PPOB #{pid} — {esc(porder['product_name'])}\n"
                f"Status terbaru: <b>"
                f"{STATUS_LABEL.get(after['status'], after['status']) if after else st}</b>"
                f"{sn_line}")
            return
        self.tg.send_message(
            chat_id,
            f"PPOB #{pid} — {esc(porder['product_name'])}\n"
            f"Status: <b>{STATUS_LABEL.get(status, status)}</b>\n"
            "DigiFlazz belum memberi jawaban yang jelas — admin akan "
            "memeriksa manual. Jangan beli ulang dulu.")

    # -- perintah admin PPOB ---------------------------------------------
    def cmd_ppob_sync(self, chat_id):
        if chat_id != self.admin_id:
            self.tg.send_message(chat_id, "Perintah ini khusus admin.")
            return
        if not self.ppob_enabled:
            self.tg.send_message(
                chat_id,
                "PPOB belum diaktifkan — isi username + Production "
                "Key DigiFlazz di config.json lalu restart bot.")
            return
        self.tg.send_message(chat_id, "⏳ Mengambil katalog dari DigiFlazz...")
        try:
            items = self.digiflazz.daftar_harga("prepaid")
        except DigiflazzError as e:
            if e.kind == "ip":
                self.tg.send_message(
                    chat_id,
                    "❌ IP server belum di-whitelist di DigiFlazz — "
                    "tambahkan IP VPS di dashboard DigiFlazz "
                    "(menu Pengaturan / API), lalu coba lagi.")
            elif e.kind == "network":
                self.tg.send_message(
                    chat_id,
                    f"❌ Tidak bisa menghubungi DigiFlazz: {esc(e.message)}")
            else:
                self.tg.send_message(
                    chat_id, f"❌ DigiFlazz menolak: {esc(e.message)}")
            return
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
            self.store.upsert_ppob_product(
                sku, str(it.get("product_name") or sku),
                str(it.get("category") or ""), str(it.get("brand") or ""),
                price, is_active)
            if is_active:
                active += 1
                g = ppob_group(it.get("category"))
                if g in groups:
                    groups[g] += 1
        self.store.meta_set("ppob_sync_at", str(now_ms()))
        self.tg.send_message(
            chat_id,
            f"✅ Katalog PPOB diperbarui dari DigiFlazz.\n"
            f"Total produk: {len(items)} • Aktif dijual: {active}\n"
            f"Pulsa: {groups['pulsa']} • Paket Data: {groups['data']} • "
            f"Token PLN: {groups['pln']}\n"
            f"Sync: {fmt_wib(now_ms())} WIB.")
        log.info("PPOB sync: %s produk, %s aktif", len(items), active)

    def cmd_ppob_saldo(self, chat_id):
        if chat_id != self.admin_id:
            self.tg.send_message(chat_id, "Perintah ini khusus admin.")
            return
        if not self.ppob_enabled:
            self.tg.send_message(
                chat_id,
                "PPOB belum diaktifkan — isi username + Production "
                "Key DigiFlazz di config.json lalu restart bot.")
            return
        try:
            deposit = self.digiflazz.cek_saldo()
        except DigiflazzError as e:
            if e.kind == "ip":
                self.tg.send_message(
                    chat_id,
                    "❌ IP server belum di-whitelist di DigiFlazz — "
                    "tambahkan IP VPS di dashboard DigiFlazz.")
            else:
                self.tg.send_message(
                    chat_id, f"❌ Gagal cek deposit: {esc(e.message)}")
            return
        today = self.store.ppob_today_summary()
        self.tg.send_message(
            chat_id,
            f"💰 <b>Deposit DigiFlazz: {rp(deposit)}</b>\n\n"
            f"Penjualan PPOB hari ini: {today['count']} transaksi\n"
            f"Pemasukan: {rp(today['sell_sum'])} • Modal: "
            f"{rp(today['modal_sum'])} • Profit: {rp(today['profit'])}")

    def cmd_ppob_markup(self, chat_id, args):
        if chat_id != self.admin_id:
            self.tg.send_message(chat_id, "Perintah ini khusus admin.")
            return
        if not args:
            ex = ppob_sell_price(10000, self.dg_markup_percent,
                                 self.dg_markup_min)
            self.tg.send_message(
                chat_id,
                f"Markup PPOB sekarang: {self.dg_markup_percent}% "
                f"(min {rp(self.dg_markup_min)}).\n"
                f"Contoh: modal Rp10.000 → harga jual {rp(ex)}.\n\n"
                + self._ppob_markup_usage())
            return
        try:
            pct = int(args[0])
        except (TypeError, ValueError):
            self.tg.send_message(chat_id, self._ppob_markup_usage())
            return
        if pct < 0 or pct > 100:
            self.tg.send_message(chat_id, self._ppob_markup_usage())
            return
        old = self.dg_markup_percent
        self.dg_markup_percent = pct
        self.cfg.setdefault("digiflazz", {})["markup_percent"] = pct
        if self.save_config():
            ex = ppob_sell_price(10000, pct, self.dg_markup_min)
            self.tg.send_message(
                chat_id,
                f"✅ Markup PPOB diubah menjadi {pct}% (sebelumnya "
                f"{old}%).\nContoh: modal Rp10.000 → harga jual {rp(ex)} "
                f"(markup min {rp(self.dg_markup_min)}).")
            log.info("Admin %s ubah markup PPOB -> %s%%", chat_id, pct)
            self.log_event(
                "price",
                "Markup PPOB diubah " + str(old) + "% menjadi "
                + str(pct) + "%")
            return
        self.dg_markup_percent = old
        self.cfg["digiflazz"]["markup_percent"] = old
        self.tg.send_message(
            chat_id,
            "⚠️ Gagal menyimpan config.json — markup tidak diubah.")

    @staticmethod
    def _ppob_markup_usage():
        return ("Cara pakai: <code>/ppob_markup &lt;persen&gt;</code>\n"
                "Contoh: <code>/ppob_markup 5</code> (harga jual = modal "
                "+ 5%, min markup Rp500).\n"
                "Ubah markup minimum lewat config.json "
                "(digiflazz.markup_min).")

    def cmd_ppob_laporan(self, chat_id):
        if chat_id != self.admin_id:
            self.tg.send_message(chat_id, "Perintah ini khusus admin.")
            return
        rep = self.store.ppob_report()
        sync_at = self.store.meta_get("ppob_sync_at")
        sync_txt = ""
        if sync_at and sync_at.isdigit():
            sync_txt = f" • Sync terakhir {fmt_wib(int(sync_at))}"
        self.tg.send_message(
            chat_id,
            f"<b>Laporan PPOB</b>\n\n"
            f"Transaksi berhasil: {rep['confirmed']}\n"
            f"Pemasukan (harga jual): {rp(rep['sell_sum'])}\n"
            f"Modal (DigiFlazz): {rp(rep['modal_sum'])}\n"
            f"Profit: {rp(rep['profit'])}\n"
            f"Gagal / uang dikembalikan: {rep['failed']}\n"
            f"Masih diproses / belum jelas: {rep['pending']}"
            f"{sync_txt}")

    # -- Harga khusus per produk PPOB (/harga_ppob) ---------------------
    def _ppob_overrides_text(self):
        """Teks daftar override harga PPOB, atau None bila belum ada
        override."""
        items = self.store.list_ppob_price_overrides()
        if not items:
            return None
        lines = ["<b>Harga khusus PPOB:</b>\n"]
        for it in items:
            modal = it.get("modal_price")
            formula = (ppob_sell_price(modal, self.dg_markup_percent,
                                       self.dg_markup_min)
                       if modal is not None else None)
            name = it.get("product_name") or it["buyer_sku_code"]
            diff_txt = ""
            if formula is not None:
                diff = it["custom_price"] - formula
                sign = "+" if diff >= 0 else "-"
                diff_txt = (f" (selisih {sign}{rp(abs(diff))} vs "
                            f"rumus {rp(formula)})")
            modal_txt = rp(modal) if modal is not None else "?"
            lines.append(
                f"• <b>{esc(name)}</b> ({esc(it['buyer_sku_code'])})\n"
                f"  Modal {modal_txt} → khusus "
                f"<b>{rp(it['custom_price'])}</b>{diff_txt}")
        lines.append("\nHapus: <code>/harga_ppob &lt;produk&gt; "
                     "reset</code>")
        return "\n".join(lines)

    def cmd_harga_ppob(self, chat_id, args):
        """Admin: /harga_ppob — harga jual khusus per produk PPOB
        (menimpa rumus markup global). Disimpan di tabel
        ppob_price_overrides — bertahan melewati /ppob_sync dan
        reinstall (DB, bukan config)."""
        if chat_id != self.admin_id:
            self.tg.send_message(chat_id, "Perintah ini khusus admin.")
            return
        if not args:
            text = self._ppob_overrides_text()
            if text is None:
                self.tg.send_message(
                    chat_id, "Belum ada harga khusus.\n\n"
                    + self._harga_ppob_usage())
                return
            self.tg.send_message(chat_id, text)
            return
        # reset / hapus: /harga_ppob <nama produk...> reset — nama
        # boleh beberapa kata, "reset" selalu token terakhir.
        if args[-1].lower() in ("reset", "hapus"):
            ref = " ".join(args[:-1]).strip()
            if not ref:
                self.tg.send_message(chat_id, self._harga_ppob_usage())
                return
            products = self.store.find_ppob_products(ref)
            if not products:
                self.tg.send_message(
                    chat_id, "Produk tidak ditemukan — jalankan "
                    "/ppob_sync dulu bila katalog masih kosong.")
                return
            if len(products) > 1:
                self._send_ppob_match_list(chat_id, products)
                return
            product = products[0]
            if self.store.delete_ppob_price_override(
                    product["buyer_sku_code"]):
                formula = self.ppob_sell_price(product["price"])
                self.tg.send_message(
                    chat_id,
                    f"✅ Harga khusus <b>{esc(product['product_name'])}</b> "
                    f"dihapus — kembali ke rumus markup "
                    f"({rp(formula)}).")
                log.info("Admin %s hapus harga khusus PPOB %s",
                         chat_id, product["buyer_sku_code"])
                self.log_event(
                    "price",
                    "Harga khusus PPOB " + product["product_name"]
                    + " (" + product["buyer_sku_code"] + ") dihapus — "
                    "kembali ke rumus markup (" + rp(formula) + ")")
            else:
                self.tg.send_message(
                    chat_id, "Produk itu tidak punya harga khusus.")
            return
        # Harga: token terakhir (atau "Rp <angka>" dua token
        # terakhir); sisanya nama produk (boleh beberapa kata).
        if len(args) >= 2 and args[-2].lower() == "rp":
            amount = parse_amount(" ".join(args[-2:]))
            ref = " ".join(args[:-2]).strip()
        else:
            amount = parse_amount(args[-1])
            ref = " ".join(args[:-1]).strip()
        if amount is None or not ref:
            self.tg.send_message(
                chat_id,
                "❌ Harga tidak valid — harus bilangan bulat positif, "
                "contoh: <code>12000</code> atau <code>Rp 12.000</code>.\n\n"
                + self._harga_ppob_usage())
            return
        products = self.store.find_ppob_products(ref)
        if not products:
            self.tg.send_message(
                chat_id, "Produk tidak ditemukan — jalankan /ppob_sync "
                "dulu bila katalog masih kosong.")
            return
        if len(products) > 1:
            self._send_ppob_match_list(chat_id, products)
            return
        product = products[0]
        self._apply_ppob_price(chat_id, product, amount)

    def _save_ppob_price_override(self, chat_id, product, amount,
                                  edit_message_id=None):
        """Simpan override + kirim konfirmasi (dipakai set langsung
        dan konfirmasi tombol jual-rugi; bila edit_message_id
        diberikan, pesan peringatan itu yang diubah, bukan pesan
        baru)."""
        formula = self.ppob_sell_price(product["price"])
        self.store.set_ppob_price_override(
            product["buyer_sku_code"], amount)
        text = (
            f"✅ Harga <b>{esc(product['product_name'])}</b> diubah "
            f"menjadi <b>{rp(amount)}</b> (modal "
            f"{rp(product['price'])}, markup lama {rp(formula)}).")
        if edit_message_id:
            self.tg.edit_text(chat_id, edit_message_id, text,
                              reply_markup=keyboard([]))
        else:
            self.tg.send_message(chat_id, text)
        log.info("Admin %s ubah harga PPOB %s -> %s",
                 chat_id, product["buyer_sku_code"], amount)
        self.log_event(
            "price",
            "Harga PPOB " + product["product_name"] + " ("
            + product["buyer_sku_code"] + ") diubah menjadi "
            + rp(amount) + " (modal " + rp(product["price"]) + ")")

    def _apply_ppob_price(self, chat_id, product, amount):
        """Simpan harga khusus satu produk; bila di bawah modal,
        tampilkan peringatan jual rugi + tombol konfirmasi dulu.
        Kembalikan True bila harga langsung disimpan, False bila
        menunggu konfirmasi tombol."""
        modal = product["price"]
        if amount < modal:
            loss = modal - amount
            kb = keyboard([
                [btn("✅ Tetap simpan",
                     f"hpconf:{product['buyer_sku_code']}:{amount}")],
                [btn("❌ Batal", f"hpcancel:{product['buyer_sku_code']}")],
            ])
            self.tg.send_message(
                chat_id,
                f"⚠️ <b>Harga di bawah modal!</b>\n\n"
                f"Produk: <b>{esc(product['product_name'])}</b>\n"
                f"Modal: {rp(modal)}\n"
                f"Harga yang diminta: <b>{rp(amount)}</b>\n"
                f"Berarti jual rugi <b>{rp(loss)}</b> per transaksi.\n\n"
                "Tetap simpan harga ini?",
                reply_markup=kb)
            return False
        self._save_ppob_price_override(chat_id, product, amount)
        return True

    def _send_ppob_match_list(self, chat_id, products, cmd="/harga_ppob"):
        lines = ["Nama itu cocok dengan beberapa produk — pilih "
                 "pakai SKU:\n"]
        for p in products[:10]:
            lines.append(
                f"• <b>{esc(p['product_name'])}</b> — "
                f"<code>{esc(p['buyer_sku_code'])}</code> "
                f"(modal {rp(p['price'])})")
        if len(products) > 10:
            lines.append(f"…dan {len(products) - 10} produk lain.")
        lines.append(f"\nContoh: <code>{esc(cmd)} xld10 12000</code>")
        self.tg.send_message(chat_id, "\n".join(lines))

    def on_harga_ppob_confirm(self, query, arg):
        """Admin menekan '✅ Tetap simpan' pada peringatan jual rugi."""
        chat_id = query["message"]["chat"]["id"]
        if chat_id != self.admin_id:
            self.tg.answer_callback(query["id"], "Khusus admin.")
            return
        try:
            sku, amount_s = arg.rsplit(":", 1)
            amount = int(amount_s)
        except ValueError:
            self.tg.answer_callback(query["id"], "Data tidak valid.")
            return
        product = self.store.get_ppob_product(sku)
        if not product:
            self.tg.answer_callback(query["id"], "Produk tidak ditemukan.")
            return
        self._save_ppob_price_override(
            chat_id, product, amount,
            edit_message_id=query["message"]["message_id"])
        self.tg.answer_callback(query["id"], "Harga khusus disimpan.")

    def on_harga_ppob_cancel(self, query, sku):
        """Admin menekan '❌ Batal' pada peringatan jual rugi."""
        chat_id = query["message"]["chat"]["id"]
        if chat_id != self.admin_id:
            self.tg.answer_callback(query["id"], "Khusus admin.")
            return
        self.tg.edit_text(
            chat_id, query["message"]["message_id"],
            "Dibatalkan — harga tidak diubah.",
            reply_markup=keyboard([]))
        self.tg.answer_callback(query["id"], "Dibatalkan.")

    @staticmethod
    def _harga_ppob_usage():
        return ("Cara pakai: <code>/harga_ppob &lt;produk&gt; "
                "&lt;harga&gt;</code>\n"
                "Contoh: <code>/harga_ppob xld10 12000</code> "
                "(paket modal Rp7.500 dijual Rp12.000)\n"
                "Produk bisa SKU persis atau nama produk.\n"
                "Lihat daftar: <code>/harga_ppob</code> • Hapus: "
                "<code>/harga_ppob &lt;produk&gt; reset</code>")

    # -- transfer manual: /bayar, /tambah_bayar, /hapus_bayar ---------
    def cmd_bayar(self, chat_id):
        """Daftar metode transfer manual (DANA/bank) untuk PPOB."""
        methods = self._manual_methods(active_only=False)
        if not methods:
            self.tg.send_message(
                chat_id,
                "Belum ada metode transfer manual.\n\n"
                "Tambah dengan:\n"
                "<code>/tambah_bayar &lt;label&gt; &lt;nomor&gt; "
                "&lt;nama...&gt;</code>\n"
                "Contoh: <code>/tambah_bayar DANA 08xxxxxxxxxx "
                "Nama Contoh</code>")
            return
        lines = ["<b>Metode transfer manual (PPOB):</b>\n"]
        for m in methods:
            state = "✅ aktif" if m.get("active") else "⛔ nonaktif"
            lines.append(
                f"• <b>{esc(m['label'])}</b> ({esc(m['id'])}) — "
                f"{state}\n"
                f"  Nomor: <code>{esc(m['number'])}</code>\n"
                f"  a.n. {esc(m['name'] or '-')}")
        lines.append(
            "\nHapus: <code>/hapus_bayar &lt;id&gt;</code> "
            "(mis. <code>/hapus_bayar m1</code>). "
            "Metode nonaktif tidak tampil ke pembeli, tapi order "
            "pending yang sudah memilihnya tetap bisa diselesaikan.")
        self.tg.send_message(chat_id, "\n".join(lines))

    @staticmethod
    def _tambah_bayar_usage():
        return ("Cara pakai: <code>/tambah_bayar &lt;label&gt; "
                "&lt;nomor&gt; &lt;nama...&gt;</code>\n"
                "Contoh: <code>/tambah_bayar DANA 08xxxxxxxxxx "
                "Nama Contoh</code>\n"
                "• label: 1–2 kata (mis. DANA, BCA, Transfer Bank)\n"
                "• nomor: hanya digit / + / -, minimal 9 digit "
                "(rekening atau nomor DANA)\n"
                "• nama: nama pemilik rekening (boleh beberapa kata)")

    def cmd_tambah_bayar(self, chat_id, args):
        """Tambah metode transfer manual untuk PPOB. Nomor duplikat
        (digit sama) ditolak; id dibuat otomatis berurutan (m1, m2)."""
        parsed = self._parse_tambah_bayar(args)
        if isinstance(parsed, str):
            self.tg.send_message(chat_id, parsed)
            return
        label, number, name = parsed
        digits = self._manual_number_digits(number)
        for m in self._manual_methods(active_only=False):
            if self._manual_number_digits(m["number"]) == digits:
                self.tg.send_message(
                    chat_id,
                    "❌ Nomor itu sudah dipakai metode "
                    f"<b>{esc(m['label'])}</b> ({esc(m['id'])}) — "
                    "pakai nomor lain atau hapus dulu yang lama "
                    f"(<code>/hapus_bayar {esc(m['id'])}</code>).")
                return
        mid = self._next_manual_method_id()
        methods = self.cfg.setdefault("manual_payments", [])
        methods.append({"id": mid, "label": label, "number": number,
                        "name": name, "active": True})
        if not self.save_config():
            methods.pop()
            self.tg.send_message(
                chat_id,
                "⚠️ Gagal menyimpan config.json — metode tidak "
                "ditambahkan. Cek file config lalu coba lagi.")
            return
        self.tg.send_message(
            chat_id,
            f"✅ Metode transfer ditambahkan:\n"
            f"<b>{esc(label)}</b> ({esc(mid)})\n"
            f"Nomor: <code>{esc(number)}</code>\n"
            f"a.n. {esc(name)}\n\n"
            "Pembeli PPOB sekarang melihat tombol "
            f"\"🏦 Transfer {esc(label)}\" di layar bayar.")
        log.info("Admin %s tambah metode transfer %s (%s)",
                 chat_id, mid, label)
        self.log_event(
            "price",
            "Metode transfer " + label + " (" + mid + ") ditambahkan: "
            + number + " a.n. " + name)

    @staticmethod
    def _parse_tambah_bayar(args):
        """Urai argumen /tambah_bayar -> (label, nomor, nama) atau
        pesan kesalahan. Nomor adalah token pertama yang hanya berisi
        digit/+/- dengan minimal 9 digit; label = kata sebelum nomor
        (1–2 kata), nama = kata sesudah nomor (wajib ada)."""
        if len(args) < 3:
            return ("❌ Argumen kurang.\n\n"
                    + PpobBot._tambah_bayar_usage())
        num_idx = None
        for i, tok in enumerate(args):
            if all(ch.isdigit() or ch in "+-" for ch in tok):
                digits = "".join(ch for ch in tok if ch.isdigit())
                if len(digits) >= 9:
                    num_idx = i
                    break
        if num_idx is None:
            return ("❌ Nomor tidak ditemukan / tidak valid — nomor "
                    "hanya digit / + / -, minimal 9 digit.\n\n"
                    + PpobBot._tambah_bayar_usage())
        label_words = args[:num_idx]
        if not 1 <= len(label_words) <= 2:
            return ("❌ Label harus 1–2 kata (mis. DANA atau "
                    "Transfer Bank).\n\n"
                    + PpobBot._tambah_bayar_usage())
        name_words = args[num_idx + 1:]
        if not name_words:
            return ("❌ Nama pemilik rekening wajib diisi.\n\n"
                    + PpobBot._tambah_bayar_usage())
        return (" ".join(label_words), args[num_idx],
                " ".join(name_words))

    def cmd_hapus_bayar(self, chat_id, args):
        """Hapus metode transfer manual. Bila masih dipakai order
        PPOB pending -> minta konfirmasi tombol dulu (setelah
        dikonfirmasi metode DINONAKTIFKAN, bukan dihapus, supaya
        order pending tetap bisa diselesaikan); bila tidak dipakai
        -> langsung dihapus dari config."""
        if not args:
            self.tg.send_message(
                chat_id,
                "Cara pakai: <code>/hapus_bayar &lt;id&gt;</code>\n"
                "Contoh: <code>/hapus_bayar m1</code>\n"
                "Lihat daftar id: /bayar")
            return
        mid = args[0].strip()
        method = self._manual_method(mid)
        if not method:
            self.tg.send_message(
                chat_id,
                f"❌ Metode <code>{esc(mid)}</code> tidak ditemukan. "
                "Lihat daftar: /bayar")
            return
        pending = [p for p in self.store.list_ppob_orders(
            status=("pending_payment", "awaiting_proof",
                    "pending_confirm"))
            if p.get("pay_method") == mid]
        if pending:
            ids = ", ".join("#" + str(p["id"]) for p in pending)
            self.tg.send_message(
                chat_id,
                f"⚠️ Metode <b>{esc(method['label'])}</b> "
                f"({esc(mid)}) masih dipakai order PPOB pending: "
                f"{esc(ids)}.\n\n"
                "Bila dihapus, order itu tetap menunggu bukti tapi "
                "pembeli baru tidak bisa memilih metode ini lagi. "
                "Metode akan DINONAKTIFKAN (bukan dihapus total).",
                reply_markup=keyboard([[
                    btn("⛔ Ya, nonaktifkan", "mbdel:" + mid),
                    btn("❌ Batal", "mbcancel:" + mid),
                ]]))
            return
        methods = self.cfg.get("manual_payments") or []
        self.cfg["manual_payments"] = [
            m for m in methods if m.get("id") != mid]
        if not self.save_config():
            self.cfg["manual_payments"] = methods
            self.tg.send_message(
                chat_id,
                "⚠️ Gagal menyimpan config.json — metode tidak "
                "dihapus. Cek file config lalu coba lagi.")
            return
        self.tg.send_message(
            chat_id,
            f"✅ Metode <b>{esc(method['label'])}</b> ({esc(mid)}) "
            "dihapus.")
        log.info("Admin %s hapus metode transfer %s", chat_id, mid)
        self.log_event(
            "price",
            "Metode transfer " + method["label"] + " (" + mid
            + ") dihapus")

    def on_hapus_bayar_confirm(self, query, mid):
        """Admin menekan 'Ya, nonaktifkan' — metode dipakai order
        pending: set active=False (order pending tetap jalan)."""
        chat_id = query["message"]["chat"]["id"]
        if query["from"]["id"] != self.admin_id:
            self.tg.answer_callback(query["id"], "Hanya admin.")
            return
        method = self._manual_method(mid)
        if not method:
            self.tg.answer_callback(query["id"],
                                    "Metode tidak ditemukan.")
            return
        old = method.get("active")
        method["active"] = False
        if not self.save_config():
            method["active"] = old
            self.tg.answer_callback(
                query["id"], "Gagal simpan config — tidak diubah.")
            return
        self.tg.edit_text(
            chat_id, query["message"]["message_id"],
            f"✅ Metode <b>{esc(method['label'])}</b> ({esc(mid)}) "
            "dinonaktifkan — tidak tampil lagi ke pembeli baru, order "
            "pending yang sudah memilihnya tetap bisa diselesaikan.",
            reply_markup=None)
        self.tg.answer_callback(query["id"], "Metode dinonaktifkan.")
        log.info("Admin %s nonaktifkan metode transfer %s", chat_id, mid)
        self.log_event(
            "price",
            "Metode transfer " + method["label"] + " (" + mid
            + ") dinonaktifkan (masih dipakai order pending)")

    def on_hapus_bayar_cancel(self, query, mid):
        chat_id = query["message"]["chat"]["id"]
        if query["from"]["id"] != self.admin_id:
            self.tg.answer_callback(query["id"], "Hanya admin.")
            return
        self.tg.edit_text(
            chat_id, query["message"]["message_id"],
            "Dibatalkan — metode transfer tidak diubah.",
            reply_markup=None)
        self.tg.answer_callback(query["id"], "Dibatalkan.")

    # -- saldo & top-up -------------------------------------------------
    def cmd_saldo(self, chat_id):
        bal = self.store.get_balance(chat_id)
        text = (
            f"💰 <b>Saldo kamu: {rp(bal)}</b>\n\n"
            "Saldo tidak kedaluwarsa dan tidak bisa ditarik/refund. "
            "Isi saldo dengan /topup, lalu beli PPOB dan pilih "
            "\"Bayar pakai Saldo\" — transaksi langsung diproses tanpa "
            "tunggu konfirmasi admin."
        )
        self.tg.send_message(chat_id, text)

    def cmd_topup(self, chat_id):
        rows = [[btn(f"{rp(a)}", f"topup:{a}")]
                for a in self.topup_amounts]
        rows.append([btn("✏️ Nominal lain", "topup:custom")])
        text = (
            "<b>Top-up saldo</b>\n\n"
            "Pilih nominal, bayar <b>tepat sebesar nominal + kode unik "
            "2 digit</b> via QRIS (jumlah tepat tampil setelah pilih "
            "nominal), lalu langsung kirim foto bukti bayar. Bila "
            "nominal di struk cocok, tombol \"Saya Sudah Bayar\" "
            "muncul — ketuk untuk isi saldo <b>sebesar nominal</b>. "
            "Bila tidak terbaca, bukti diteruskan ke admin untuk "
            "konfirmasi. Selisih kode unik adalah biaya verifikasi.\n\n"
            "Saldo tidak kedaluwarsa dan tidak bisa ditarik/refund. "
            "Satu struk hanya bisa dipakai sekali."
        )
        self.tg.send_message(chat_id, text, reply_markup=keyboard(rows))

    def on_topup_amount(self, query, amount):
        """Pembeli memilih nominal top-up — pilih dulu QRIS DANA
        atau QRIS ShopeePay (bila keduanya tersedia); bila hanya
        satu QR yang ada, langsung tampilkan QR itu (alur lama
        utuh). Top-up baru dibuat setelah QR dipilih."""
        chat_id = query["message"]["chat"]["id"]
        self.store.clear_state(chat_id)
        if amount not in self.topup_amounts:
            self.tg.answer_callback(query["id"], "Nominal tidak valid.")
            return
        options = self._qris_options()
        if not options:
            self.tg.answer_callback(query["id"],
                                    "QR pembayaran belum dipasang.")
            self.tg.send_message(
                chat_id,
                "Maaf, QR pembayaran belum tersedia. Hubungi admin.")
            log.error("qr_path tidak ditemukan: %s", self.qr_path)
            return
        if len(options) == 1:
            self._send_topup_qr(query, amount, options[0][0])
            return
        self.tg.edit_text(
            chat_id, query["message"]["message_id"],
            f"<b>Top-up saldo {rp(amount)}</b>\n\n"
            "Pilih QRIS untuk bayar:",
            reply_markup=keyboard([
                [btn("📷 QRIS DANA", f"topupqrisdana:{amount}")],
                [btn("📷 QRIS ShopeePay", f"topupqrisshopee:{amount}")],
                [btn("⬅️ Kembali", "menu:topup")],
            ]))
        self.tg.answer_callback(query["id"],
                                "Pilih QRIS DANA atau QRIS ShopeePay.")

    def on_topup_custom(self, query):
        """Pembeli memilih 'Nominal lain' — minta ketik nominal
        top-up bebas (min Rp1.000, kelipatan Rp1.000)."""
        chat_id = query["message"]["chat"]["id"]
        self.store.set_state(chat_id, "topup_custom")
        self.tg.answer_callback(query["id"], "Ketik nominal top-up.")
        self.tg.send_message(
            chat_id,
            "Ketik nominal top-up yang diinginkan "
            "(min Rp1.000, kelipatan Rp1.000).\n"
            "Contoh: 15000\n\nKetik /batal untuk batalkan.")

    def on_topup_custom_message(self, message):
        """Pembeli mengetik nominal top-up bebas (state topup_custom)."""
        chat_id = message["chat"]["id"]
        amount = parse_amount(message.get("text") or "")
        if amount is None or amount < 1000 or amount % 1000 != 0 \
                or amount > 10000000:
            self.tg.send_message(
                chat_id,
                "❌ Nominal tidak valid — min Rp1.000, kelipatan "
                "Rp1.000, maks Rp10.000.000.\n"
                "Ketik nominal yang benar, atau /batal untuk batalkan.")
            return
        self.store.clear_state(chat_id)
        # Lanjutkan seperti memilih nominal preset: pilih QR dulu.
        options = self._qris_options()
        if not options:
            self.tg.send_message(
                chat_id,
                "Maaf, QR pembayaran belum tersedia. Hubungi admin.")
            log.error("qr_path tidak ditemukan: %s", self.qr_path)
            return
        if len(options) == 1:
            self._send_topup_qr_text(chat_id, amount, options[0][0])
            return
        self.tg.send_message(
            chat_id,
            f"<b>Top-up saldo {rp(amount)}</b>\n\n"
            "Pilih QRIS untuk bayar:",
            reply_markup=keyboard([
                [btn("📷 QRIS DANA", f"topupqrisdana:{amount}")],
                [btn("📷 QRIS ShopeePay", f"topupqrisshopee:{amount}")],
                [btn("⬅️ Kembali", "menu:topup")],
            ]))

    def on_topup_qris_choice(self, query, amount, method):
        """Pembeli memilih QRIS DANA / QRIS ShopeePay untuk top-up."""
        if amount not in self.topup_amounts and not (
                1000 <= amount <= 10000000 and amount % 1000 == 0):
            self.tg.answer_callback(query["id"], "Nominal tidak valid.")
            return
        if self._qris_path(method) is None:
            self.tg.answer_callback(
                query["id"],
                self._qris_label(method) + " belum tersedia.")
            self.on_topup_amount(query, amount)
            return
        self._send_topup_qr(query, amount, method)

    def _send_topup_qr(self, query, amount, method):
        """Buat top-up + kirim gambar QR yang dipilih. Jalur bukti/
        OCR/admin setelahnya SAMA PERSIS untuk kedua QR."""
        chat_id = query["message"]["chat"]["id"]
        user = query.get("from", {})
        qr_path = self._qris_path(method)
        if qr_path is None:
            self.tg.answer_callback(query["id"],
                                    "QR pembayaran belum dipasang.")
            self.tg.send_message(
                chat_id,
                "Maaf, QR pembayaran belum tersedia. Hubungi admin.")
            log.error("QR %s tidak ditemukan", method)
            return
        label = self._qris_label(method)
        code = self._new_pay_code(amount)
        topup_id = self.store.create_topup(
            chat_id, self.buyer_name(user), amount,
            pay_code=code, expected_amount=amount + code,
            pay_method=method)
        caption = (
            f"<b>Top-up saldo {rp(amount)}</b>\n\n"
            f"Bayar TEPAT: <b>{rp(amount + code)}</b> "
            f"(termasuk kode unik {code}) dengan scan {label} di atas.\n"
            f"Saldo yang masuk: <b>{rp(amount)}</b> (selisih kode unik "
            "adalah biaya verifikasi).\n"
            "Setelah bayar, langsung kirim foto bukti bayar ke chat "
            "ini. Bila nominal di struk cocok, tombol 'Saya Sudah "
            "Bayar' muncul — ketuk untuk isi saldo. Bila tidak "
            "terbaca, bukti diteruskan ke admin."
        )
        kb = keyboard([
            [btn("❌ Batalkan Top-up", f"tcancel:{topup_id}")],
        ])
        res = self.tg.send_photo(chat_id, photo_path=qr_path,
                                 caption=caption, reply_markup=kb)
        if not res.get("ok"):
            self.store.set_topup_status(topup_id, "cancelled")
            self.tg.send_message(
                chat_id, "Gagal mengirim QR. Coba lagi atau hubungi admin.")
            return
        # Status langsung menunggu bukti: QR baru TIDAK punya tombol
        # "Saya Sudah Bayar" — pembeli langsung kirim foto, dan
        # smart-attach menempelkannya (top-up sudah awaiting_proof).
        self.store.set_topup_status(topup_id, "awaiting_proof")
        self.log_event(
            "topup",
            "Top-up #" + str(topup_id) + " dibuat: " + rp(amount)
            + " via " + label + " oleh "
            + self._who(chat_id, user.get("username")))
        self.tg.answer_callback(query["id"],
                                "Silakan bayar via " + label + ".")

    def _send_topup_qr_text(self, chat_id, amount, method):
        """Varian _send_topup_qr untuk nominal bebas (tanpa query
        callback — dipakai setelah pembeli mengetik nominal)."""
        user = {"id": chat_id}
        qr_path = self._qris_path(method)
        if qr_path is None:
            self.tg.send_message(
                chat_id,
                "Maaf, QR pembayaran belum tersedia. Hubungi admin.")
            log.error("QR %s tidak ditemukan", method)
            return
        label = self._qris_label(method)
        code = self._new_pay_code(amount)
        topup_id = self.store.create_topup(
            chat_id, self.buyer_name(user), amount,
            pay_code=code, expected_amount=amount + code,
            pay_method=method)
        caption = (
            f"<b>Top-up saldo {rp(amount)}</b>\n\n"
            f"Bayar TEPAT: <b>{rp(amount + code)}</b> "
            f"(termasuk kode unik {code}) dengan scan {label} di atas.\n"
            f"Saldo yang masuk: <b>{rp(amount)}</b> (selisih kode unik "
            "adalah biaya verifikasi).\n"
            "Setelah bayar, langsung kirim foto bukti bayar ke chat "
            "ini. Bila nominal di struk cocok, tombol 'Saya Sudah "
            "Bayar' muncul — ketuk untuk isi saldo. Bila tidak "
            "terbaca, bukti diteruskan ke admin."
        )
        kb = keyboard([
            [btn("❌ Batalkan Top-up", f"tcancel:{topup_id}")],
        ])
        res = self.tg.send_photo(chat_id, photo_path=qr_path,
                                 caption=caption, reply_markup=kb)
        if not res.get("ok"):
            self.store.set_topup_status(topup_id, "cancelled")
            self.tg.send_message(
                chat_id, "Gagal mengirim QR. Coba lagi atau hubungi admin.")
            return
        self.store.set_topup_status(topup_id, "awaiting_proof")
        self.log_event(
            "topup",
            "Top-up #" + str(topup_id) + " dibuat: " + rp(amount)
            + " via " + label + " oleh "
            + self._who(chat_id))

    def on_topup_paid(self, query, topup_id):
        """Tombol "Saya Sudah Bayar" (top-up): pending_confirm +
        ocr_verified=1 -> isi saldo langsung; pending_confirm +
        ocr_verified=0 -> tolak (menunggu admin); pending_payment
        -> minta foto bukti."""
        chat_id = query["message"]["chat"]["id"]
        topup = self.store.get_topup(topup_id)
        if not topup or topup["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Top-up tidak ditemukan.")
            return
        status = topup["status"]
        if status == "confirmed":
            self.tg.answer_callback(query["id"], "Top-up sudah dikonfirmasi.")
            return
        if status == "pending_confirm":
            if topup.get("ocr_verified"):
                self.tg.answer_callback(query["id"], "Menambah saldo...")
                self._buyer_fulfill_topup(query, topup_id)
                return
            self.tg.answer_callback(
                query["id"], "Top-up kamu sedang menunggu konfirmasi admin.")
            self.tg.send_message(
                chat_id,
                f"Top-up #{topup_id} sedang menunggu konfirmasi admin. "
                "Mohon tunggu — admin akan memeriksa dan menekan "
                "Konfirmasi.")
            return
        if status != "pending_payment":
            self.tg.answer_callback(
                query["id"],
                f"Top-up sudah {STATUS_LABEL.get(status)}.")
            return
        self.store.set_topup_status(topup_id, "awaiting_proof")
        self.store.set_state(chat_id, "awaiting_topup_proof", topup_id)
        lines = [f"<b>Top-up saldo {rp(topup['amount'])}</b>"]
        if topup.get("pay_code") and topup.get("expected_amount"):
            lines.append(
                f"Bayar tepat <b>{rp(topup['expected_amount'])}</b> "
                f"(kode unik {topup['pay_code']}).")
        lines.append("")
        lines.append(
            "Silakan kirim <b>foto bukti pembayaran</b> ke chat ini.")
        self.tg.edit_text(
            chat_id, query["message"]["message_id"], "\n".join(lines),
            reply_markup=None)
        self.tg.answer_callback(query["id"], "Kirim foto bukti bayar.")

    def _buyer_fulfill_topup(self, query, topup_id):
        """Pembeli menekan "Saya Sudah Bayar" setelah bukti
        terverifikasi OCR — isi saldo langsung tanpa admin, memakai
        _fulfill_topup yang sama dengan jalur konfirmasi admin."""
        chat_id = query["message"]["chat"]["id"]
        topup = self.store.get_topup(topup_id)
        if not topup:
            return
        status, msg, new_bal = self._fulfill_topup(
            topup_id,
            f"✅ <b>Top-up {rp(topup['amount'])} terverifikasi!</b>")
        if status == "already":
            self.tg.answer_callback(query["id"], "Top-up sudah dikonfirmasi.")
            return
        if status in ("error", "wrong-status"):
            self.tg.send_message(
                chat_id,
                f"❌ Gagal menambah saldo Top-up #{topup_id}: {esc(msg)}\n"
                "Coba ketuk tombol lagi, atau hubungi admin.")
            return
        # status ok: pesan saldo sudah dikirim _fulfill_topup.
        self.tg.edit_text(
            chat_id, query["message"]["message_id"],
            f"<b>Top-up saldo {rp(topup['amount'])}</b>\n"
            f"✅ Saldo ditambah. Saldo sekarang: {rp(new_bal)}.",
            reply_markup=None)
        if self.admin_id:
            self.tg.send_message(
                self.admin_id,
                f"✅ Top-up #{topup_id} dibayar pembeli "
                f"({esc(topup.get('buyer_username') or '')}) — OCR cocok "
                f"{rp(topup.get('expected_amount'))} — saldo ditambah "
                f"{rp(topup['amount'])}.")
        log.info("Top-up #%s diisi via tombol Sudah Bayar pembeli",
                 topup_id)

    def on_topup_cancel(self, query, topup_id):
        chat_id = query["message"]["chat"]["id"]
        topup = self.store.get_topup(topup_id)
        if not topup or topup["buyer_chat_id"] != chat_id:
            self.tg.answer_callback(query["id"], "Top-up tidak ditemukan.")
            return
        if topup["status"] in ("confirmed", "rejected"):
            self.tg.answer_callback(query["id"], "Top-up sudah diproses.")
            return
        self.store.set_topup_status(topup_id, "cancelled")
        self.store.clear_state(chat_id)
        # Pesan QR top-up adalah FOTO, jadi editMessageText gagal
        # diam-diam; hapus pesannya lalu kirim menu awal. Gagal hapus
        # tidak boleh menggagalkan menu.
        try:
            self.tg.delete_message(
                chat_id, query["message"]["message_id"])
        except Exception:
            log.warning("Gagal hapus pesan batal top-up #%s", topup_id)
        self._send_main_menu(chat_id)
        self.tg.answer_callback(query["id"], "Top-up dibatalkan.")

    def _fulfill_topup(self, topup_id, header):
        """Inti penambahan saldo untuk top-up yang sudah pending_confirm.
        Kembalikan (status, pesan, saldo_baru): 'ok' bila saldo
        bertambah dan pembeli diberitahu; 'error' / 'already' /
        'wrong-status' bila tidak."""
        topup = self.store.get_topup(topup_id)
        if not topup:
            return "error", "Top-up tidak ditemukan.", None
        if topup["status"] == "confirmed":
            return "already", "Sudah dikonfirmasi.", None
        if topup["status"] != "pending_confirm":
            return "wrong-status", (
                f"Status top-up: "
                f"{STATUS_LABEL.get(topup['status'])}."), None
        self.store.add_balance(topup["buyer_chat_id"], topup["amount"])
        self.store.set_topup_status(topup_id, "confirmed")
        new_bal = self.store.get_balance(topup["buyer_chat_id"])
        self.tg.send_message(
            topup["buyer_chat_id"],
            f"{header}\n"
            f"Saldo kamu sekarang: <b>{rp(new_bal)}</b>\n\n"
            "Saldo tidak kedaluwarsa dan tidak bisa ditarik/refund. "
            "Ketik /start untuk beli PPOB dengan saldo.")
        log.info("Top-up #%s dikonfirmasi: +%s ke %s (saldo %s)",
                 topup_id, topup["amount"], topup["buyer_chat_id"], new_bal)
        self.log_event(
            "topup",
            "Top-up lunas: #" + str(topup_id) + " "
            + rp(topup["amount"]) + " ditambah ke saldo "
            + self._who(topup["buyer_chat_id"],
                        topup.get("buyer_username"))
            + " (saldo baru " + rp(new_bal) + ")")
        return "ok", "Saldo ditambah.", new_bal

    def on_topup_confirm(self, query, topup_id):
        admin_chat = query["message"]["chat"]["id"]
        if query["from"]["id"] != self.admin_id:
            self.tg.answer_callback(query["id"], "Hanya admin.")
            return
        topup = self.store.get_topup(topup_id)
        if not topup:
            self.tg.answer_callback(query["id"], "Top-up tidak ditemukan.")
            return
        if topup["status"] == "confirmed":
            self.tg.answer_callback(query["id"], "Sudah dikonfirmasi.")
            return
        if topup["status"] != "pending_confirm":
            self.tg.answer_callback(
                query["id"],
                f"Status top-up: {STATUS_LABEL.get(topup['status'])}.")
            return
        self._fulfill_topup(
            topup_id,
            f"✅ <b>Top-up {rp(topup['amount'])} dikonfirmasi!</b>")
        self.tg.edit_caption(
            admin_chat, query["message"]["message_id"],
            query["message"].get("caption", "") +
            f"\n\n✅ <b>Dikonfirmasi — saldo ditambah "
            f"{rp(topup['amount'])}.</b>",
            reply_markup=None)
        self.tg.answer_callback(query["id"], "Saldo ditambah.")

    def on_topup_reject(self, query, topup_id):
        admin_chat = query["message"]["chat"]["id"]
        if query["from"]["id"] != self.admin_id:
            self.tg.answer_callback(query["id"], "Hanya admin.")
            return
        topup = self.store.get_topup(topup_id)
        if not topup:
            self.tg.answer_callback(query["id"], "Top-up tidak ditemukan.")
            return
        if topup["status"] in ("confirmed", "rejected"):
            self.tg.answer_callback(query["id"], "Top-up sudah diproses.")
            return
        self.store.set_topup_status(topup_id, "rejected")
        self.log_event(
            "topup",
            "Top-up #" + str(topup_id) + " " + rp(topup["amount"])
            + " ditolak admin ("
            + self._who(topup["buyer_chat_id"],
                        topup.get("buyer_username")) + ")")
        self.tg.edit_caption(
            admin_chat, query["message"]["message_id"],
            query["message"].get("caption", "") +
            "\n\n❌ <b>Ditolak admin.</b>",
            reply_markup=None)
        self.tg.send_message(
            topup["buyer_chat_id"],
            f"❌ Top-up {rp(topup['amount'])} ditolak admin.\n"
            "Bila merasa ini keliru, hubungi admin dan kirim ulang "
            "bukti bayar yang benar.")
        self.tg.answer_callback(query["id"], "Top-up ditolak.")

    # -- foto bukti bayar (smart-attach) --------------------------------
    def on_topup_photo(self, message, topup_id):
        chat_id = message["chat"]["id"]
        topup = self.store.get_topup(topup_id)
        if not topup or topup["status"] != "awaiting_proof":
            self.store.clear_state(chat_id)
            self.tg.send_message(chat_id, "Top-up ini sudah tidak menunggu "
                                          "bukti bayar. Ketik /topup.")
            return
        photos = message.get("photo") or []
        if not photos:
            self.tg.send_message(chat_id, "Kirim foto bukti bayar (gambar).")
            return
        file_id = photos[-1]["file_id"]  # ukuran terbesar
        # Pengaman: tolak otomatis bila foto sudah dipakai klaim lain.
        fps, img_data = self._proof_fingerprints(photos[-1])
        clash = self._proof_reuse(fps, "topup", topup_id)
        if clash:
            log.warning("Bukti top-up #%s ditolak: sidik dipakai %s #%s",
                        topup_id, clash["kind"], clash["ref_id"])
            self.log_event(
                "proof",
                "Bukti top-up #" + str(topup_id) + " ditolak — foto "
                "sudah dipakai " + clash["kind"] + " #"
                + str(clash["ref_id"]))
            self.tg.send_message(chat_id, self._reuse_message(clash))
            return
        self._record_proof(fps, "topup", topup_id, chat_id)
        expected = topup.get("expected_amount")
        ocr_ok = bool(self.auto_verify and expected
                      and self._ocr_matches(expected, img_data))
        self.store.set_topup_status(topup_id, "pending_confirm",
                                    proof_file_id=file_id,
                                    ocr_verified=1 if ocr_ok else 0)
        self.store.clear_state(chat_id)
        if ocr_ok:
            log.info("OCR top-up #%s: nominal %s cocok — tombol Sudah "
                     "Bayar dikirim ke pembeli", topup_id, rp(expected))
            self.log_event(
                "proof",
                "Bukti top-up #" + str(topup_id) + " diterima — OCR "
                "cocok " + rp(expected) + " ("
                + self._who(chat_id, topup.get("buyer_username"))
                + ")")
            self.tg.send_message(
                chat_id,
                f"✅ Bukti top-up {rp(topup['amount'])} diterima — "
                f"nominal {rp(expected)} cocok (kode unik "
                f"{topup.get('pay_code')}).\n"
                "Ketuk tombol di bawah untuk isi saldo.",
                reply_markup=keyboard([[btn(
                    "✅ Saya Sudah Bayar", f"tpaid:{topup_id}")]]))
            return
        # OCR tidak cocok / tidak jalan — jalur manual ke admin.
        ocr_note = ""
        if self.auto_verify and expected:
            ocr_note = (
                f"⚠️ OCR tidak menemukan nominal {rp(expected)} di "
                "struk ini — cek manual.\n")
        self.log_event(
            "proof",
            "Bukti top-up #" + str(topup_id) + " diterima — OCR "
            "tidak cocok, diteruskan ke admin ("
            + self._who(chat_id, topup.get("buyer_username")) + ")")
        self.tg.send_message(
            chat_id,
            f"Bukti top-up {rp(topup['amount'])} diterima. Menunggu "
            "konfirmasi admin, mohon tunggu.")
        if not self.admin_id:
            log.error("admin_chat_id belum diisi — bukti top-up #%s tidak "
                      "diteruskan ke admin.", topup_id)
            return
        code = topup.get("pay_code")
        exact = ""
        if code and expected:
            exact = (
                f"Jumlah yang harus dibayar: <b>{rp(expected)}</b> "
                f"(kode unik {code}) — cek nominal di struk harus sama "
                f"persis.\nSaldo yang dikredit: {rp(topup['amount'])}\n")
        caption = (
            f"<b>Bukti top-up #{topup_id}</b>\n"
            f"Pembeli: {esc(topup.get('buyer_username') or '')} "
            f"(<code>{chat_id}</code>)\n"
            f"Nominal: {rp(topup['amount'])}\n"
            f"Cara bayar: <b>{esc(self._pay_method_text(topup))}</b>\n"
            f"{exact}"
            f"{ocr_note}\n"
            "Ketuk ✅ untuk tambah saldo, ❌ untuk menolak."
        )
        kb = keyboard([[
            btn("✅ Konfirmasi", f"tconfirm:{topup_id}"),
            btn("❌ Tolak", f"treject:{topup_id}"),
        ]])
        self.tg.send_photo(self.admin_id, file_id=file_id,
                           caption=caption, reply_markup=kb)

    def on_photo(self, message):
        chat_id = message["chat"]["id"]
        state, ref_id = self.store.get_state(chat_id)
        if state == "ppob_awaiting_proof" and ref_id:
            porder = self.store.get_ppob_order(ref_id)
            if (porder and porder["buyer_chat_id"] == chat_id
                    and porder["status"] == "awaiting_proof"):
                self.on_ppob_photo(message, ref_id)
                return
            # State basi (PPOB sudah tidak menunggu bukti) -> cari
            # kandidat lain lewat smart-attach di bawah.
        elif state == "awaiting_topup_proof" and ref_id:
            topup = self.store.get_topup(ref_id)
            if (topup and topup["buyer_chat_id"] == chat_id
                    and topup["status"] == "awaiting_proof"):
                self.on_topup_photo(message, ref_id)
                return
            # State basi (top-up sudah tidak menunggu bukti) -> cari
            # kandidat lain lewat smart-attach di bawah.
        self.on_photo_smart(message)

    def on_photo_smart(self, message):
        """Smart-attach: foto bukti masuk tanpa state yang valid
        (pembeli tidak menekan 'Saya Sudah Bayar' dulu, atau state
        sudah basi). Cari top-up + order PPOB milik pengirim yang
        masih awaiting_proof:
        - tepat satu kandidat -> foto langsung ditempelkan ke sana
          (jalur normal: cek dedup, pending_confirm, teruskan admin);
        - lebih dari satu -> tanya dulu pakai tombol inline, foto
          berikutnya diproses setelah pembeli memilih;
        - nol kandidat -> jalur lama (cek kirim ulang / balasan
          'tidak punya pesanan')."""
        chat_id = message["chat"]["id"]
        cands = self.store.awaiting_proof_claims(chat_id)
        if len(cands) == 1:
            cand = cands[0]
            log.info("Smart-attach: foto dari %s ditempel ke %s #%s",
                     chat_id, cand["kind"], cand["id"])
            if cand["kind"] == "ppob":
                self.on_ppob_photo(message, cand["id"])
            else:
                self.on_topup_photo(message, cand["id"])
            return
        if len(cands) > 1:
            rows = []
            for cand in cands:
                if cand["kind"] == "ppob":
                    rows.append([btn(
                        f"PPOB #{cand['id']} — {cand['product_name']} — "
                        f"{rp(cand['amount'])}",
                        f"attach:p{cand['id']}")])
                else:
                    rows.append([btn(
                        f"Top-up #{cand['id']} — {rp(cand['amount'])}",
                        f"attach:t{cand['id']}")])
            self.tg.send_message(
                chat_id,
                "Bukti bayar ini untuk yang mana?",
                reply_markup=keyboard(rows))
            return
        self.on_photo_nostate(message)

    def on_attach_choice(self, query, arg):
        """Pembeli memilih kandidat smart-attach ('Bukti bayar ini
        untuk yang mana?'). Cukup setel user_state ke kandidat itu,
        lalu minta kirim foto buktinya — foto berikutnya diproses
        jalur normal."""
        chat_id = query["message"]["chat"]["id"]
        kind = arg[:1]
        try:
            ref_id = int(arg[1:])
        except (ValueError, TypeError):
            self.tg.answer_callback(query["id"], "Data tidak valid.")
            return
        if kind == "t":
            topup = self.store.get_topup(ref_id)
            if not topup or topup["buyer_chat_id"] != chat_id:
                self.tg.answer_callback(query["id"],
                                        "Top-up tidak ditemukan.")
                return
            if topup["status"] != "awaiting_proof":
                self.tg.answer_callback(
                    query["id"],
                    "Top-up sudah tidak menunggu bukti bayar.")
                return
            self.store.set_state(chat_id, "awaiting_topup_proof", ref_id)
            self.tg.edit_text(
                chat_id, query["message"]["message_id"],
                f"OK — bukti ini untuk Top-up #{ref_id} "
                f"({rp(topup['amount'])}).\n"
                "Silakan kirim foto bukti bayar sekarang.",
                reply_markup=None)
            self.tg.answer_callback(query["id"], "Kirim foto buktinya.")
        elif kind == "p":
            porder = self.store.get_ppob_order(ref_id)
            if not porder or porder["buyer_chat_id"] != chat_id:
                self.tg.answer_callback(query["id"],
                                        "Pesanan tidak ditemukan.")
                return
            if porder["status"] != "awaiting_proof":
                self.tg.answer_callback(
                    query["id"],
                    "Pesanan sudah tidak menunggu bukti bayar.")
                return
            self.store.set_state(chat_id, "ppob_awaiting_proof", ref_id)
            self.tg.edit_text(
                chat_id, query["message"]["message_id"],
                f"OK — bukti ini untuk PPOB #{ref_id} "
                f"({esc(porder['product_name'])}).\n"
                "Silakan kirim foto bukti bayar sekarang.",
                reply_markup=None)
            self.tg.answer_callback(query["id"], "Kirim foto buktinya.")
        else:
            self.tg.answer_callback(query["id"], "Data tidak valid.")

    def on_photo_nostate(self, message):
        """Foto masuk tanpa pesanan yang menunggu bukti. Bila fotonya
        sama dengan bukti top-up/order PPOB pembeli ini yang sudah
        pending_confirm, anggap kirim ulang yang tidak berbahaya
        (mis. ketuk dua kali) — beri tahu saja, jangan teruskan ke
        admin. Selain itu balas seperti biasa."""
        chat_id = message["chat"]["id"]
        photos = message.get("photo") or []
        if photos:
            fps, _img = self._proof_fingerprints(photos[-1])
            for fp in fps:
                row = self.store.find_proof(fp)
                if not row:
                    continue
                if row["kind"] == "ppob":
                    o = self.store.get_ppob_order(row["ref_id"])
                    if (o and o["buyer_chat_id"] == chat_id
                            and o["status"] == "pending_confirm"):
                        self.tg.send_message(
                            chat_id,
                            f"Bukti bayar PPOB #{o['id']} sudah diterima "
                            "sebelumnya dan sedang menunggu konfirmasi. "
                            "Tidak perlu kirim ulang.")
                        return
                elif row["kind"] == "topup":
                    t = self.store.get_topup(row["ref_id"])
                    if (t and t["buyer_chat_id"] == chat_id
                            and t["status"] == "pending_confirm"):
                        self.tg.send_message(
                            chat_id,
                            f"Bukti top-up #{t['id']} sudah diterima "
                            "sebelumnya dan sedang menunggu konfirmasi. "
                            "Tidak perlu kirim ulang.")
                        return
        self.tg.send_message(
            chat_id,
            "Kamu belum punya pesanan/top-up yang menunggu bukti bayar. "
            "Ketik /ppob untuk beli, atau /topup untuk isi saldo.")

    # -- pesanan saya ----------------------------------------------------
    def cmd_my_orders(self, chat_id):
        prows = self.store.list_ppob_orders(buyer=chat_id, limit=5)
        if not prows:
            self.tg.send_message(
                chat_id, "Kamu belum punya pesanan PPOB. Ketik /ppob.")
            return
        lines = ["<b>Pesanan PPOB saya:</b>\n"]
        for p in prows:
            lines.append(
                f"#P{p['id']} — {esc(p['product_name'])} ke "
                f"{esc(p['target'])} ({rp(p['sell_price'])}) — "
                f"{STATUS_LABEL.get(p['status'], p['status'])}")
            if p.get("ref_id") and p["ref_id"] != "PPOB-pending":
                lines.append(f"   ref_id: <code>{esc(p['ref_id'])}</code>")
            if p.get("sn"):
                lines.append(f"   SN/Token: <code>{esc(p['sn'])}</code>")
            if p.get("pay_code") and p["status"] in (
                    "pending_payment", "awaiting_proof",
                    "pending_confirm"):
                lines.append(
                    f"   Bayar tepat {rp(p['expected_amount'])} "
                    f"(kode unik {p['pay_code']})")
        lines.append("\nCek status order: "
                     "<code>/cekstatus PPOB&lt;id&gt;-&lt;kode&gt;</code>")
        self.tg.send_message(chat_id, "\n".join(lines))

    # -- pantauan admin: /users, /transaksi ------------------------------
    def cmd_users_admin(self, chat_id):
        """Admin: siapa saja yang mengakses bot (terbaru dulu)."""
        total = self.store.count_users()
        rows = self.store.list_users(limit=20)
        if not rows:
            self.tg.send_message(chat_id, "Belum ada pengunjung.")
            return
        stats = self.store.order_stats_by_buyer()
        lines = [f"<b>Pengunjung bot ({total}):</b>\n"]
        for u in rows:
            total_o, done_o = stats.get(u["chat_id"], (0, 0))
            name = ("@" + u["username"]) if u.get("username") else "(tanpa username)"
            tag = " 👑 admin" if u["chat_id"] == self.admin_id else ""
            lines.append(
                f"{esc(name)} ({u['chat_id']}){tag}\n"
                f"   Pertama: {fmt_wib(u['first_seen'])} • "
                f"Terakhir: {fmt_wib(u['last_seen'])}\n"
                f"   Order PPOB: {total_o} • Lunas: {done_o}")
        self.tg.send_message(chat_id, "\n".join(lines))

    def cmd_transactions_admin(self, chat_id):
        """Admin: siapa yang benar-benar transaksi (lunas saja).
        Pemasukan = yang benar-benar dibayar (top-up: amount, PPOB:
        sell_price — BUKAN expected_amount yang berkode unik)."""
        tops = self.store.list_topups(status=["confirmed"], limit=10)
        prows = self.store.list_ppob_orders(status=["confirmed"], limit=5)
        rev = self.store.confirmed_revenue()
        prev = self.store.ppob_confirmed_revenue()
        buyers = self.store.count_transacting_buyers()
        if not tops and not prows:
            self.tg.send_message(chat_id, "Belum ada transaksi lunas.")
            return
        lines = ["<b>Transaksi lunas:</b>\n"]
        for t in tops:
            who = esc(t.get("buyer_username") or "")
            lines.append(
                f"#T{t['id']} — Top-up {rp(t['amount'])} — "
                f"{who} ({t['buyer_chat_id']}) • {fmt_wib(t['updated_at'])}")
        if prows:
            lines.append("\n<b>PPOB lunas:</b>\n")
            for p in prows:
                who = esc(p.get("buyer_username") or "")
                lines.append(
                    f"#P{p['id']} — {esc(p['product_name'])} ke "
                    f"{esc(p['target'])}"
                    f"{self._ppob_name_suffix(p)} {rp(p['sell_price'])} — "
                    f"{who} ({p['buyer_chat_id']}) • "
                    f"{fmt_wib(p['updated_at'])}")
        total_rev = rev["topup_sum"] + prev["sell_sum"]
        total_tx = rev["topups"] + prev["count"]
        lines.append(
            f"\n<b>Ringkasan:</b> {total_tx} transaksi • "
            f"pemasukan {rp(total_rev)} • {buyers} pembeli")
        lines.append(
            f"PPOB: {prev['count']} transaksi • pemasukan "
            f"{rp(prev['sell_sum'])} • modal "
            f"{rp(prev['modal_sum'])} • profit "
            f"{rp(prev['sell_sum'] - prev['modal_sum'])}")
        self.tg.send_message(chat_id, "\n".join(lines))

    # -- beri saldo gratis (/kasih_saldo) --------------------------------
    def _do_grant(self, admin_chat_id, target, amount):
        """Tambahkan saldo ke pembeli + catat audit + beri tahu kedua
        pihak. Dipakai pemberian langsung (ID dikenal) dan tombol ✅."""
        user = self.store.get_user(target)
        uname = (user or {}).get("username") if user else None
        self.store.add_balance(target, amount)
        self.store.record_grant(target, uname, amount, admin_chat_id)
        new_bal = self.store.get_balance(target)
        who = f"@{uname} ({target})" if uname else f"ID {target}"
        self.tg.send_message(
            admin_chat_id,
            f"✅ Saldo {rp(amount)} ditambahkan ke {esc(who)}.\n"
            f"Saldo baru pembeli: {rp(new_bal)}.")
        res = self.tg.send_message(
            target,
            f"💰 Admin menambahkan saldo {rp(amount)} ke akunmu.\n"
            f"Saldo kamu sekarang: {rp(new_bal)}.")
        if not res.get("ok"):
            self.tg.send_message(
                admin_chat_id,
                "Saldo sudah masuk, tapi pembeli belum bisa diberitahu "
                "karena belum pernah chat bot.")
        log.info("Admin %s memberi saldo %s ke %s (baru: %s)",
                 admin_chat_id, amount, target, new_bal)
        self.log_event(
            "grant",
            "Saldo gratis " + rp(amount) + " ke "
            + self._who(target, uname) + " (saldo baru "
            + rp(new_bal) + ")")

    def _ask_grant_confirm(self, admin_chat_id, target, amount):
        """ID tidak dikenal di tabel users — minta konfirmasi tombol
        dulu (saldo ke ID salah tidak bisa ditarik kembali)."""
        kb = keyboard([
            [btn("✅ Ya, kasih saldo",
                 f"grant:y:{target}:{amount}")],
            [btn("❌ Batal", f"grant:n:{target}:{amount}")],
        ])
        self.tg.send_message(
            admin_chat_id,
            f"⚠️ ID <b>{target}</b> belum pernah chat bot (tidak dikenal).\n"
            f"Yakin mau kasih saldo <b>{rp(amount)}</b> ke ID ini?\n"
            "Saldo yang sudah diberikan tidak bisa ditarik kembali.",
            reply_markup=kb)

    def _grant_target_amount(self, admin_chat_id, target, amount):
        """Lanjutkan pemberian setelah ID + jumlah diketahui."""
        if self.store.get_user(target) is None:
            self._ask_grant_confirm(admin_chat_id, target, amount)
        else:
            self._do_grant(admin_chat_id, target, amount)

    def cmd_kasih_saldo(self, chat_id, args):
        """Admin: /kasih_saldo <id> <jumlah>. Argumen tidak lengkap ->
        tanya bertahap lewat state."""
        if chat_id != self.admin_id:
            self.tg.send_message(chat_id, "Perintah ini khusus admin.")
            return
        if len(args) >= 2:
            target = self._parse_chat_id(args[0])
            # Gabung sisa argumen: '/kasih_saldo 111 Rp 25000' harus
            # tetap terbaca (parse_amount sudah buang 'Rp' + spasi).
            amount = parse_amount(" ".join(args[1:]))
            if target is None or amount is None:
                self.tg.send_message(chat_id, self._grant_usage())
                return
            self._grant_target_amount(chat_id, target, amount)
            return
        if len(args) == 1:
            target = self._parse_chat_id(args[0])
            if target is None:
                self.tg.send_message(chat_id, self._grant_usage())
                return
            self.store.set_state(chat_id, "grant_amount", target)
            self.tg.send_message(
                chat_id,
                f"ID pembeli: <b>{target}</b>.\n"
                "Berapa saldo yang mau dikasih? Ketik jumlahnya "
                "(contoh: 50000). Ketik /batal untuk batalkan.")
            return
        self.store.set_state(chat_id, "grant_id")
        self.tg.send_message(
            chat_id,
            "Mau kasih saldo gratis ke siapa?\n"
            "Kirim ID Telegram pembeli (angka). Ketik /batal untuk batalkan.")

    @staticmethod
    def _parse_chat_id(text):
        t = (text or "").strip()
        if not t.isdigit():
            return None
        try:
            n = int(t)
        except ValueError:
            return None
        return n if n > 0 else None

    @staticmethod
    def _grant_usage():
        return ("Cara pakai: <code>/kasih_saldo &lt;id&gt; &lt;jumlah&gt;</code>\n"
                "Contoh: <code>/kasih_saldo 123456789 50000</code>\n"
                "Jumlah bebas (Rp 1.000, Rp 7.500, dst.), tanpa batas "
                "nominal top-up. Ketik /kasih_saldo saja untuk ditanya "
                "bertahap.")

    def on_grant_id_message(self, message):
        """Admin mengetik ID saat state 'grant_id'."""
        chat_id = message["chat"]["id"]
        state, _ref = self.store.get_state(chat_id)
        if state != "grant_id" or chat_id != self.admin_id:
            return
        target = self._parse_chat_id(message.get("text") or "")
        if target is None:
            self.tg.send_message(
                chat_id,
                "ID tidak valid — harus angka (ID Telegram pembeli).\n"
                "Ketik ID yang benar, atau /batal untuk batalkan.")
            return
        self.store.set_state(chat_id, "grant_amount", target)
        self.tg.send_message(
            chat_id,
            f"ID pembeli: <b>{target}</b>.\n"
            "Berapa saldo yang mau dikasih? Ketik jumlahnya "
            "(contoh: 50000). Ketik /batal untuk batalkan.")

    def on_grant_amount_message(self, message):
        """Admin mengetik jumlah saat state 'grant_amount'."""
        chat_id = message["chat"]["id"]
        state, target = self.store.get_state(chat_id)
        if state != "grant_amount" or chat_id != self.admin_id or not target:
            return
        amount = parse_amount(message.get("text") or "")
        if amount is None:
            self.tg.send_message(
                chat_id,
                "Jumlah tidak valid — harus bilangan bulat positif "
                "(contoh: 50000).\n"
                "Ketik jumlah yang benar, atau /batal untuk batalkan.")
            return
        self.store.clear_state(chat_id)
        self._grant_target_amount(chat_id, target, amount)

    def on_grant_choice(self, query, arg):
        """Admin menekan ✅/❌ pada konfirmasi ID tidak dikenal."""
        admin_chat = query["message"]["chat"]["id"]
        if query["from"]["id"] != self.admin_id:
            self.tg.answer_callback(query["id"], "Hanya admin.")
            return
        try:
            choice, target_s, amount_s = arg.split(":")
            target = int(target_s)
            amount = int(amount_s)
        except (ValueError, TypeError):
            self.tg.answer_callback(query["id"], "Data tidak valid.")
            return
        if choice == "y":
            self.tg.edit_text(
                admin_chat, query["message"]["message_id"],
                "ID dikonfirmasi — saldo diberikan.",
                reply_markup=None)
            self.tg.answer_callback(query["id"], "Saldo diberikan.")
            self._do_grant(admin_chat, target, amount)
        else:
            self.tg.edit_text(
                admin_chat, query["message"]["message_id"],
                "Dibatalkan — saldo tidak diberikan.",
                reply_markup=None)
            self.tg.answer_callback(query["id"], "Dibatalkan.")

    # -- pengumuman + log aktivitas --------------------------------------
    def _broadcast_announcement(self, text):
        """Kirim pengumuman ke semua user yang dikenal bot, kecuali
        admin. Jeda kecil antar pesan supaya tidak kena batas
        Telegram. Kembalikan (jumlah_ok, [chat_id gagal])."""
        body = "📢 <b>Pengumuman</b>\n\n" + esc(text)
        ok = 0
        failed = []
        for uid in self.store.list_all_user_ids():
            if uid == self.admin_id:
                continue
            res = self.tg.send_message(uid, body)
            if res and res.get("ok"):
                ok += 1
            else:
                failed.append(uid)
            time.sleep(0.05)
        return ok, failed

    def log_event(self, event_type, text):
        """Catat satu kejadian (satu baris teks) ke activity_log dan
        teruskan ke channel log bila diatur. Best-effort: bila kirim
        ke channel gagal, catat kegagalannya sekali ke activity_log
        (bukan tiap kejadian) dan jangan ganggu alur utama.
        TIDAK PERNAH mencatat token, API key, password, SN/token
        PPOB, atau isi bukti bayar."""
        try:
            self.store.add_activity_log(event_type, text)
        except Exception:
            log.warning("Gagal simpan activity_log (%s)", event_type,
                        exc_info=True)
            return
        dest = self.log_chat_id
        if not dest:
            return
        body = "📋 " + esc(text)
        try:
            res = self.tg.call(
                "sendMessage",
                {"chat_id": dest, "text": body, "parse_mode": "HTML"},
                timeout=5)
            ok = bool(res and res.get("ok"))
        except Exception as e:
            log.warning("Gagal kirim log ke channel %s: %s", dest, e)
            ok = False
        if ok:
            self._log_channel_broken = False
            return
        if not self._log_channel_broken:
            self._log_channel_broken = True
            try:
                self.store.add_activity_log(
                    "log_error",
                    "Gagal kirim log ke channel " + str(dest)
                    + " (" + event_type + ") — cek bot sudah jadi "
                    "admin di grup/channel itu.")
            except Exception:
                log.warning("Gagal catat kegagalan kirim log channel",
                            exc_info=True)

    @staticmethod
    def _who(chat_id, username=None):
        """Identitas ringkas untuk teks log: @username (id), nama
        depan (id), atau ID saja."""
        name = (username or "").strip()
        if name:
            if name.startswith("@") or " " in name:
                who = name
            else:
                who = "@" + name
            return who + " (" + str(chat_id) + ")"
        return "ID " + str(chat_id)

    def cmd_log(self, chat_id, args):
        """Admin: /log [jumlah] — 20 kejadian terakhir (maks 50)."""
        if chat_id != self.admin_id:
            self.tg.send_message(chat_id, "Perintah ini khusus admin.")
            return
        limit = 20
        if args:
            try:
                limit = int(args[0])
            except (TypeError, ValueError):
                self.tg.send_message(chat_id, self._log_usage())
                return
            if limit < 1 or limit > 50:
                self.tg.send_message(chat_id, self._log_usage())
                return
        rows = self.store.list_activity_log(limit=limit)
        if not rows:
            self.tg.send_message(chat_id, "Belum ada log aktivitas.")
            return
        lines = ["<b>Log aktivitas (" + str(len(rows))
                 + " terbaru):</b>\n"]
        for r in rows:
            line = ("• " + fmt_wib(r["created_at"]) + " — "
                    + esc(r["text"]))
            lines.append(line)
        self.tg.send_message(chat_id, "\n".join(lines))

    @staticmethod
    def _log_usage():
        return ("Cara pakai: <code>/log [jumlah]</code>\n"
                "Contoh: <code>/log</code> (20 terbaru) atau "
                "<code>/log 50</code> (maks 50).")

    def cmd_set_log(self, chat_id, args):
        """Admin: /set_log — atur grup/channel tujuan log. Tanpa
        argumen = lihat tujuan saat ini; 'hapus' = matikan."""
        if chat_id != self.admin_id:
            self.tg.send_message(chat_id, "Perintah ini khusus admin.")
            return
        if not args:
            dest = self.log_chat_id
            if dest is None:
                text = ("Log channel belum diatur (mati).\n\n"
                        + self._set_log_usage())
            else:
                text = ("Tujuan log channel: <code>" + esc(str(dest))
                        + "</code>.\n\n" + self._set_log_usage())
            self.tg.send_message(chat_id, text)
            return
        if args[0].lower() in ("hapus", "reset"):
            old = self.log_chat_id
            self.cfg["log_chat_id"] = None
            self.log_chat_id = None
            self._log_channel_broken = False
            if self.save_config():
                self.tg.send_message(
                    chat_id, "Log channel dimatikan.")
                self.log_event(
                    "admin",
                    "Tujuan log channel dimatikan oleh admin.")
            else:
                self.log_chat_id = old
                self.cfg["log_chat_id"] = old
                self.tg.send_message(
                    chat_id,
                    "⚠️ Gagal menyimpan config.json — log channel "
                    "tidak diubah.")
            return
        dest = self._parse_log_chat_id(" ".join(args))
        if dest is None:
            self.tg.send_message(chat_id, self._set_log_usage())
            return
        old = self.log_chat_id
        self.cfg["log_chat_id"] = dest
        self.log_chat_id = dest
        self._log_channel_broken = False
        if not self.save_config():
            self.log_chat_id = old
            self.cfg["log_chat_id"] = old
            self.tg.send_message(
                chat_id,
                "⚠️ Gagal menyimpan config.json — tujuan log tidak "
                "diubah.")
            return
        res = self.tg.send_message(
            dest, "✅ Log aktif — pesan tes dari bot PPOB.")
        if res and res.get("ok"):
            self.tg.send_message(
                chat_id,
                "✅ Log channel diatur ke <code>" + esc(str(dest))
                + "</code> — pesan tes terkirim.")
        else:
            self.tg.send_message(
                chat_id,
                "⚠️ Tujuan log disimpan (<code>" + esc(str(dest))
                + "</code>), tapi pesan tes GAGAL terkirim — pastikan "
                "bot sudah ditambahkan ke grup/channel itu sebagai "
                "admin, lalu coba lagi.")
            self.log_event(
                "log_error",
                "Pesan tes log ke " + str(dest) + " gagal terkirim — "
                "bot mungkin belum jadi admin di sana.")
        self.log_event(
            "admin",
            "Tujuan log channel diubah ke " + str(dest)
            + " oleh admin.")

    @staticmethod
    def _parse_log_chat_id(text):
        """'<chat_id>' dari /set_log: angka (boleh negatif, mis.
        -1001234567890) atau @username channel. Selain itu -> None."""
        t = (text or "").strip()
        if not t:
            return None
        if t.startswith("@") and len(t) > 1:
            return t
        try:
            n = int(t)
        except ValueError:
            return None
        return n if n != 0 else None

    @staticmethod
    def _set_log_usage():
        return ("Cara pakai: <code>/set_log &lt;chat_id&gt;</code>\n"
                "Contoh: <code>/set_log -1001234567890</code>\n"
                "Tambahkan bot ke grup/channel sebagai admin dulu, "
                "lalu cek ID-nya lewat @getmyid_bot (tambahkan ke "
                "grup) atau forward pesan dari channel ke "
                "@userinfobot.\n"
                "Lihat tujuan: <code>/set_log</code> • Matikan: "
                "<code>/set_log hapus</code>")

    def cmd_pengumuman(self, chat_id, raw_text):
        """Admin: /pengumuman — buat pengumuman + siarkan ke semua
        user. Tanpa argumen = tampilkan yang aktif; 'hapus'/'reset'
        = hapus semua pengumuman."""
        if chat_id != self.admin_id:
            self.tg.send_message(chat_id, "Perintah ini khusus admin.")
            return
        body = raw_text[len("/pengumuman"):].strip()
        if not body:
            rows = self.store.list_announcements(limit=1)
            text = self._announcements_text()
            if not rows:
                text += "\n\n" + self._pengumuman_usage()
            self.tg.send_message(chat_id, text)
            return
        if body.lower() in ("hapus", "reset"):
            self.store.delete_announcements()
            self.tg.send_message(chat_id, "Pengumuman dihapus.")
            return
        self.store.add_announcement(body)
        ok, failed = self._broadcast_announcement(body)
        short = body.replace("\n", " ")[:80]
        self.log_event(
            "announce",
            "Pengumuman dikirim oleh admin: \"" + short + "\" "
            "(disiarkan ke " + str(ok) + " user)")
        report = ("✅ Pengumuman disimpan dan disiarkan ke " + str(ok)
                  + " user.")
        if failed:
            names = ", ".join(str(x) for x in failed)
            report += ("\nGagal terkirim ke " + str(len(failed))
                       + " user: " + names)
        self.tg.send_message(chat_id, report)

    @staticmethod
    def _pengumuman_usage():
        return ("Cara pakai: <code>/pengumuman &lt;teks&gt;</code>\n"
                "Contoh: <code>/pengumuman Promo: pulsa XL 10rb minggu "
                "ini!</code>\n"
                "Pengumuman tersimpan dan langsung disiarkan ke semua "
                "user; tombol 📢 Pengumuman di menu utama menampilkan "
                "5 pengumuman terbaru. Lihat yang aktif: "
                "<code>/pengumuman</code> • Hapus: "
                "<code>/pengumuman hapus</code>")

    # -- dispatcher -----------------------------------------------------
    def handle_update(self, update):
        if "callback_query" in update:
            q = update["callback_query"]
            # Catat siapa yang mengakses bot (juga untuk /users).
            self.store.record_user(q.get("from", {}).get("id"),
                                   q.get("from", {}).get("username"))
            data = q.get("data", "")
            try:
                action, _, arg = data.partition(":")
                if action == "ppob":
                    self.on_ppob_menu(q)
                elif action == "menu":
                    self.on_main_menu(q, arg)
                elif action == "ppobcat":
                    self.on_ppob_category(q, arg)
                elif action == "ppobbrand":
                    self.on_ppob_brand(q, arg)
                elif action == "ppobpage":
                    self.on_ppob_page(q, arg)
                elif action == "ppobsku":
                    self.on_ppob_sku(q, arg)
                elif action == "ppaybal":
                    self.on_ppob_pay_balance(q, int(arg))
                elif action == "ppayqris":
                    self.on_ppob_pay_qris(q, int(arg))
                elif action == "ppayqrisdana":
                    self.on_ppob_pay_qris_choice(q, int(arg), QRIS_DANA)
                elif action == "ppayqrisshopee":
                    self.on_ppob_pay_qris_choice(q, int(arg), QRIS_SHOPEEPAY)
                elif action == "ppayman":
                    pid_s, _, mid = arg.rpartition(":")
                    self.on_ppob_pay_manual(q, int(pid_s), mid)
                elif action == "mbdel":
                    self.on_hapus_bayar_confirm(q, arg)
                elif action == "mbcancel":
                    self.on_hapus_bayar_cancel(q, arg)
                elif action == "ppaid":
                    self.on_ppob_paid(q, int(arg))
                elif action == "ppmeterok":
                    self.on_ppob_meter_ok(q, int(arg))
                elif action in ("ppmeterno", "ppmeterretype"):
                    self.on_ppob_meter_no(q, int(arg))
                elif action == "ppmeterretry":
                    self.on_ppob_meter_retry(q, int(arg))
                elif action == "ppmeterskip":
                    self.on_ppob_meter_skip(q, int(arg))
                elif action == "ppcancel":
                    self.on_ppob_cancel(q, int(arg))
                elif action == "pconfirm":
                    self.on_ppob_confirm(q, int(arg))
                elif action == "preject":
                    self.on_ppob_reject(q, int(arg))
                elif action == "hpconf":
                    self.on_harga_ppob_confirm(q, arg)
                elif action == "hpcancel":
                    self.on_harga_ppob_cancel(q, arg)
                elif action == "topup":
                    if arg == "custom":
                        self.on_topup_custom(q)
                    else:
                        self.on_topup_amount(q, int(arg))
                elif action == "topupqrisdana":
                    self.on_topup_qris_choice(q, int(arg), QRIS_DANA)
                elif action == "topupqrisshopee":
                    self.on_topup_qris_choice(q, int(arg), QRIS_SHOPEEPAY)
                elif action == "tpaid":
                    self.on_topup_paid(q, int(arg))
                elif action == "tcancel":
                    self.on_topup_cancel(q, int(arg))
                elif action == "tconfirm":
                    self.on_topup_confirm(q, int(arg))
                elif action == "treject":
                    self.on_topup_reject(q, int(arg))
                elif action == "attach":
                    self.on_attach_choice(q, arg)
                elif action == "hubungi":
                    self.on_hubungi(q)
                elif action == "reply":
                    self.on_reply(q, int(arg))
                elif action == "grant":
                    self.on_grant_choice(q, arg)
                else:
                    self.tg.answer_callback(q["id"], "Aksi tidak dikenal.")
            except (ValueError, KeyError) as e:
                log.warning("Callback rusak %r: %s", data, e)
                self.tg.answer_callback(q["id"], "Data tidak valid.")
            return
        msg = update.get("message")
        if not msg:
            return
        chat_id = msg["chat"]["id"]
        user = msg.get("from", {})
        is_admin = user.get("id") == self.admin_id
        text = (msg.get("text") or "").strip()
        # Catat siapa yang mengakses bot (juga untuk /users).
        self.store.record_user(user.get("id"), user.get("username"))
        if text.startswith("/batal"):
            # Batalkan langkah yang sedang berjalan (atau beri tahu
            # bila tidak ada).
            _st, _ref = self.store.get_state(chat_id)
            if _st in ("ppob_target", "ppob_confirm_meter"):
                self.on_cancel_ppob_target(chat_id)
            elif _st in ("grant_id", "grant_amount"):
                self.store.clear_state(chat_id)
                self.tg.send_message(chat_id, "Pemberian saldo dibatalkan.")
            elif _st == "topup_custom":
                self.store.clear_state(chat_id)
                self.tg.send_message(chat_id, "Top-up dibatalkan.")
            else:
                self.tg.send_message(
                    chat_id,
                    "Tidak ada yang sedang dibatalkan. "
                    "Ketik /start untuk menu utama.")
        elif text.startswith("/"):
            # Perintah lain membatalkan mode tulis (hubungi/balas/
            # target PPOB) agar tidak nyangkut; mode bukti bayar
            # tidak disentuh.
            _st, _ref = self.store.get_state(chat_id)
            if _st in ("contact", "reply", "grant_id", "grant_amount",
                       "ppob_target", "ppob_confirm_meter",
                       "topup_custom"):
                self.store.clear_state(chat_id)
        if text.startswith("/start"):
            self.cmd_start(chat_id)
        elif text.startswith("/topup"):
            self.cmd_topup(chat_id)
        elif text.startswith("/saldo"):
            self.cmd_saldo(chat_id)
        elif text.startswith("/bantuan") or text.startswith("/help"):
            self.cmd_help(chat_id, is_admin)
        elif text.startswith("/pesanan"):
            self.cmd_my_orders(chat_id)
        elif text.startswith("/users"):
            if is_admin:
                self.cmd_users_admin(chat_id)
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/transaksi"):
            if is_admin:
                self.cmd_transactions_admin(chat_id)
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/hubungi"):
            self.cmd_hubungi(chat_id, user)
        elif text.startswith("/kasih_saldo"):
            if is_admin:
                self.cmd_kasih_saldo(chat_id, text.split()[1:])
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/tambah_bayar"):
            if is_admin:
                self.cmd_tambah_bayar(chat_id, text.split()[1:])
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/hapus_bayar"):
            if is_admin:
                self.cmd_hapus_bayar(chat_id, text.split()[1:])
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/bayar"):
            if is_admin:
                self.cmd_bayar(chat_id)
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/ppob_sync"):
            if is_admin:
                self.cmd_ppob_sync(chat_id)
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/ppob_saldo"):
            if is_admin:
                self.cmd_ppob_saldo(chat_id)
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/ppob_markup"):
            if is_admin:
                self.cmd_ppob_markup(chat_id, text.split()[1:])
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/ppob_laporan"):
            if is_admin:
                self.cmd_ppob_laporan(chat_id)
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/harga_ppob"):
            if is_admin:
                self.cmd_harga_ppob(chat_id, text.split()[1:])
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/pengumuman"):
            if is_admin:
                self.cmd_pengumuman(chat_id, text)
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/log"):
            if is_admin:
                self.cmd_log(chat_id, text.split()[1:])
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/set_log"):
            if is_admin:
                self.cmd_set_log(chat_id, text.split()[1:])
            else:
                self.tg.send_message(chat_id, "Perintah ini khusus admin.")
        elif text.startswith("/cekstatus"):
            self.cmd_cekstatus(chat_id, text.split()[1:], is_admin)
        elif text.startswith("/cekpln"):
            self.cmd_cekpln(chat_id, text.split()[1:])
        elif text.startswith("/ppob"):
            self.cmd_ppob(chat_id)
        elif msg.get("photo"):
            state, _ref = self.store.get_state(chat_id)
            if state in ("ppob_target", "ppob_confirm_meter"):
                # Foto saat menunggu nomor tujuan / konfirmasi meter:
                # BUKAN bukti bayar.
                self.tg.send_message(
                    chat_id,
                    "Selesaikan dulu nomor tujuannya — foto "
                    "bukti bayar dikirim nanti setelah kamu bayar. "
                    "Ketik /batal untuk batalkan.")
            elif state == "contact":
                self.on_contact_message(msg)
            elif state == "reply" and is_admin:
                self.on_reply_message(msg)
            else:
                self.on_photo(msg)
        elif text:
            state, _ref = self.store.get_state(chat_id)
            if state == "ppob_target":
                self.on_ppob_target_message(msg)
            elif state == "ppob_confirm_meter":
                self.tg.send_message(
                    chat_id,
                    "Konfirmasi dulu nama pelanggan di atas — ketuk "
                    "\"✅ Benar — Lanjut Bayar\" atau "
                    "\"❌ Salah — Ketik Ulang\". Ketik /batal untuk "
                    "batalkan.")
            elif state == "grant_id":
                self.on_grant_id_message(msg)
            elif state == "grant_amount":
                self.on_grant_amount_message(msg)
            elif state == "topup_custom":
                self.on_topup_custom_message(msg)
            elif state == "contact":
                self.on_contact_message(msg)
            elif state == "reply" and is_admin:
                self.on_reply_message(msg)
            else:
                self.tg.send_message(
                    chat_id, "Ketik /start untuk menu utama, /bantuan untuk bantuan.")

    def run(self):
        log.info("Bot PPOB jalan (v%s). Admin: %s", VERSION, self.admin_id)
        if self.auto_verify and self.ocr_available:
            log.info("OCR AKTIF (tesseract ditemukan) — nominal cocok = "
                     "tombol 'Saya Sudah Bayar' muncul ke pembeli; tidak "
                     "cocok = bukti ke admin.")
        elif self.auto_verify:
            log.warning("OCR NONAKTIF: tesseract tidak ditemukan — "
                        "semua bukti bayar ke admin "
                        "(pasang: apt install tesseract-ocr).")
        else:
            log.info("OCR dimatikan (auto_verify: false) — semua bukti "
                     "bayar ke admin.")
        if self.ppob_enabled:
            self._ppob_checker_started = True
            threading.Thread(target=self._ppob_checker_loop,
                             daemon=True).start()
            log.info("Pemeriksa PPOB DigiFlazz aktif (cek tiap %s dtk, "
                     "maks %s dtk per order).",
                     self.ppob_check_interval, self.ppob_check_max_age)
        else:
            log.info("PPOB nonaktif (username / Production Key DigiFlazz "
                     "belum lengkap atau enabled: false).")
        offset = self.store.get_offset()
        while True:
            res = self.tg.get_updates(offset)
            if not res.get("ok"):
                desc = str(res.get("description", ""))
                if res.get("error_code") == 401:
                    log.error("Token bot salah (401 Unauthorized). Periksa "
                              "bot_token di config.json lalu restart.")
                    sys.exit(1)
                log.warning("getUpdates gagal: %s — coba lagi 5 dtk",
                            desc[:200])
                time.sleep(5)
                continue
            for update in res.get("result", []):
                offset = max(offset, int(update.get("update_id", 0)) + 1)
                try:
                    self.handle_update(update)
                except Exception:
                    log.exception("Gagal proses update %s",
                                  update.get("update_id"))
            self.store.set_offset(offset)


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else \
        "/opt/ppob-bot/config.json"
    try:
        cfg = load_config(cfg_path)
    except FileNotFoundError:
        log.error("Config tidak ditemukan: %s — jalankan install.sh dulu.",
                  cfg_path)
        sys.exit(1)
    except json.JSONDecodeError as e:
        log.error("Config rusak (%s): %s", cfg_path, e)
        sys.exit(1)
    if not cfg.get("bot_token"):
        log.error("bot_token kosong di %s — isi token bot Telegram dulu.",
                  cfg_path)
        sys.exit(1)

    def _stop(signum, frame):
        log.info("Berhenti (sinyal %s).", signum)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    PpobBot(cfg, cfg_path).run()


if __name__ == "__main__":
    main()
