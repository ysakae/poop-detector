"use strict";

const image = document.querySelector("#live-frame");
const video = document.querySelector("#live-video");
const frameStatus = document.querySelector("#live-frame-status");
const judgment = document.querySelector("#live-judgment");
const reason = document.querySelector("#live-reason");
const judgmentTime = document.querySelector("#live-judgment-time");
const clipLink = document.querySelector("#live-clip-link");
const view = document.querySelector("#live-view");
const controls = document.querySelector("#live-controls");
const maximizeButton = document.querySelector("#live-maximize");
const jst = new Intl.DateTimeFormat("ja-JP", {
    dateStyle: "short",
    timeStyle: "medium",
    timeZone: "Asia/Tokyo",
});
const waiting = "監視からの映像を待っています。";

// 映像は1枚ずつ取りに行く（/live/next。gui/live_stream.py）。1枚を受け取って表示してから
// 次を頼むので、外の細い回線ではコマ数が減るだけで、遅れはたまらない。
// 1本の接続に流し続ける配信（MJPEG）では、送りきれないコマが途中にたまって遅れが伸び続け、
// 配信が途切れるたびに映像が消えていた（ブラックアウト）。
const MAX_FPS = 12; // 家の中でも、要求の回数の上限（1分に1200回）に余裕を残す
const FRAME_TIMEOUT_MS = 10000; // 1枚の取得を打ち切る（サーバーが2秒待つ分と、細い回線での転送）
const RETRY_MS = 2000; // 映像がない・取得に失敗したときに、取りに行き直すまでの間
let lastStamp = ""; // 受け取ったコマの撮影時刻（サーバーの時計）
let receivedAt = 0; // 最後にコマを受け取った時刻（この端末の時計。古さの表示に使う）
let shownUrl = null;
let pumping = false;
const inflight = new Set(); // 取得中の要求（止めるときに使う AbortController）
let lastStart = 0; // 最後に要求を送った時刻（1秒あたりのコマ数を抑える）

// カメラの H.264 のまま再生する（static/live_h264.js）。設定（gui.live_h264。既定で有効）で無効にしていなければ使い、
// 端末が対応していないか、映らないうちに失敗したら、この画面では JPEG を1枚ずつ取りに行く方式に戻す。
let useH264 = view.dataset.h264 === "1" && Boolean(window.liveH264?.supported());
let h264Active = false;
let h264Playing = false;
let h264Shown = false; // H.264 の映像を一度でも出したか（途切れても最後のコマを残す）

// 通信を抑える工夫。外の回線で見るときは、映像を1秒に SAVER_FPS コマまでにする。
// 端末が回線の種類やデータセーバーを教えてくれるとき（Android の Chrome など）は自動で抑え、
// 「通信を節約」のボタンで選び直せる（選んだ状態は端末ごとに覚える）。
const SAVER_FPS = 2;
const SAVER_KEY = "live-saver";
const STALE_SECONDS = 5; // これより古い映像は「何秒前の映像」と示す
const ageBadge = document.querySelector("#live-age");
const saverButton = document.querySelector("#live-saver");

function storedSaver() {
    try {
        const value = localStorage.getItem(SAVER_KEY);
        return value === null ? null : value === "1";
    } catch {
        return null; // 保存を使えない環境（プライベートブラウズなど）では、自動の判断に任せる
    }
}

function automaticSaver() {
    const connection = navigator.connection;
    if (!connection) return false;
    return Boolean(connection.saveData || connection.type === "cellular"
        || ["slow-2g", "2g", "3g"].includes(connection.effectiveType));
}

let saving = storedSaver() ?? automaticSaver();
// 映像が画面から外れている間（下へスクロールしたとき）は、受け取りを止める。
let offscreen = false;

function showSaver() {
    saverButton.setAttribute("aria-pressed", String(saving));
    // H.264 は 1080p・15fps でも、節約した JPEG（1秒に2コマ）より通信が少ない。H.264 で受け取る間は
    // コマ数を抑えても通信が減らないので、ボタンを出さない（JPEG に戻ったら出す）。
    saverButton.hidden = useH264;
}

