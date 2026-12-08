// 夜間模式：整個網站共用同一個設定，存在這台裝置的 localStorage（key: "theme"）。
// 預設白底；換一台裝置就各自記各自的。
//
// 這支一定要在每一頁的 <head> 裡、樣式表之前「同步」載入（不能加 defer/async）：
// 畫面畫出來之前就先把 <html data-theme> 設好，才不會先閃一下白底再變黑。
// 顏色本身全部定義在 style.css 的 CSS 變數裡，這裡只負責切換那個屬性。
(function () {
  var KEY = "theme";
  var root = document.documentElement;

  function saved() {
    try {
      return localStorage.getItem(KEY) === "dark" ? "dark" : "light";
    } catch (e) {
      return "light"; // 私密瀏覽或封鎖儲存空間時，一律用白底
    }
  }

  function apply(theme) {
    root.setAttribute("data-theme", theme);
  }

  apply(saved());

  // 同一台裝置上開著的其他分頁也跟著換（例如吧台頁開著，另一個分頁在主選單切換）
  window.addEventListener("storage", function (e) {
    if (e.key === KEY) apply(saved());
  });

  // 切換按鈕只放在主選單。按鈕上兩種文字都在 HTML 裡，由 CSS 依目前的
  // data-theme 決定顯示哪一個，所以載入時文字也不會閃。
  document.addEventListener("DOMContentLoaded", function () {
    var btn = document.getElementById("theme-toggle");
    if (!btn) return;
    btn.addEventListener("click", function () {
      var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
      try {
        localStorage.setItem(KEY, next);
      } catch (e) {
        /* 存不了就只在這一頁生效，重新整理會回到白底 */
      }
      apply(next);
    });
  });
})();
