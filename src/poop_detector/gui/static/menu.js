"use strict";

// メニューの操作を助ける。このスクリプトが動かなくても、「その他」の開閉とリンクはそのまま使える。
// どの画面でも読み込むので、ほかのスクリプトと名前が重ならないよう関数で囲む。
(() => {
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

    // スマートフォンの幅の下のタブを、画面の下端にそろえる。iOS の WebKit の2つの不具合に備える。
    // 1. iOS 26 以降では、キーボードを閉じた後やスクロールの途中に、position: fixed の基準になる
    //    レイアウトの表示領域が見えている範囲（visualViewport）より短いまま残ることがある。
    //    タブの下端が見えている範囲の下端より上にあるときだけ、その差の分だけ下げる。ずらす前の
    //    位置で比べるので、ツールバーの出し入れでブラウザーが正しく動かしている間は差が出ない。
    // 2. ホーム画面に追加したアプリでは、キーボードを一度出すと innerHeight・visualViewport・100dvh が
    //    そろって縮んだまま、アプリを終了するまで戻らないことがある。見えている範囲も一緒に縮むので
    //    1 では差が出ない。そこで縮む前の innerHeight を画面をまたいで覚え（sessionStorage）、
    //    いまの高さが覚えた高さより縮んでいたら、その分だけ下げる。実際に見た高さより下へは動かさない。
    // どちらも、文字を入力している間（キーボードが出ている間）とピンチで拡大している間は動かさない。
    const bar = document.querySelector(".tab-bar");
    const view = window.visualViewport;
    if (bar && view) {
        const standalone = window.matchMedia("(display-mode: standalone)").matches
            || navigator.standalone === true;
        const TEXT_FIELDS = "textarea, select, input:not([type=button], [type=submit], [type=reset], "
            + "[type=checkbox], [type=radio], [type=range], [type=color], [type=file], [type=hidden])";
        const typing = () => {
            const field = document.activeElement;
            return field instanceof HTMLElement && (field.isContentEditable || field.matches(TEXT_FIELDS));
        };
        // 幅ごとに覚える（縦と横、iPad の画面分割で高さが違う）。
        const heightKey = () => `tab-bar-height:${window.innerWidth}`;
        const remembered = () => {
            try {
                return Number(sessionStorage.getItem(heightKey())) || 0;
            } catch {
                return 0; // 保存先を使えない端末では、2 の補正をしない
            }
        };
        const remember = (height) => {
            try {
                sessionStorage.setItem(heightKey(), String(height));
            } catch {
                // 保存できなくても 1 の補正は続ける
            }
        };
        // 2：ホーム画面のアプリで、表示領域が縮んだまま残っている分。
        const shrunk = () => {
            if (!standalone || typing() || view.scale > 1.01) return 0;
            const height = window.innerHeight;
            const full = remembered();
            if (height >= full) {
                remember(height);
                return 0;
            }
            return full - height > 4 ? full - height : 0;
        };
        let pending = false;
        let shift = 0;
        const align = () => {
            pending = false;
            // 広い画面ではタブを出さない（display: none のときは高さが 0）。
            if (!bar.offsetHeight) return;
            const bottom = bar.getBoundingClientRect().bottom - shift;
            const gap = Math.max(view.offsetTop + view.height - bottom, shrunk());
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
        document.addEventListener("focusin", schedule);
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
})();
