import 'dart:async';
import 'dart:convert';

import 'package:firebase_core/firebase_core.dart';
import 'package:firebase_messaging/firebase_messaging.dart';
import 'package:flutter/foundation.dart';
import 'package:flutter_local_notifications/flutter_local_notifications.dart';
import 'package:http/http.dart' as http;

import '../config/backend_config.dart';
import '../firebase_options.dart';
import '../models/device_alert.dart';
import '../utils/formatters.dart';
import 'auth_service.dart';

enum PushPermission { unsupported, unknown, granted, denied }

/// Notifikasi pop-up sistem "alat diusik" di HP Android dan browser.
///
/// Dua jalur, supaya pop-up muncul baik aplikasi dibuka maupun ditutup:
/// 1. **Aplikasi/tab tertutup atau di latar**: push dari backend lewat Firebase
///    Cloud Messaging (backend/app/push_notifier.py). Android menampilkannya
///    sendiri (channel `tamper_alarm`); web lewat web/firebase-messaging-sw.js.
/// 2. **Aplikasi terbuka**: FCM tidak menampilkan apa-apa saat app di depan,
///    jadi pop-up ditampilkan di sini, dari pesan FCM ([FirebaseMessaging.onMessage])
///    maupun dari alert yang ditemukan polling app ([showDeviceAlert]). Jalur
///    polling tetap jalan walau server belum dikonfigurasi FCM.
/// Pop-up dari dua sumber untuk alert yang sama hanya tampil sekali (id alert).
///
/// Izin: Android 13+ meminta otomatis setelah login. Browser hanya boleh
/// meminta izin setelah user menekan tombol (kalau diminta otomatis, browser
/// bisa memblokir situs selamanya), jadi di web lewat tombol lonceng di header.
class PushService {
  PushService._();
  static final PushService instance = PushService._();

  /// Opsional: VAPID key "Web Push certificates" dari Firebase console. Kosong =
  /// pakai kunci bawaan Firebase (cukup untuk project ini).
  static const String _vapidKey = String.fromEnvironment('FCM_VAPID_KEY');

  static const _tamperChannel = AndroidNotificationChannel(
    'tamper_alarm',
    'Alat diusik',
    description: 'Peringatan saat alat pelacak diguncang atau diusik',
    importance: Importance.max,
    sound: RawResourceAndroidNotificationSound('tamper_alarm'),
    audioAttributesUsage: AudioAttributesUsage.alarm,
  );
  static const _statusChannel = AndroidNotificationChannel(
    'device_status',
    'Status alat',
    description: 'Informasi status alat dan pesan uji',
    importance: Importance.high,
  );

  final FlutterLocalNotificationsPlugin _local =
      FlutterLocalNotificationsPlugin();
  final ValueNotifier<PushPermission> permission = ValueNotifier(
    PushPermission.unknown,
  );
  final Set<String> _shownAlertIds = {};

  bool _initStarted = false;
  bool _localReady = false;
  bool _firebaseReady = false;
  bool _signedIn = false;
  String? _token;
  StreamSubscription<String>? _tokenRefreshSub;

  bool get isSupported =>
      kIsWeb || defaultTargetPlatform == TargetPlatform.android;

  bool get _isAndroid =>
      !kIsWeb && defaultTargetPlatform == TargetPlatform.android;

  /// Dipanggil sekali di main(). Tidak pernah melempar error: kalau Firebase
  /// atau notifikasi gagal disiapkan, aplikasi tetap jalan tanpa pop-up.
  Future<void> init() async {
    if (_initStarted) return;
    _initStarted = true;
    if (!isSupported) {
      permission.value = PushPermission.unsupported;
      return;
    }
    try {
      await _local.initialize(
        settings: const InitializationSettings(
          android: AndroidInitializationSettings('ic_notification'),
          web: WebInitializationSettings(),
        ),
      );
      final android = _local
          .resolvePlatformSpecificImplementation<
            AndroidFlutterLocalNotificationsPlugin
          >();
      await android?.createNotificationChannel(_tamperChannel);
      await android?.createNotificationChannel(_statusChannel);
      _localReady = true;
    } catch (e) {
      debugPrint('[push] notifikasi lokal tidak tersedia: $e');
    }
    try {
      await Firebase.initializeApp(
        options: kIsWeb ? DefaultFirebaseOptions.web : null,
      );
      _firebaseReady = await FirebaseMessaging.instance.isSupported();
      if (_firebaseReady) {
        FirebaseMessaging.onMessage.listen(_onForegroundMessage);
      }
    } catch (e) {
      debugPrint('[push] Firebase Messaging tidak tersedia: $e');
    }
    await refreshPermission();
  }

