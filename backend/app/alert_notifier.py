"""Penyalur alert device ke kanal notifikasi luar (Telegram, push HP/browser).

Sumber kejadiannya tabel `device_alerts` -- tabel yang sama yang dibaca app
untuk pop-up di layar. Apa pun yang membuat alert (telemetry lewat MQTT/HTTP,
Last Will "offline" dari broker) otomatis ikut disalurkan, tanpa menyentuh
jalur ingest. Kalau kanal luar lambat atau gagal, penyimpanan telemetry tidak
ikut tertahan.

Setiap kanal punya tugas latar sendiri (kursor, jeda, dan antrean coba-ulang
sendiri), jadi Telegram yang sedang gangguan tidak menahan push, dan
sebaliknya. Aturan penyaringan sama untuk semua kanal:
- kursor mulai dari alert terakhir saat API start (restart tidak mengirim
  ulang riwayat);
- alert lebih tua dari STALE_AFTER dilewati (tidak ada banjir pesan basi
  setelah gangguan panjang);
- tamper: satu pesan per kejadian (TAMPER_COOLDOWN per device);
- offline: baru dikirim kalau tidak disusul online dalam OFFLINE_CONFIRM;
  putus-sambung yang lebih singkat dibuang dua-duanya;
- gangguan sementara di kanal (notify() mengembalikan True) dicoba lagi di
  putaran berikutnya.
"""
import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from . import models
from .database import async_session

POLL_S = 2
STALE_AFTER = timedelta(minutes=10)
# Firmware membuat satu alert tamper per titik data selama alarm berbunyi
# (bisa beberapa dalam hitungan detik). Ke kanal luar cukup satu pesan per
# kejadian; pop-up di layar app tetap menerima semuanya.
TAMPER_COOLDOWN = timedelta(seconds=60)
# Alat yang sinyalnya lemah bisa putus-sambung tiap puluhan detik (terlihat
# 10 Des 2026: online/offline tiap ±37 detik setelah dinyalakan).
OFFLINE_CONFIRM = timedelta(minutes=2)
# Jenis alert yang BISA disalurkan. Tiap kanal memilih sendiri lewat
# start(..., types=...); per 10 Des 2026 Telegram dan push hanya "tamper"
# (permintaan: cukup notifikasi alat diusik, supaya tidak terlalu banyak pesan).
NOTIFY_TYPES = {"tamper", "offline", "online", "low_quota"}
WIB = timezone(timedelta(hours=7), "WIB")

# notify(alert, device) -> True kalau gagal sementara dan perlu dicoba lagi.
Notify = Callable[[models.DeviceAlert, models.Device | None], Awaitable[bool]]

_TASKS: dict[str, asyncio.Task] = {}


def fmt_time(value: datetime | None) -> str:
    if value is None:
        return "-"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(WIB).strftime("%d-%m-%Y %H:%M:%S WIB")


def is_test_tamper(alert: models.DeviceAlert) -> bool:
    return alert.type == "tamper" and alert.message.startswith("[UJI]")


def offline_confirm_minutes() -> int:
    return int(OFFLINE_CONFIRM.total_seconds() // 60)


async def _load_device(db, sn: str) -> models.Device | None:
    return (await db.execute(select(models.Device).where(models.Device.sn == sn))).scalar_one_or_none()


async def watch(name: str, notify: Notify, types: set[str] = NOTIFY_TYPES):
    async with async_session() as db:
        cursor = (await db.execute(select(func.max(models.DeviceAlert.id)))).scalar() or 0
    last_tamper: dict[str, datetime] = {}
    pending_offline: dict[str, tuple[models.DeviceAlert, datetime]] = {}
    never = datetime.min.replace(tzinfo=timezone.utc)
    print(f"[{name}] Notifikasi aktif ({', '.join(sorted(types))}), mulai setelah alert id {cursor}", flush=True)

    while True:
        try:
            async with async_session() as db:
                alerts = (await db.execute(
                    select(models.DeviceAlert)
                    .where(models.DeviceAlert.id > cursor)
                    .order_by(models.DeviceAlert.id)
                    .limit(50)
                )).scalars().all()
                for alert in alerts:
                    now = datetime.now(timezone.utc)
                    created = alert.created_at
                    if created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                    skip = None
                    if alert.type not in types:
                        skip = "tipe tidak dikirim"
                    elif now - created > STALE_AFTER:
                        skip = "sudah basi"
                    elif alert.type == "tamper" and now - last_tamper.get(alert.device_sn, never) < TAMPER_COOLDOWN:
                        skip = "masih dalam jeda tamper 60 s"
                    elif alert.type == "offline":
                        pending_offline[alert.device_sn] = (alert, created)
                        skip = "ditahan, menunggu konfirmasi offline"
                    elif alert.type == "online" and pending_offline.pop(alert.device_sn, None) is not None:
                        skip = "putus-sambung singkat (offline belum dikirim)"
                    if skip is None:
                        if await notify(alert, await _load_device(db, alert.device_sn)):
                            print(f"[{name}] Alert {alert.id} gagal sementara; dicoba lagi", flush=True)
                            break
                        if alert.type == "tamper":
                            last_tamper[alert.device_sn] = now
                        print(f"[{name}] Alert {alert.id} ({alert.type} {alert.device_sn}) terkirim", flush=True)
                    else:
                        print(f"[{name}] Alert {alert.id} ({alert.type}) dilewati: {skip}", flush=True)
                    cursor = alert.id

                # Offline yang sudah lewat jeda konfirmasi tanpa disusul online.
                for sn, (alert, created) in list(pending_offline.items()):
                    if datetime.now(timezone.utc) - created < OFFLINE_CONFIRM:
                        continue
                    device = await _load_device(db, sn)
                    if device is not None and device.online:
                        pending_offline.pop(sn)  # sudah online lagi lewat jalur lain
                        continue
                    if await notify(alert, device):
                        print(f"[{name}] Alert {alert.id} gagal sementara; dicoba lagi", flush=True)
                        break
                    pending_offline.pop(sn)
                    print(f"[{name}] Alert {alert.id} (offline {sn}) terkirim setelah konfirmasi", flush=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[{name}] Error: {exc}", flush=True)
        await asyncio.sleep(POLL_S)


def start(loop: asyncio.AbstractEventLoop, name: str, notify: Notify, types: set[str] = NOTIFY_TYPES):
    if name not in _TASKS:
        _TASKS[name] = loop.create_task(watch(name, notify, types))


def stop_all():
    for task in _TASKS.values():
        task.cancel()
    _TASKS.clear()