saverButton.addEventListener("click", () => {
    saving = !saving;
    try {
        localStorage.setItem(SAVER_KEY, saving ? "1" : "0");
    } catch {
        // 覚えられなくても、この画面では選んだとおりにする。
    }
    showSaver();
});
showSaver();

// 映像の最大化。全画面の API があればそれを使い、ない端末（iPhone の Safari）では
// 画面いっぱいに固定して広げる。
function isMaximized() {
    return view.hasAttribute("data-maximized");
}

// 最大化の間は画面を消さない（Screen Wake Lock。iPhone・iPad は iOS 16.4 以降の Safari、
// ホーム画面に追加した場合は iOS 18.4 以降）。HTTPS か localhost でだけ使え、
// 使えないブラウザーでは何もしない。画面が隠れるとブラウザーが自動で手放す。
let wakeLock = null;

async function keepAwake(awake) {
    if (!("wakeLock" in navigator)) return;
    if (!awake) {
        const held = wakeLock;
        wakeLock = null;
        if (held) {
            await held.release().catch((error) => console.warn("画面の点灯を解除できません", error));
        }
        return;
    }
    if (document.hidden || (wakeLock && !wakeLock.released)) return;
    try {
        wakeLock = await navigator.wakeLock.request("screen");
    } catch (error) {
        // 省電力モードなどで断られても、映像の表示は続ける。
        console.warn("画面を点けたままにできません", error);
    }
}

function showMaximized(maximized) {
    keepAwake(maximized);
    view.toggleAttribute("data-maximized", maximized);
    maximizeButton.setAttribute("aria-pressed", String(maximized));
    // 動画の操作バーと同じく、アイコンだけのボタンの名前で操作を伝える。
    const label = maximized ? "全画面を終了" : "全画面表示";
    maximizeButton.setAttribute("aria-label", label);
    maximizeButton.title = label;
    if (!maximized && image.hidden && video.hidden) controls.hidden = true;
}

function setFallback(maximized) {
    view.classList.toggle("live-maximized", maximized);
    document.body.classList.toggle("live-locked", maximized);
    showMaximized(maximized);
}

// 埋め込みのブラウザーには、全画面の要求に応えないものがある。この時間で全画面に
// ならなければ、画面いっぱいに広げる方法へ切り替える。
const fullscreenWaitMs = 800;

async function maximize() {
    if (view.requestFullscreen && document.fullscreenEnabled) {
        const timeout = new Promise((resolve) => window.setTimeout(resolve, fullscreenWaitMs));
        try {
            await Promise.race([view.requestFullscreen(), timeout]);
        } catch {
            // 全画面を断られたときは、下で画面いっぱいに広げる方法へ切り替える。
        }
        if (document.fullscreenElement === view) return;
    }
    setFallback(true);
}

function restore() {
    if (document.fullscreenElement === view) {
        document.exitFullscreen();
    } else {
        setFallback(false);
    }
}

function toggleMaximized() {
    if (isMaximized()) {
        restore();
    } else {
        maximize();
    }
}

maximizeButton.addEventListener("click", toggleMaximized);
// 動画と同じく、映像のダブルクリックでも全画面を切り替える。
image.addEventListener("dblclick", toggleMaximized);
video.addEventListener("dblclick", toggleMaximized);
document.addEventListener("fullscreenchange", () => {
    if (document.fullscreenElement === view) {
        // 遅れて全画面になったときは、画面いっぱいに広げた表示を外して全画面に任せる。
        setFallback(false);
        showMaximized(true);
    } else if (!view.classList.contains("live-maximized")) {
        showMaximized(false);
    }
});
document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && view.classList.contains("live-maximized")) setFallback(false);
});

function active() {
    return !document.hidden && !offscreen;
}

function sleep(ms) {
    return new Promise((resolve) => window.setTimeout(resolve, ms));
}