  Future<void> refreshPermission() async {
    if (!isSupported) return;
    try {
      if (_firebaseReady) {
        final settings = await FirebaseMessaging.instance
            .getNotificationSettings();
        permission.value = switch (settings.authorizationStatus) {
          AuthorizationStatus.authorized ||
          AuthorizationStatus.provisional => PushPermission.granted,
          AuthorizationStatus.denied ||
          AuthorizationStatus.deniedPermanently => PushPermission.denied,
          AuthorizationStatus.notDetermined => PushPermission.unknown,
        };
      } else if (kIsWeb) {
        final web = _local
            .resolvePlatformSpecificImplementation<
              WebFlutterLocalNotificationsPlugin
            >();
        permission.value = switch (web?.permissionStatus) {
          WebNotificationPermission.granted => PushPermission.granted,
          WebNotificationPermission.denied => PushPermission.denied,
          _ => PushPermission.unknown,
        };
      } else if (_isAndroid) {
        final android = _local
            .resolvePlatformSpecificImplementation<
              AndroidFlutterLocalNotificationsPlugin
            >();
        final enabled = await android?.areNotificationsEnabled();
        permission.value = enabled == true
            ? PushPermission.granted
            : PushPermission.unknown;
      }
    } catch (e) {
      debugPrint('[push] gagal membaca izin notifikasi: $e');
    }
  }

  /// Minta izin notifikasi. Di web WAJIB dipanggil dari tap tombol.
  /// Setelah diizinkan, perangkat langsung didaftarkan ke backend.
  Future<PushPermission> requestPermission() async {
    if (!isSupported) return PushPermission.unsupported;
    try {
      if (_firebaseReady) {
        await FirebaseMessaging.instance.requestPermission(
          alert: true,
          badge: true,
          sound: true,
        );
      } else if (kIsWeb) {
        await _local
            .resolvePlatformSpecificImplementation<
              WebFlutterLocalNotificationsPlugin
            >()
            ?.requestNotificationsPermission();
      } else if (_isAndroid) {
        await _local
            .resolvePlatformSpecificImplementation<
              AndroidFlutterLocalNotificationsPlugin
            >()
            ?.requestNotificationsPermission();
      }
    } catch (e) {
      debugPrint('[push] permintaan izin gagal: $e');
    }
    await refreshPermission();
    if (permission.value == PushPermission.granted && _signedIn) {
      await _registerToken();
    }
    return permission.value;
  }

  /// Setelah login / sesi dipulihkan.
  Future<void> onSignedIn() async {
    _signedIn = true;
    await init();
    if (permission.value == PushPermission.granted) {
      await _registerToken();
    } else if (_isAndroid && permission.value == PushPermission.unknown) {
      // Android boleh menampilkan dialog izin tanpa tap user.
      await requestPermission();
    }
  }

  /// Sebelum logout (token login masih ada): perangkat ini berhenti menerima push.
  Future<void> onSignedOut() async {
    _signedIn = false;
    await _tokenRefreshSub?.cancel();
    _tokenRefreshSub = null;
    final token = _token;
    _token = null;
    if (token == null) return;
    try {
      await http
          .post(
            Uri.parse('${BackendConfig.baseUrl}/push/tokens/delete'),
            headers: {
              'Content-Type': 'application/json',
              ...AuthService.bearerHeader,
            },
            body: jsonEncode({
              'token': token,
              'platform': kIsWeb ? 'web' : 'android',
            }),
          )
          .timeout(const Duration(seconds: 8));
      // ignore: deprecated_member_use
      await FirebaseMessaging.instance.deleteToken();
    } catch (e) {
      debugPrint('[push] gagal mencabut token: $e');
    }
  }

