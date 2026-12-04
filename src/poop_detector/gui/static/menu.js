"use strict";

// メニューの操作を助ける。このスクリプトが動かなくても、「その他」の開閉とリンクはそのまま使える。

// スマートフォンの幅の下のタブの「その他」。外側を押す・Esc・項目を選ぶ、のどれでも閉じる。
const more = document.querySelector(".tab-more");
if (more) {
    const close = () => {
        more.open = false;
    };
    document.addEventListener("click", (event) => {
        if (!more.open) return;
        // 「その他」自体を押したときは、ブラウザーの開閉に任せる。
        if (event.target.closest(".tab-more > summary")) return;
        close();
    });
    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || !more.open) return;
        close();
        more.querySelector("summary").focus();
    });
}

// スマートフォンの幅の下のタブを、見えている範囲の下端にそろえる。
// iOS 26 以降の WebKit では、キーボードを閉じた後やスクロールの途中に、position: fixed の
// 基準になるレイアウトの表示領域が見えている範囲（visualViewport）より短いまま残り、
// 下のタブが画面の途中に浮くことがある。タブの下端が見えている範囲の下端より上にあるときだけ、
// その差の分だけタブを下げる。ずらす前の位置で比べるので、ツールバーの出し入れで
// ブラウザーが正しく動かしている間は差が出ない。キーボードが開いている間や
// ピンチで拡大している間は見えている範囲が短くなり差が 0 以下なので、何もしない。
const bar = document.querySelector(".tab-bar");
const view = window.visualViewport;
if (bar && view) {
    let pending = false;
    let shift = 0;
    const align = () => {
        pending = false;
        // 広い画面ではタブを出さない（display: none のときは高さが 0）。
        if (!bar.offsetHeight) return;
        const bottom = bar.getBoundingClientRect().bottom - shift;
        const gap = view.offsetTop + view.height - bottom;
        shift = gap > 1 ? Math.round(gap) : 0;
        bar.style.transform = shift ? `translateY(${shift}px)` : "";
    };
    const schedule = () => {
        if (pending) return;
        pending = true;
        requestAnimationFrame(align);
    };
    view.addEventListener("resize", schedule);
    view.addEventListener("scroll", schedule);
    window.addEventListener("scroll", schedule, { passive: true });
    window.addEventListener("resize", schedule);
    document.addEventListener("focusout", schedule);
    window.addEventListener("pageshow", schedule);
    schedule();
}

// 管理のメニュー。横に入りきらないとき、開いている項目が見える位置まで送る。
const sub = document.querySelector(".sub-menu");
const current = sub && sub.querySelector('a[aria-current="page"]');
if (current) {
    const view = sub.getBoundingClientRect();
    const item = current.getBoundingClientRect();
    sub.scrollLeft += item.left - view.left - (view.width - item.width) / 2;
}
