"use strict";

// 撮った写真を縮めてサーバーに送り、読み取ったバーコードの番号で画面を開き直す。
// 未登録の番号なら、サーバーが AI のカロリー探しを頼んでから番号を返す。
// 動かないときは、番号を入力して調べられる。
(() => {
    const MAX_SIDE = 2000; // サーバーの上限（gui/barcode_image.py の MAX_SIDE）より小さくする
    const QUALITY = 0.85;
    const panel = document.querySelector("[data-barcode]");
    if (!panel) return;
    const input = panel.querySelector("input[type=file]");
    const status = panel.querySelector("[role=status]");

    async function shrink(file) {
        const image = new Image();
        const url = URL.createObjectURL(file);
        try {
            image.src = url;
            await image.decode();
            const scale = Math.min(1, MAX_SIDE / Math.max(image.naturalWidth, image.naturalHeight));
            const canvas = document.createElement("canvas");
            canvas.width = Math.round(image.naturalWidth * scale);
            canvas.height = Math.round(image.naturalHeight * scale);
            canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
            return canvas.toDataURL("image/jpeg", QUALITY).split(",")[1];
        } finally {
            URL.revokeObjectURL(url);
        }
    }

    async function read(file) {
        let image;
        try {
            image = await shrink(file);
        } catch {
            return {error: "写真を開けませんでした。もう一度撮ってください。"};
        }
        try {
            const response = await fetch("/advice/foods/barcode/read", {
                method: "POST",
                body: new URLSearchParams({csrf: panel.dataset.csrf, image}),
            });
            const type = response.headers.get("Content-Type") || "";
            if (type.startsWith("application/json")) return await response.json();
            return {error: "読み取れませんでした。画面を再読み込みして、もう一度撮ってください。"};
        } catch {
            return {error: "通信できませんでした。つながる場所で、もう一度撮ってください。"};
        }
    }

    input.addEventListener("change", async () => {
        const file = input.files[0];
        if (!file) return;
        input.disabled = true;
        status.textContent = "バーコードを読み取っています…";
        const {code, error} = await read(file);
        if (code) {
            location.assign("/advice/foods?" + new URLSearchParams({barcode: code}));
            return;
        }
        status.textContent = error;
        input.disabled = false;
        input.value = ""; // 同じ写真を選び直しても、もう一度読めるようにする
    });
    // 戻るボタンで画面が戻ったときは、もう一度撮れるようにする。
    window.addEventListener("pageshow", () => {
        input.disabled = false;
        input.value = "";
        status.textContent = "";
    });
    panel.hidden = false;
})();

// AI がこのバーコードを探している間は、見つかったら下書きが出るよう、ときどき開き直す。
// 裏にある間は開き直さない。
(() => {
    const RELOAD_MS = 10000;
    if (!document.querySelector("[data-lookup-pending]")) return;
    setInterval(() => {
        if (document.visibilityState === "visible") location.reload();
    }, RELOAD_MS);
})();
