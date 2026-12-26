// Service Worker。Web Push の通知を出し、開くとその画面へ移る。オフラインのときは短い案内だけを出す。
// 通知の本文は監視が暗号化して送ったもので、映像や URL の秘密は含まない。
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));

self.addEventListener("push", event => {
  let message = { title: "トイレの通知", body: "", url: "/" };
  try {
    message = { ...message, ...event.data.json() };
  } catch {
    // 読めない本文でも、通知が届いたことは知らせる。
  }
  // 自分のサイトの中の画面だけを開く（本文の url は相対パス）。
  const url = new URL(message.url, self.location.origin);
  const target = url.origin === self.location.origin ? url.pathname + url.search + url.hash : "/";
  event.waitUntil(self.registration.showNotification(message.title, {
    body: message.body,
    icon: "/assets/icon-192.png",
    badge: "/assets/icon-192.png",
    data: { url: target },
  }));
});

// 通知の行き先を預ける。iOS のホーム画面のアプリは、通知を開いても最初の画面を出したり、
// ここからの画面の切り替えを受け付けなかったりするので、開いた画面（notification_target.js）が受け取って移る。
async function remember(target) {
  try {
    const store = await caches.open("notification-target");
    const body = JSON.stringify({ url: target, at: Date.now() });
    await store.put("/notification-target", new Response(body));
  } catch {
    // 預けられなくても、下の手順で画面を開く。
  }
}

self.addEventListener("notificationclick", event => {
  event.notification.close();
  const target = event.notification.data?.url ?? "/";
  event.waitUntil((async () => {
    await remember(target);
    const destination = new URL(target, self.location.origin).href;
    const windows = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const client of windows) {
      if (new URL(client.url).origin !== self.location.origin || !("focus" in client)) continue;
      let navigated;
      try {
        navigated = await client.navigate(target);
      } catch {
        // 移動を拒まれた場合も、開いている画面に知らせる。
      }
      if (navigated?.url !== destination) {
        // navigate が例外を出さず null を返した場合も、画面の側で移動する。
        client.postMessage({ type: "notification-target" });
      }
      return (navigated ?? client).focus();
    }
    return self.clients.openWindow(target);
  })());
});

self.addEventListener("fetch", event => {
  if (event.request.mode !== "navigate") return;
  event.respondWith(fetch(event.request).catch(() => new Response(
    '<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>接続できません</title><p style="font-family:sans-serif;padding:24px">監視するマシンに接続できません。ネットワークを確認してから開き直してください。</p></html>',
    { headers: { "Content-Type": "text/html; charset=utf-8" } },
  )));
});
