// Service worker Firebase Cloud Messaging untuk versi web Skripsi GPS.
// Menampilkan pop-up "alat diusik" saat tab aplikasi ditutup atau tidak
// sedang aktif. Saat tab aktif, pop-up ditampilkan oleh aplikasi sendiri
// (lib/services/push_service.dart).
//
// Backend mengirim pesan DATA saja (title/body/type/sn/alertId), supaya
// tampilan dan aksi klik diatur di sini. Konfigurasi = pengenal project yang
// sama dengan lib/firebase_options.dart (bukan rahasia).
importScripts('https://www.gstatic.com/firebasejs/10.14.1/firebase-app-compat.js');
importScripts('https://www.gstatic.com/firebasejs/10.14.1/firebase-messaging-compat.js');

firebase.initializeApp({
  apiKey: 'AIzaSyChDDzAriUZM_Dz0-hcRVF81ywNQqonNVc',
  appId: '1:597358425117:web:0cb163dddca2ff9e25c2f4',
  messagingSenderId: '597358425117',
  projectId: 'skripsigpstracking-4e687',
  authDomain: 'skripsigpstracking-4e687.firebaseapp.com',
  storageBucket: 'skripsigpstracking-4e687.firebasestorage.app',
});

const messaging = firebase.messaging();

messaging.onBackgroundMessage((payload) => {
  const data = payload.data || {};
  const isTamper = data.type === 'tamper';
  return self.registration.showNotification(data.title || 'Skripsi GPS', {
    body: data.body || '',
    icon: '/icons/Icon-192.png',
    badge: '/icons/Icon-192.png',
    // Satu pop-up per alert; alert yang sama tidak menumpuk.
    tag: data.alertId ? 'alert-' + data.alertId : undefined,
    // Pop-up tamper tetap di layar sampai ditutup/diklik.
    requireInteraction: isTamper,
    vibrate: isTamper ? [300, 100, 300, 100, 600] : undefined,
    data: { url: self.location.origin + '/' },
  });
});

// Klik pop-up: fokuskan tab aplikasi yang sudah terbuka, atau buka tab baru.
self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || self.location.origin + '/';
  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then((list) => {
      for (const client of list) {
        if (client.url.startsWith(self.location.origin) && 'focus' in client) return client.focus();
      }
      return clients.openWindow(url);
    })
  );
});
