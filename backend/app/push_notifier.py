"""Kanal push notification ke HP Android dan browser (Firebase Cloud Messaging).

Pop-up muncul di perangkat walaupun aplikasi atau tab sedang ditutup. Setiap
perangkat yang login dan mengizinkan notifikasi mendaftarkan token FCM-nya
lewat POST /push/tokens (tabel push_tokens). Penyaringan alert (jeda tamper,
konfirmasi offline, coba ulang) ada di app/alert_notifier.py.

Pengiriman memakai FCM HTTP v1 API dengan service account Firebase:
  FCM_SERVICE_ACCOUNT_JSON  isi file JSON service account (Firebase console ->
                            Project settings -> Service accounts -> Generate new
                            private key), boleh mentah atau di-base64. Kosong =
                            kanal mati.

Bentuk pesan:
- Android: blok `android.notification` -> sistem menampilkan pop-up sendiri
  walau app mati. Tamper memakai channel "tamper_alarm" (importance tinggi,
  heads-up, suara sirene); status lain memakai "device_status".
- Web: data saja -> service worker (web/firebase-messaging-sw.js) yang
  menampilkan notifikasinya, supaya klik notifikasi bisa membuka tab app.
- Token yang ditolak FCM sebagai tidak terdaftar lagi (app di-uninstall,
  izin dicabut) otomatis dihapus.
"""
import asyncio
import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import jwt
from sqlalchemy import delete, select

from . import alert_notifier, models
from .alert_notifier import fmt_time, is_test_tamper
from .database import async_session

_HTTP_TIMEOUT_S = 10
_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
# Notifikasi yang tertunda (HP mati/tanpa sinyal) dibuang FCM setelah ini;
# alarm tamper setengah jam kemudian sudah tidak berguna.
_TTL_S = 1800

_service_account: dict | None = None
_access_token: tuple[str, float] | None = None
# alert id -> token yang sudah menerima; supaya coba-ulang (sebagian token
# gagal sementara) tidak mengirim dobel ke token yang sudah berhasil.
_delivered: dict[int, set[str]] = {}
# Hanya alat diusik, sama seperti Telegram. Pesan offline/online/kuota tetap
# tersusun di build_content() kalau nanti mau dinyalakan.
TYPES = {"tamper"}