  // getToken()/onTokenRefresh/deleteToken ditandai deprecated di
  // firebase_messaging 17 demi register()/onRegistered, tapi API baru itu
  // memberi Firebase Installation ID untuk model "direct send" yang berbeda.
  // Backend memakai FCM HTTP v1 dengan field `token` (registration token),
  // dan registration token tetap didapat dari getToken().
  Future<void> _registerToken() async {
    if (!_firebaseReady) return;
    try {
      final messaging = FirebaseMessaging.instance;
      // ignore: deprecated_member_use
      final token = await messaging.getToken(
        vapidKey: _vapidKey.isEmpty ? null : _vapidKey,
      );
      if (token == null) return;
      _token = token;
      await _postToken(token);
      // ignore: deprecated_member_use
      _tokenRefreshSub ??= FirebaseMessaging.instance.onTokenRefresh.listen((
        t,
      ) {
        _token = t;
        _postToken(t);
      });
    } catch (e) {
      debugPrint('[push] gagal mengambil/mendaftarkan token: $e');
    }
  }

  Future<void> _postToken(String token) async {
    try {
      final res = await http
          .post(
            Uri.parse('${BackendConfig.baseUrl}/push/tokens'),
            headers: {
              'Content-Type': 'application/json',
              ...AuthService.bearerHeader,
            },
            body: jsonEncode({
              'token': token,
              'platform': kIsWeb ? 'web' : 'android',
            }),
          )
          .timeout(const Duration(seconds: 10));
      if (res.statusCode != 204) {
        debugPrint(
          '[push] daftar token ditolak server: ${res.statusCode} ${res.body}',
        );
      }
    } catch (e) {
      debugPrint('[push] gagal mendaftarkan token: $e');
    }
  }

  void _onForegroundMessage(RemoteMessage message) {
    final data = message.data;
    _show(
      alertId: data['alertId'],
      type: data['type'] ?? '',
      title: data['title'] ?? message.notification?.title ?? 'Skripsi GPS',
      body: data['body'] ?? message.notification?.body ?? '',
    );
  }

  /// Pop-up sistem untuk alert yang ditemukan polling saat app terbuka.
  /// Hanya tamper (sama dengan push backend).
  Future<void> showDeviceAlert(DeviceAlert alert) async {
    if (alert.type != 'tamper') return;
    final test = alert.message.startsWith('[UJI]');
    final when = formatWib(alert.createdAt);
    await _show(
      alertId: alert.id,
      type: 'tamper',
      title: test ? '🧪 [UJI] Simulasi tamper' : '🚨 Alat diusik!',
      body: test
          ? '${alert.deviceSn} · $when. Simulasi dari perintah server.'
          : '${alert.deviceSn} · $when. Segera periksa kendaraan.',
    );
  }

  /// Pop-up uji dari tombol lonceng, untuk memastikan izin sudah benar.
  Future<void> showTestNotification() => _show(
    alertId: null,
    type: 'test',
    title: '🔔 Tes notifikasi Skripsi GPS',
    body: 'Pop-up "alat diusik" akan muncul seperti ini.',
  );

  Future<void> _show({
    required String? alertId,
    required String type,
    required String title,
    required String body,
  }) async {
    if (!_localReady || permission.value != PushPermission.granted) return;
    if (alertId != null && !_shownAlertIds.add(alertId)) return;
    final tamper = type == 'tamper';
    final channel = tamper ? _tamperChannel : _statusChannel;
    try {
      await _local.show(
        id:
            int.tryParse(alertId ?? '') ??
            DateTime.now().millisecondsSinceEpoch ~/ 1000,
        title: title,
        body: body,
        notificationDetails: NotificationDetails(
          android: AndroidNotificationDetails(
            channel.id,
            channel.name,
            channelDescription: channel.description,
            importance: channel.importance,
            priority: tamper ? Priority.max : Priority.high,
            icon: 'ic_notification',
            category: tamper ? AndroidNotificationCategory.alarm : null,
            visibility: NotificationVisibility.public,
          ),
          web: WebNotificationDetails(
            requireInteraction: tamper,
            iconUrl: Uri.parse('icons/Icon-192.png'),
            badgeUrl: Uri.parse('icons/Icon-192.png'),
          ),
        ),
      );
    } catch (e) {
      debugPrint('[push] gagal menampilkan pop-up: $e');
    }
  }
}
