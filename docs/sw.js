// Service worker: only shows the daily "updated" push and opens the site when tapped.
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data.json(); } catch (_) { d = {title: '處置預測已更新', body: e.data ? e.data.text() : ''}; }
  e.waitUntil(self.registration.showNotification(d.title || '處置預測已更新', {
    body: d.body || '', icon: 'icon-192.png', badge: 'icon-192.png', data: {url: d.url || './'}, tag: 'daily'
  }));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = new URL(e.notification.data.url, self.registration.scope).href;
  e.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true}).then(ws => {
    for (const w of ws) if (w.url.startsWith(self.registration.scope))
      return w.focus().then(() => w.navigate(url)).catch(() => clients.openWindow(url));
    return clients.openWindow(url);
  }));
});
