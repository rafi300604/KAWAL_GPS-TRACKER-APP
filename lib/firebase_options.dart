import 'package:firebase_core/firebase_core.dart';

/// Konfigurasi Firebase untuk WEB (project skripsigpstracking-4e687), dipakai hanya
/// untuk push notification (Firebase Cloud Messaging) -- data aplikasi tetap
/// lewat backend sendiri. Android membaca android/app/google-services.json
/// lewat plugin Gradle, jadi tidak perlu opsi di sini.
///
/// Nilai di bawah adalah PENGENAL project, bukan rahasia (Firebase memang
/// menaruhnya di kode klien). Salinan yang sama ada di
/// web/firebase-messaging-sw.js -- ubah keduanya bersamaan.
class DefaultFirebaseOptions {
  static const FirebaseOptions web = FirebaseOptions(
    apiKey: 'AIzaSyChDDzAriUZM_Dz0-hcRVF81ywNQqonNVc',
    appId: '1:597358425117:web:0cb163dddca2ff9e25c2f4',
    messagingSenderId: '597358425117',
    projectId: 'skripsigpstracking-4e687',
    authDomain: 'skripsigpstracking-4e687.firebaseapp.com',
    storageBucket: 'skripsigpstracking-4e687.firebasestorage.app',
  );
}
