"""Kanal notifikasi Telegram untuk alert device (tamper, offline, online, kuota).

Penyaringan (jeda tamper, konfirmasi offline, coba ulang, kursor) ada di
app/alert_notifier.py; modul ini hanya menyusun pesan dan mengirimnya lewat
Telegram Bot API ke semua chat di TELEGRAM_CHAT_IDS. Jenis yang dikirim: TYPES.

Konfigurasi (env):
  TELEGRAM_BOT_TOKEN  token dari @BotFather. Kosong = kanal mati.
  TELEGRAM_CHAT_IDS   satu atau beberapa chat id dipisah koma (chat pribadi
                      atau grup; id grup diawali tanda minus).
"""
import asyncio
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html import escape

from . import alert_notifier, models
from .alert_notifier import fmt_time, is_test_tamper

_HTTP_TIMEOUT_S = 10
# Hanya alat diusik (10 Des 2026): pesan tersambung/terputus/kuota dihentikan
# supaya grup tidak kebanjiran pesan. Tambahkan "offline", "online",
# "low_quota" di sini untuk menyalakannya lagi.
TYPES = {"tamper"}


def _config() -> tuple[str, list[str]]:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chats = [c.strip() for c in os.getenv("TELEGRAM_CHAT_IDS", "").split(",") if c.strip()]
    return token, chats


def is_configured() -> bool:
    token, chats = _config()
    return bool(token and chats)


def _call_api(token: str, method: str, params: dict) -> tuple[str, str]:
    """Panggil Bot API (blocking, dijalankan lewat to_thread).
    Hasil: ("ok"|"retry"|"fail", keterangan)."""
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(params).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S):
            return "ok", ""
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode()).get("description", "")
        except Exception:
            detail = ""
        # 429 (rate limit) dan 5xx bisa pulih sendiri; 400/401/403 (chat id
        # salah, token salah, bot diblokir) tidak akan berubah kalau dicoba lagi.
        kind = "retry" if exc.code == 429 or exc.code >= 500 else "fail"
        return kind, f"HTTP {exc.code} {detail}".strip()
    except Exception as exc:  # timeout, DNS, koneksi ditolak
        return "retry", str(exc)


async def _send(method: str, params_per_chat: dict) -> tuple[bool, list[dict]]:
    """Kirim ke semua chat. Hasil: (perlu_dicoba_lagi, hasil per chat)."""
    token, chats = _config()
    results, retry = [], False
    for chat in chats:
        kind, detail = await asyncio.to_thread(_call_api, token, method, {"chat_id": chat, **params_per_chat})
        results.append({"chatId": chat, "status": kind, "detail": detail})
        if kind == "retry":
            retry = True
        elif kind == "fail":
            print(f"[telegram] {method} ke chat {chat} gagal permanen: {detail}", flush=True)
    return retry, results


def _position_lines(device: models.Device | None, label: str) -> list[str]:
    if device is None or device.last_lat is None or device.last_lng is None:
        return [f"{label}: belum ada data"]
    lat, lng = device.last_lat, device.last_lng
    link = f"https://www.google.com/maps?q={lat:.6f},{lng:.6f}"
    lines = [f'{label}: <a href="{link}">{lat:.6f}, {lng:.6f}</a>']
    if device.last_speed_knots is not None:
        lines.append(f"Kecepatan: {device.last_speed_knots * 1.852:.1f} km/jam")
    if device.data_source:
        lines.append(f"Jalur data: {escape(device.data_source)}")
    return lines


def build_message(alert: models.DeviceAlert, device: models.Device | None) -> str:
    name = f" ({escape(device.name)})" if device is not None and device.name else ""
    head_device = f"Alat: <b>{escape(alert.device_sn)}</b>{name}"
    when = f"Waktu: {fmt_time(alert.created_at)}"

    if alert.type == "tamper":
        test = is_test_tamper(alert)
        title = "🧪 <b>[UJI] Simulasi tamper</b>" if test else "🚨 <b>PERINGATAN: alat diusik!</b>"
        lines = [title, head_device, when, *_position_lines(device, "Posisi")]
        if test:
            lines.append("Ini simulasi dari perintah server, bukan guncangan asli.")
        else:
            lines.append("Segera periksa kendaraan.")
    elif alert.type == "offline":
        lines = [
            "⚠️ <b>Koneksi alat terputus</b>",
            head_device,
            when,
            f"Tidak tersambung lebih dari {alert_notifier.offline_confirm_minutes()} menit. "
            "Kemungkinan daya dicabut atau sinyal hilang.",
            *_position_lines(device, "Posisi terakhir"),
            f"Data terakhir: {fmt_time(device.last_transmitted_at if device else None)}",
        ]
    elif alert.type == "online":
        lines = ["✅ <b>Alat tersambung kembali</b>", head_device, when, *_position_lines(device, "Posisi")]
    elif alert.type == "low_quota":
        lines = [
            "📶 <b>Kuota SIM diduga habis</b>",
            head_device,
            when,
            "Sesi data GSM gagal berulang kali; alat mengirim lewat WiFi. Isi ulang kuota SIM.",
        ]
    else:
        lines = [f"ℹ️ <b>{escape(alert.type)}</b>", head_device, when, escape(alert.message)]
    return "\n".join(lines)


async def notify(alert: models.DeviceAlert, device: models.Device | None) -> bool:
    """Kirim satu alert. True kalau perlu dicoba lagi nanti."""
    retry, _ = await _send(
        "sendMessage",
        {"text": build_message(alert, device), "parse_mode": "HTML", "disable_web_page_preview": True},
    )
    if retry:
        return True
    # Pin peta di bawah pesan tamper asli, supaya lokasi langsung terlihat
    # tanpa membuka tautan. Gagal di sini tidak mengulang pesan utamanya.
    if (alert.type == "tamper" and not is_test_tamper(alert)
            and device is not None and device.last_lat is not None and device.last_lng is not None):
        await _send("sendLocation", {"latitude": device.last_lat, "longitude": device.last_lng})
    return False


async def send_test_message() -> list[dict]:
    """Untuk POST /notifications/telegram/test: kirim pesan uji ke semua chat."""
    text = (
        "🔔 <b>Tes notifikasi Skripsi GPS</b>\n"
        f"Waktu: {fmt_time(datetime.now(timezone.utc))}\n"
        "Kalau pesan ini masuk, notifikasi alat diusik akan dikirim ke chat ini."
    )
    _, results = await _send("sendMessage", {"text": text, "parse_mode": "HTML"})
    return results


def start_notifier(loop: asyncio.AbstractEventLoop):
    if not is_configured():
        print("[telegram] TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_IDS belum diset -- notifikasi Telegram mati.", flush=True)
        return
    alert_notifier.start(loop, "telegram", notify, TYPES)
