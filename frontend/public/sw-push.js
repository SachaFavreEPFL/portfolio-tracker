// Listener Web Push chargé via workbox.importScripts depuis le Service Worker PWA.
function sanitizePushUrl(rawUrl) {
  if (typeof rawUrl !== 'string') return '/';
  const trimmed = rawUrl.trim();
  if (
    !trimmed.startsWith('/') ||
    trimmed.startsWith('//') ||
    trimmed.startsWith('/\\')
  ) {
    return '/';
  }
  return trimmed;
}

self.addEventListener('push', (event) => {
  let payload = {
    title: 'Portfolio Tracker',
    body: 'Nouvelle alerte disponible sur votre portefeuille.',
    url: '/',
    tag: 'portfolio-tracker-alert',
  };

  if (event.data) {
    try {
      const parsed = event.data.json();
      if (parsed && typeof parsed === 'object') {
        if (typeof parsed.title === 'string' && parsed.title.trim()) {
          payload.title = parsed.title;
        }
        if (typeof parsed.body === 'string' && parsed.body.trim()) {
          payload.body = parsed.body;
        }
        if (typeof parsed.url === 'string') {
          payload.url = sanitizePushUrl(parsed.url);
        }
        if (typeof parsed.tag === 'string' && parsed.tag.trim()) {
          payload.tag = parsed.tag;
        }
      }
    } catch {
      const text = event.data.text();
      if (text && text.trim()) {
        payload.body = text;
      }
    }
  }

  event.waitUntil(
    self.registration.showNotification(payload.title, {
      body: payload.body,
      icon: '/pwa-192x192.png',
      badge: '/badge-96x96.png',
      tag: payload.tag,
      data: { url: payload.url },
    }),
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = sanitizePushUrl(
    event.notification.data ? event.notification.data.url : '/',
  );

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if ('focus' in client) {
          return client.focus();
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
      return undefined;
    }),
  );
});