def _load_service_account() -> dict | None:
    global _service_account
    if _service_account is not None:
        return _service_account
    raw = os.getenv("FCM_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        return None
    try:
        if not raw.startswith("{"):
            raw = base64.b64decode(raw).decode()
        data = json.loads(raw)
        for key in ("project_id", "client_email", "private_key", "token_uri"):
            if not data.get(key):
                raise ValueError(f"field '{key}' kosong")
    except Exception as exc:
        print(f"[push] FCM_SERVICE_ACCOUNT_JSON tidak valid: {exc}", flush=True)
        return None
    _service_account = data
    return data


def is_configured() -> bool:
    return _load_service_account() is not None


def _get_access_token(force_refresh: bool = False) -> str:
    """OAuth2 access token dari service account (JWT RS256 -> token_uri),
    di-cache sampai 5 menit sebelum kedaluwarsa. Blocking."""
    global _access_token
    if not force_refresh and _access_token and _access_token[1] - time.time() > 300:
        return _access_token[0]
    sa = _load_service_account()
    now = int(time.time())
    assertion = jwt.encode(
        {"iss": sa["client_email"], "scope": _SCOPE, "aud": sa["token_uri"], "iat": now, "exp": now + 3600},
        sa["private_key"],
        algorithm="RS256",
    )
    body = urllib.parse.urlencode(
        {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}
    ).encode()
    req = urllib.request.Request(sa["token_uri"], data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:
        data = json.loads(resp.read().decode())
    _access_token = (data["access_token"], time.time() + int(data.get("expires_in", 3600)))
    return _access_token[0]


def _post_message(message: dict) -> tuple[str, str]:
    """Kirim satu pesan FCM (blocking). Hasil: ("ok"|"retry"|"fail"|"unregistered", keterangan)."""
    sa = _load_service_account()
    url = f"https://fcm.googleapis.com/v1/projects/{sa['project_id']}/messages:send"
    for attempt in (1, 2):
        try:
            token = _get_access_token(force_refresh=attempt == 2)
        except Exception as exc:
            return "retry", f"gagal ambil access token: {exc}"
        req = urllib.request.Request(
            url, data=json.dumps({"message": message}).encode(), method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S):
                return "ok", ""
        except urllib.error.HTTPError as exc:
            try:
                err = json.loads(exc.read().decode()).get("error", {})
            except Exception:
                err = {}
            detail = f"HTTP {exc.code} {err.get('status', '')} {err.get('message', '')}".strip()
            codes = {d.get("errorCode") for d in err.get("details", []) if isinstance(d, dict)}
            if exc.code == 401 and attempt == 1:
                continue  # access token kedaluwarsa/dicabut: ambil baru, coba sekali lagi
            if exc.code == 404 or "UNREGISTERED" in codes:
                return "unregistered", detail
            if exc.code == 400 and "registration token" in err.get("message", "").lower():
                return "unregistered", detail
            if exc.code == 429 or exc.code >= 500:
                return "retry", detail
            return "fail", detail
        except Exception as exc:
            return "retry", str(exc)
    return "fail", "HTTP 401 setelah refresh token"


def build_content(alert: models.DeviceAlert, device: models.Device | None) -> tuple[str, str]:
    """Judul dan isi notifikasi (teks biasa, pendek: layar kunci memotongnya)."""
    label = alert.device_sn + (f" ({device.name})" if device is not None and device.name else "")
    when = fmt_time(alert.created_at)
    if alert.type == "tamper":
        if is_test_tamper(alert):
            return "🧪 [UJI] Simulasi tamper", f"{label} · {when}. Simulasi dari perintah server."
        return "🚨 Alat diusik!", f"{label} · {when}. Segera periksa kendaraan. Ketuk untuk lihat posisi."
    if alert.type == "offline":
        return ("⚠️ Koneksi alat terputus",
                f"{label} tidak tersambung lebih dari {alert_notifier.offline_confirm_minutes()} menit "
                f"(sejak {when}). Daya dicabut atau sinyal hilang.")
    if alert.type == "online":
        return "✅ Alat tersambung kembali", f"{label} · {when}"
    if alert.type == "low_quota":
        return "📶 Kuota SIM diduga habis", f"{label} mengirim lewat WiFi. Isi ulang kuota SIM."
    return alert.type, alert.message


def build_message(token: str, platform: str, alert_type: str, title: str, body: str,
                  data: dict[str, str], test_tamper: bool = False) -> dict:
    real_tamper = alert_type == "tamper" and not test_tamper
    payload = {"token": token, "data": {**data, "type": alert_type, "title": title, "body": body}}
    if platform == "android":
        notification = {
            "title": title,
            "body": body,
            "channel_id": "tamper_alarm" if alert_type == "tamper" else "device_status",
            "sound": "tamper_alarm" if real_tamper else "default",
            "icon": "ic_notification",
            "color": "#D32F2F" if alert_type == "tamper" else "#1565C0",
            "notification_priority": "PRIORITY_MAX" if alert_type == "tamper" else "PRIORITY_DEFAULT",
            "visibility": "PUBLIC",
        }
        if alert_type in ("offline", "online"):
            # Satu notifikasi status koneksi per alat: "online" menggantikan "offline".
            notification["tag"] = f"conn-{data.get('sn', '')}"
        payload["android"] = {"priority": "HIGH", "ttl": f"{_TTL_S}s", "notification": notification}
    else:
        payload["webpush"] = {"headers": {"Urgency": "high", "TTL": str(_TTL_S)}}
    return payload


async def _tokens() -> list[models.PushToken]:
    async with async_session() as db:
        return list((await db.execute(select(models.PushToken))).scalars().all())


async def _delete_tokens(tokens: list[str]):
    if not tokens:
        return
    async with async_session() as db:
        await db.execute(delete(models.PushToken).where(models.PushToken.token.in_(tokens)))
        await db.commit()
    print(f"[push] {len(tokens)} token tidak terdaftar lagi, dihapus", flush=True)


async def _send_to_all(alert_type: str, title: str, body: str, data: dict[str, str],
                       test_tamper: bool = False, skip: set[str] | None = None) -> tuple[list[dict], set[str]]:
    """Kirim ke semua token terdaftar. Hasil: (hasil per token, token yang berhasil)."""
    results, ok, dead = [], set(), []
    for row in await _tokens():
        if skip and row.token in skip:
            continue
        message = build_message(row.token, row.platform, alert_type, title, body, data, test_tamper)
        kind, detail = await asyncio.to_thread(_post_message, message)
        results.append({"platform": row.platform, "token": row.token[:12] + "…", "status": kind, "detail": detail})
        if kind == "ok":
            ok.add(row.token)
        elif kind == "unregistered":
            dead.append(row.token)
        elif kind == "fail":
            print(f"[push] Gagal permanen ke token {row.token[:12]}… ({row.platform}): {detail}", flush=True)
    await _delete_tokens(dead)
    return results, ok


async def notify(alert: models.DeviceAlert, device: models.Device | None) -> bool:
    """Kirim satu alert ke semua perangkat. True kalau ada yang perlu dicoba lagi."""
    title, body = build_content(alert, device)
    data = {"sn": alert.device_sn, "alertId": str(alert.id)}
    done = _delivered.setdefault(alert.id, set())
    results, ok = await _send_to_all(alert.type, title, body, data, is_test_tamper(alert), skip=done)
    done |= ok
    if any(r["status"] == "retry" for r in results):
        return True
    _delivered.pop(alert.id, None)
    return False


async def send_test_message() -> list[dict]:
    """Untuk POST /notifications/push/test: pop-up uji ke semua perangkat."""
    title = "🔔 Tes notifikasi Skripsi GPS"
    body = f"{fmt_time(datetime.now(timezone.utc))}. Pop-up alat diusik akan muncul seperti ini."
    results, _ = await _send_to_all("test", title, body, {"sn": ""})
    return results


def start_notifier(loop: asyncio.AbstractEventLoop):
    if not is_configured():
        print("[push] FCM_SERVICE_ACCOUNT_JSON belum diset -- push notification mati.", flush=True)
        return
    alert_notifier.start(loop, "push", notify, TYPES)
