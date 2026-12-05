"use strict";

// ホームのライブ映像を、カメラの H.264 のまま受け取って再生する（/live/h264 の断片化 MP4 を MSE に渡す）。
// iPhone・iPad の Safari は iOS 17.1 以降の ManagedMediaSource、ほかのブラウザーは MediaSource を使う。
// 使えない端末や、つながらない・再生が始まらないときは、呼び出し元（live.js）が
// JPEG を取りに行く方式に戻す。
window.liveH264 = (() => {
    const Source = window.ManagedMediaSource || window.MediaSource;
    const START_TIMEOUT_MS = 12000; // サーバーはカメラの接続を最長10秒待つ
    const MAX_LAG_SECONDS = 1.5; // 再生がこれより遅れたら、最新のコマへ飛ばす
    const LIVE_EDGE_SECONDS = 0.2;
    const KEEP_SECONDS = 10; // これより前の映像はバッファから消す（ずっと見ていても溜めない）
    let current = null;

    function supported() {
        return Boolean(Source && Source.isTypeSupported);
    }

    function stop() {
        const session = current;
        current = null;
        if (session) session.close();
    }

    function concat(chunks) {
        if (chunks.length === 1) return chunks[0];
        const data = new Uint8Array(chunks.reduce((total, chunk) => total + chunk.length, 0));
        let offset = 0;
        for (const chunk of chunks) {
            data.set(chunk, offset);
            offset += chunk.length;
        }
        return data;
    }

    // onPlaying は最初のコマが映ったとき、onEnd({ played }) は配信が終わったか失敗したときに呼ぶ。
    // stop() で止めたときは onEnd を呼ばない。
    function start(video, { onPlaying, onEnd }) {
        stop();
        const controller = new AbortController();
        const queue = [];
        let buffer = null;
        let objectUrl = null;
        let ended = false;
        let playing = false;
        const session = { close };
        current = session;
        const timer = window.setTimeout(() => finish("timeout"), START_TIMEOUT_MS);

        function close() {
            if (ended) return;
            ended = true;
            window.clearTimeout(timer);
            controller.abort();
            video.removeEventListener("playing", shown);
            if (objectUrl) {
                // 最後に映したコマは消さずに残す（<video> の src は次の start で差し替える）。
                video.pause();
                URL.revokeObjectURL(objectUrl);
            }
        }

        function finish(reason) {
            if (ended) return;
            close();
            if (current === session) current = null;
            onEnd({ played: playing, reason });
        }

        function shown() {
            if (playing || ended) return;
            playing = true;
            window.clearTimeout(timer);
            onPlaying();
        }

        // 遅れたら最新へ飛ばす。サーバーが遅れた人を次のキーフレームへ飛ばしたときは、
        // バッファに隙間ができるので、最後の区間の先頭へ移る。
        function catchUp() {
            const ranges = video.buffered;
            if (!ranges.length) return;
            const first = ranges.start(ranges.length - 1);
            const last = ranges.end(ranges.length - 1);
            if (video.currentTime < first || last - video.currentTime > MAX_LAG_SECONDS) {
                video.currentTime = Math.max(first, last - LIVE_EDGE_SECONDS);
            }
            if (video.paused) video.play().catch(() => {});
        }

        function trim() {
            const ranges = video.buffered;
            const before = video.currentTime - KEEP_SECONDS;
            if (!ranges.length || ranges.start(0) >= before - KEEP_SECONDS / 2) return false;
            buffer.remove(0, before);
            return true;
        }

        function pump() {
            if (ended || !buffer || buffer.updating || !queue.length) return;
            try {
                buffer.appendBuffer(concat(queue.splice(0)));
            } catch {
                finish("append"); // バッファがいっぱい・デコードの失敗など。つなぎ直す。
            }
        }

        function updated() {
            if (ended) return;
            catchUp();
            if (!trim()) pump();
        }

        async function run() {
            const response = await fetch("/live/h264?t=" + Date.now(), {
                cache: "no-store",
                signal: controller.signal,
            });
            if (!response.ok || !response.body) return finish("unavailable");
            const type = 'video/mp4; codecs="' + response.headers.get("X-Live-Codec") + '"';
            if (!Source.isTypeSupported(type)) return finish("unsupported");
            const media = new Source();
            // ManagedMediaSource は、AirPlay 用の別の映像を渡さないなら、これを指定する必要がある。
            video.disableRemotePlayback = true;
            objectUrl = URL.createObjectURL(media);
            video.addEventListener("playing", shown);
            video.src = objectUrl;
            await new Promise((resolve) => media.addEventListener("sourceopen", resolve, { once: true }));
            if (ended) return;
            buffer = media.addSourceBuffer(type);
            buffer.addEventListener("updateend", updated);
            buffer.addEventListener("error", () => finish("decode"));
            const reader = response.body.getReader();
            while (!ended) {
                const { value, done } = await reader.read();
                if (done) return finish("ended");
                queue.push(value);
                pump();
            }
        }

        run().catch(() => finish("error"));
    }

    return { supported, start, stop };
})();