// 受け取ったコマを出す。一度出した映像は、途切れても消さずに古さを示す（showAge）。
async function showFrame(blob, headers) {
    const url = URL.createObjectURL(blob);
    // 画面の外で読み終えてから差し替える。表示中の画像の src を直に変えると、読み込む間だけ
    // 映像が空になることがある。
    const decoded = new Image();
    decoded.src = url;
    try {
        await decoded.decode();
    } catch {
        // 壊れた画像でも、直前に出していた映像は残す。
        URL.revokeObjectURL(url);
        return false;
    }
    if (!active()) {
        URL.revokeObjectURL(url);
        return true;
    }
    image.src = url;
    video.hidden = true; // H.264 から戻ったときは、JPEG が届いてから差し替える
    if (shownUrl) URL.revokeObjectURL(shownUrl);
    shownUrl = url;
    lastStamp = headers.get("X-Frame-Time") || "";
    receivedAt = Date.now();
    image.hidden = false;
    controls.hidden = false;
    const trayState = headers.get("X-Tray-State");
    const status = lastStamp ? "映像更新 " + jst.format(new Date(lastStamp)) : "映像更新";
    if (trayState === "searching") {
        frameStatus.textContent = status + " ／ トレーの位置を確認中・判定保留";
    } else if (trayState === "tracking") {
        frameStatus.textContent = status + " ／ トレーを追従中";
    } else {
        frameStatus.textContent = status;
    }
    showAge();
    return true;
}

function showWaiting(text) {
    if (!shownUrl && !h264Shown) {
        // まだ一度も映像を出していないときだけ、枠を隠して待っていることを示す。
        image.hidden = true;
        controls.hidden = !isMaximized();
        frameStatus.textContent = text;
        return;
    }
    frameStatus.textContent = text + "（最後に受け取った映像を表示しています）";
    showAge();
}

// after より新しい1枚を、delay ミリ秒待ってから頼む。本文を読み終えるまでを1つの要求とし、
// 細い回線でも FRAME_TIMEOUT_MS で打ち切る。
function request(after, delay) {
    const controller = new AbortController();
    inflight.add(controller);
    const timer = window.setTimeout(() => controller.abort(), FRAME_TIMEOUT_MS + delay);
    const response = (async () => {
        if (delay > 0) await sleep(delay);
        if (controller.signal.aborted) throw new DOMException("止めました", "AbortError");
        return fetch("/live/next?after=" + encodeURIComponent(after), {
            cache: "no-store",
            signal: controller.signal,
        });
    })();
    return {
        response,
        done() {
            window.clearTimeout(timer);
            inflight.delete(controller);
        },
    };
}

// 次の要求を、1秒あたりのコマ数の上限を守る時刻に送る。
function schedule(after, minDelay = 0) {
    const interval = 1000 / (saving ? SAVER_FPS : MAX_FPS);
    const delay = Math.max(minDelay, lastStart + interval - Date.now(), 0);
    lastStart = Date.now() + delay;
    return request(after, delay);
}

// 画面に出ている間だけ、1枚ずつ取りに行き続ける。1枚の本文を受け取っている間に次の1枚を
// 頼んでおき、往復の待ち時間を重ねる（同時に取りに行くのは2枚まで。遅れも2枚分までにとどまる）。
async function pump() {
    if (pumping) return;
    pumping = true;
    let next = schedule(lastStamp);
    try {
        while (active()) {
            const current = next;
            next = null;
            let retry = 0;
            try {
                const response = await current.response;
                if (response.status === 200) {
                    next = schedule(response.headers.get("X-Frame-Time") || lastStamp);
                    const blob = await response.blob();
                    if (!active()) break;
                    if (!(await showFrame(blob, response.headers))) retry = RETRY_MS;
                } else if (response.status !== 204) {
                    // 204 は新しいコマがまだないだけなので、すぐ待ち直す。
                    showWaiting(waiting);
                    retry = RETRY_MS;
                }
            } catch {
                // 画面を隠したときに止めた要求は、失敗として示さない。
                if (active()) {
                    showWaiting("現在の映像を取得できません。監視の起動とカメラ接続を確認してください。");
                }
                retry = RETRY_MS;
            } finally {
                current.done();
            }
            next ??= schedule(lastStamp, retry);
        }
    } finally {
        stopFetching();
        pumping = false;
        // 止めている間に画面へ戻っていたら、取りに行き直す。
        if (active()) pump();
    }
}

