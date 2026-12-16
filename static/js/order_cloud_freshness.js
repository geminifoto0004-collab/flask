/* ORDER customer share: last committed cloud-data change, never page reload time. */
(() => {
  "use strict";
  const el = document.querySelector("[data-order-cloud-freshness]");
  if (!el) return;
  const url = el.getAttribute("data-order-cloud-freshness") || "";
  if (!/^\/share\/[^/]+\/sync-age$/.test(url)) return;
  let marker = null;

  function isChinese() {
    try {
      const lang = localStorage.getItem("tracking_ui_language");
      if (lang) return lang.toLowerCase().startsWith("zh");
    } catch (_) { /* localStorage may be blocked */ }
    return String(document.documentElement.lang || "").toLowerCase().startsWith("zh");
  }
  function age(minutes, zh) {
    if (minutes < 1) return zh ? "剛剛" : "hace un momento";
    if (minutes < 60) return zh ? minutes + " 分鐘前" : "hace " + minutes + " min";
    if (minutes < 1440) {
      const hours = Math.floor(minutes / 60);
      return zh ? hours + " 小時前" : "hace " + hours + " h";
    }
    const days = Math.floor(minutes / 1440);
    return zh ? days + " 天前" : "hace " + days + " días";
  }
  function paint() {
    const zh = isChinese();
    const epoch = Number(marker && marker.updated_epoch);
    if (!Number.isFinite(epoch) || epoch <= 0) {
      el.textContent = zh ? "暫無可核對的資料更新時間" : "Sin hora de actualización verificable";
    } else {
      const date = new Date(epoch * 1000);
      const fmt = new Intl.DateTimeFormat(zh ? "zh-CN" : "es-CL", {
        timeZone: "America/Santiago",
        year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", hourCycle: "h23"
      });
      const title = marker.status === "orders_updated"
        ? (zh ? "訂單資料更新" : "Datos de pedidos actualizados")
        : (zh ? "雲端快照紀錄" : "Instantánea en la nube");
      const minutes = Math.max(0, Math.floor((Date.now() - epoch * 1000) / 60000));
      el.textContent = title + (zh ? "：" : ": ") +
        fmt.format(date) + " (Chile) · " + age(minutes, zh);
    }
    el.hidden = false;
    el.style.display = "";
  }
  fetch(url, {credentials: "same-origin", cache: "no-store", headers: {"Accept": "application/json"}})
    .then(response => {
      if (!response.ok) throw new Error("unavailable");
      return response.json();
    })
    .then(data => {
      marker = data && data.ok ? data.sync : null;
      paint();
    })
    .catch(() => {
      // A failed lookup is NOT a failed ORDER sync.
      el.textContent = isChinese() ? "資料更新時間暫不可用" : "Hora de actualización no disponible";
      el.hidden = false;
    el.style.display = "";
    });

  // Only the human-readable age changes; do not poll the database.
  window.setInterval(() => { if (marker) paint(); }, 60000);
  document.addEventListener("click", event => {
    if (event.target.closest("[data-lang-toggle], #shareLangButton")) {
      window.setTimeout(paint, 0);
    }
  });
})();
