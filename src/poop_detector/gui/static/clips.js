"use strict";

const clipList = document.querySelector("#clip-list");
let selection;
history.scrollRestoration = "manual";
// 選んだ再生の速さ。一覧から別の動画を開いても引き継ぐ（画面を開き直すと戻る）。
let playbackRate = 1;

function applyRate(detail) {
    const video = detail?.querySelector("video");
    const button = detail?.querySelector("button[data-video-rate]");
    if (!video || !button) return;
    const fast = playbackRate === Number(button.dataset.videoRate);
    video.defaultPlaybackRate = playbackRate;
    video.playbackRate = playbackRate;
    button.setAttribute("aria-pressed", String(fast));
}

// 「通信を節約」。外の回線では、縮めて圧縮を強めた軽い版の動画（約1/10の大きさ）を再生する。
// ホームのライブ映像（static/live.js）と同じ選択を端末ごとに覚えて共有する。
// 回線の種類を教えてくれる端末（Android の Chrome など）では、モバイル回線なら自動で選ぶ。
const SAVER_KEY = "live-saver";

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

// 選んだほうの動画に切り替える。resume なら再生中の位置と状態を引き継ぐ。
function applySaver(detail, resume) {
    const video = detail?.querySelector("video[data-light-src]");
    const button = detail?.querySelector("button[data-video-saver]");
    if (!video || !button) return;
    button.setAttribute("aria-pressed", String(saving));
    video.dataset.fullSrc ??= video.getAttribute("src");
    const source = saving ? video.dataset.lightSrc : video.dataset.fullSrc;
    if (video.getAttribute("src") === source) return;
    const position = video.currentTime;
    const playing = !video.paused;
    // 再生中の位置から続けるときは、画面を開いたときの開始位置（#t=）を外す。
    video.setAttribute("src", resume ? source.split("#")[0] : source);
    if (!resume) return;
    video.addEventListener("loadedmetadata", () => {
        video.currentTime = position;
        if (playing) video.play().catch(() => {});
    }, {once: true});
}

applySaver(document.querySelector("#clip-detail"), false);

async function showClip(url, push) {
    if (selection) selection.abort();
    const request = new AbortController();
    selection = request;
    try {
        const response = await fetch(url, {signal: request.signal});
        if (!response.ok) throw new Error();
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const detail = page.querySelector("#clip-detail");
        const active = page.querySelector("#clip-list a.active");
        if (!detail) throw new Error();
        if (request.signal.aborted) return;

        document.querySelector("#clip-detail").replaceWith(detail);
        applyRate(detail);
        applySaver(detail, false);
        const activePath = active?.getAttribute("href");
        for (const link of clipList.querySelectorAll("a")) {
            link.classList.toggle("active", link.getAttribute("href") === activePath);
        }
        if (push && url !== location.href) history.pushState(null, "", url);
    } catch {
        if (request.signal.aborted) return;
        if (push) location.assign(url);
        else location.reload();
    }
}

clipList?.addEventListener("click", (event) => {
    const link = event.target.closest("a");
    // ページ送りは一覧ごと読み直すので、右の欄だけの差し替えにしない。
    if (!link || link.closest(".pager") || event.defaultPrevented || event.button !== 0
        || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    showClip(link.href, true);
});

window.addEventListener("popstate", () => showClip(location.href, false));

document.addEventListener("click", (event) => {
    const button = event.target.closest(
        "#clip-detail button[data-video-offset], #clip-detail button[data-video-seek],"
        + " #clip-detail button[data-video-jump], #clip-detail button[data-video-rate],"
        + " #clip-detail button[data-video-saver]"
    );
    if (!button) return;
    const detail = button.closest("#clip-detail");
    const video = detail.querySelector("video");
    if (button.dataset.videoSaver !== undefined) {
        saving = !saving;
        try {
            localStorage.setItem(SAVER_KEY, saving ? "1" : "0");
        } catch {
            // 覚えられなくても、この画面では選んだとおりにする。
        }
        applySaver(detail, true);
    } else if (button.dataset.videoRate !== undefined) {
        const rate = Number(button.dataset.videoRate);
        playbackRate = playbackRate === rate ? 1 : rate;
        applyRate(detail);
    } else if (button.dataset.videoJump !== undefined) {
        const end = Number.isFinite(video.duration) ? video.duration : Infinity;
        video.currentTime = Math.min(Math.max(video.currentTime + Number(button.dataset.videoJump), 0), end);
    } else if (button.dataset.videoSeek !== undefined) {
        video.currentTime = Number(button.dataset.videoSeek);
    } else if (video.readyState) {
        const input = detail.querySelector(`input[name="${button.dataset.videoOffset}"]`);
        const limit = Math.floor(Number(input.max) * 100 + 1e-7) / 100;
        input.value = Math.min(video.currentTime, limit).toFixed(2);
        input.dispatchEvent(new Event("input", {bubbles: true}));
    }
});

document.addEventListener("change", (event) => {
    const field = event.target.closest('#clip-detail select[name="location"]');
    if (!field) return;
    const destination = field.form.querySelector('select[name="record_id"]');
    if (!destination) return;
    const reviewing = destination.hasAttribute("data-review-destination");
    const previous = destination.selectedOptions[0];
    for (const option of destination.options) {
        const location = option.dataset.recordLocation;
        option.disabled = Boolean(
            (location && field.value && location !== field.value)
            || (option.dataset.trayEvent === "1" && field.value !== "outside")
        );
        if (!reviewing && option.selected && option.disabled) destination.value = "";
    }
    if (reviewing && previous?.disabled) {
        const available = destination.querySelector(
            "option[data-record-original]:enabled, option[value=new]:enabled"
        );
        destination.value = available?.value ?? "label-only";
    }
});

document.addEventListener("submit", (event) => {
    const form = event.target;
    if (form.matches("#clip-detail form.review-editor")) {
        const start = form.elements.namedItem("start");
        const end = form.elements.namedItem("end");
        if (end.valueAsNumber < start.valueAsNumber) {
            event.preventDefault();
            end.setCustomValidity("完了は開始以降を指定してください");
            end.reportValidity();
        }
        return;
    }
    if (!form.matches("#clip-detail form.quick-confirm") || event.submitter?.value === "none") return;

    // 詳細入力と共通の時刻欄を確認し、押されたボタンの送信データに加える。
    const labelForm = form.closest("#clip-detail").querySelector("#clip-label-form");
    const offsets = ["start", "end"].map((name) => labelForm.elements.namedItem(name));
    if (!offsets.every((offset) => offset.reportValidity())) {
        event.preventDefault();
        return;
    }
    form.addEventListener("formdata", ({formData}) => {
        for (const offset of offsets) formData.set(offset.name, offset.value);
    }, {once: true});
});

document.addEventListener("input", (event) => {
    const field = event.target;
    if (field.matches('#clip-detail input:is([name="start"], [name="end"])') && field.form?.matches(".review-editor")) {
        field.form.elements.namedItem("end").setCustomValidity("");
    }
});