function stopFetching() {
    for (const controller of inflight) controller.abort();
    stopH264();
}

// H.264 の受け取りを止める。最後に映したコマは消さずに残す。
function stopH264() {
    if (!h264Active) return;
    window.liveH264.stop();
    h264Active = false;
    h264Playing = false;
}

function startH264() {
    if (h264Active || !active()) return;
    h264Active = true;
    window.liveH264.start(video, {
        onPlaying() {
            h264Playing = true;
            h264Shown = true;
            receivedAt = Date.now();
            image.hidden = true;
            video.hidden = false;
            controls.hidden = false;
            frameStatus.textContent = "カメラから直接受信中（H.264）";
            showAge();
        },
        onEnd({ played }) {
            h264Active = false;
            h264Playing = false;
            if (played) {
                // 映っていた配信が切れた。最後のコマを残したまま、つなぎ直す。
                showWaiting(waiting);
                window.setTimeout(start, RETRY_MS);
            } else {
                // 一度も映らなければ、この画面では JPEG に戻す。
                useH264 = false;
                showSaver();
                start();
            }
        },
    });
}

// 映像の受け取りを始める（H.264 を使えればそちら、なければ JPEG）。
function start() {
    if (useH264) {
        startH264();
    } else {
        pump();
    }
}

// 再生が進んでいる間は、映像を受け取っているとみなす（「何秒前の映像」の表示に使う）。
video.addEventListener("timeupdate", () => {
    if (h264Playing) receivedAt = Date.now();
});

function showAge() {
    if (!receivedAt) return;
    const age = (Date.now() - receivedAt) / 1000;
    const stale = age >= STALE_SECONDS;
    ageBadge.textContent = stale ? Math.round(age) + "秒前の映像" : "ライブ";
    ageBadge.toggleAttribute("data-stale", stale);
}

if ("IntersectionObserver" in window) {
    new IntersectionObserver(([entry]) => {
        offscreen = !entry.isIntersecting && !isMaximized();
        // 映像の枠は隠さずに受け取りだけを止める（枠が縮むと、スクロールの位置がずれる）。
        if (offscreen) {
            stopFetching();
        } else {
            start();
        }
    }).observe(view);
}

document.addEventListener("visibilitychange", () => {
    // 隠れている間は取りに行かない。戻ったときは、最後の映像を出したまま取りに行き直す。
    if (document.hidden) {
        stopFetching();
    } else {
        start();
        // タブやアプリを切り替えて戻ったときは、手放された Wake Lock を取り直す。
        if (isMaximized()) keepAwake(true);
    }
});
window.addEventListener("pagehide", stopFetching);
window.addEventListener("pageshow", start);

async function updateJudgment() {
    try {
        if (document.hidden) return;
        const response = await fetch("/live/assessment");
        if (!response.ok) throw new Error();
        const data = await response.json();
        judgment.textContent = data
            ? data.label + (data.location ? "（" + data.location + "）" : "")
            : "判定はまだありません";
        reason.textContent = data ? data.reason : "";
        judgmentTime.textContent = data
            ? "動画の保存要求 " + jst.format(new Date(data.requested_at))
                + " ／ 判定 " + jst.format(new Date(data.assessed_at))
                + (data.human_label ? " ／ 手動ラベル " + data.human_label : "")
                + (data.human_location ? "（" + data.human_location + "）" : "")
            : "";
        clipLink.hidden = !data;
        if (data) clipLink.href = "/clips?id=" + encodeURIComponent(data.clip_id);
    } catch {
        judgment.textContent = "判定結果を取得できません";
        reason.textContent = "";
        judgmentTime.textContent = "";
        clipLink.hidden = true;
    } finally {
        window.setTimeout(updateJudgment, 2000);
    }
}

start();
// 映像が途切れたときに古さの表示を進める。
window.setInterval(showAge, 1000);
updateJudgment();
