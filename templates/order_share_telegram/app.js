"use strict";
(() => {
  const isChina = location.pathname.startsWith("/cn/order-links");
  const app = !isChina && window.Telegram && window.Telegram.WebApp;
  const dom = {
    list: document.getElementById("list"),
    search: document.getElementById("search"),
    count: document.getElementById("count"),
    sync: document.getElementById("sync-meta"),
    syncText: document.getElementById("sync-meta-text"),
    status: document.getElementById("status"),
    refresh: document.getElementById("refresh"),
    toast: document.getElementById("toast"),
  };
  let items = [];
  let toastHandle;

  function normalize(value) {
    return String(value || "").normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "").toUpperCase().replace(/\s+/g, " ").trim();
  }
  function distance(a, b, max) {
    if (Math.abs(a.length - b.length) > max) return max + 1;
    let previous = Array.from({length: b.length + 1}, (_, i) => i);
    for (let i = 1; i <= a.length; i++) {
      const current = [i];
      let smallest = i;
      for (let j = 1; j <= b.length; j++) {
        const value = Math.min(previous[j] + 1, current[j - 1] + 1,
          previous[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
        current.push(value);
        smallest = Math.min(smallest, value);
      }
      if (smallest > max) return max + 1;
      previous = current;
    }
    return previous[b.length];
  }
  function rank(name, query) {
    if (!query) return 0;
    if (name === query) return 0;
    if (name.startsWith(query)) return 1;
    if (name.includes(query)) return 2;
    const tokens = query.split(" ").filter(Boolean);
    if (tokens.every(t => name.includes(t))) return 3;
    // Typos: conservative edit-distance matching against each customer word.
    const words = name.split(/[^\p{L}\p{N}]+/u).filter(Boolean);
    const ok = tokens.every(token => {
      if (name.includes(token)) return true;
      const tolerance = token.length >= 6 ? 2 : token.length >= 4 ? 1 : 0;
      return tolerance > 0 && words.some(w => distance(w, token, tolerance) <= tolerance);
    });
    return ok ? 10 : -1;
  }
  function safeUrl(url) {
    try {
      const parsed = new URL(url);
      return parsed.protocol === "https:" && parsed.origin === location.origin
        && parsed.pathname.startsWith("/share/") ? parsed.href : null;
    } catch { return null; }
  }
  function showStatus(message) {
    dom.status.textContent = message;
    dom.status.hidden = false;
    dom.list.hidden = true;
  }
  function toast(message) {
    dom.toast.textContent = message;
    dom.toast.hidden = false;
    clearTimeout(toastHandle);
    toastHandle = setTimeout(() => { dom.toast.hidden = true; }, 1700);
  }
  async function copyLink(url) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(url);
      } else {
        const input = document.createElement("textarea");
        input.value = url;
        input.style.position = "fixed";
        input.style.opacity = "0";
        document.body.appendChild(input);
        input.focus();
        input.select();
        const ok = document.execCommand("copy");
        input.remove();
        if (!ok) throw new Error("copy failed");
      }
      if (app && app.HapticFeedback) app.HapticFeedback.notificationOccurred("success");
      toast("✓ 已複製連結");
    } catch {
      toast("複製失敗，請長按客戶名稱複製網址");
    }
  }
  let lastSyncMeta = null;
  function ageText(epoch) {
    const delta = Math.max(0, Math.floor((Date.now() - epoch * 1000) / 60000));
    if (delta < 1) return "剛剛";
    if (delta < 60) return delta + " 分鐘前";
    if (delta < 1440) return Math.floor(delta / 60) + " 小時前";
    return Math.floor(delta / 1440) + " 天前";
  }
  function showSync(meta) {
    if (!dom.sync) return;
    lastSyncMeta = meta || null;
    const target = meta && /^(TIDB1|TIDB2)$/.test(String(meta.target || ""))
      ? " · " + meta.target : "";
    const epoch = Number(meta && meta.updated_epoch);
    const kind = meta && meta.status === "orders_updated"
      ? "訂單資料最近更新：" : meta && meta.status === "recorded"
      ? "雲端快照紀錄：" : "資料更新時間：";
    let value = meta && meta.status === "unavailable"
      ? "目前無法讀取" : "尚無可核對的更新紀錄";
    if (Number.isFinite(epoch) && epoch > 0) {
      const date = new Date(epoch * 1000);
      if (!Number.isNaN(date.getTime())) {
        const stamp = new Intl.DateTimeFormat("zh-TW", {
          timeZone: "America/Santiago",
          year: "numeric", month: "2-digit", day: "2-digit",
          hour: "2-digit", minute: "2-digit", hourCycle: "h23"
        }).format(date);
        value = stamp + "（智利） · " + ageText(epoch);
      }
    }
    dom.syncText.textContent = kind + value + target;
    dom.sync.hidden = false;
  }
  // Recalculate only the relative age. Do NOT refresh ORDER data or images.
  if (dom.sync) window.setInterval(() => {
    if (lastSyncMeta && !dom.sync.hidden) showSync(lastSyncMeta);
  }, 60000);
  function render() {
    const query = normalize(dom.search.value);
    const found = items.map((item, index) =>
      ({ item, index, score: rank(normalize(item.name), query) }))
      .filter(row => row.score >= 0)
      .sort((a, b) => a.score - b.score || a.index - b.index);
    const groupByCustomer = rows => {
      const groups = new Map();
      for (const entry of rows) {
        const key = entry.item.customerKey || entry.item.url;
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(entry);
      }
      return groups;
    };
    const groups = groupByCustomer(found);
    const totalCustomers = groupByCustomer(items.map(item => ({item}))).size;
    dom.count.textContent = query
      ? "找到 " + groups.size + " 位 · " + found.length + " 個連結"
      : "全部 " + totalCustomers + " 位客戶 · " + items.length + " 個有效連結";
    dom.list.replaceChildren();
    if (!found.length) { showStatus(query ? "沒有找到相關客戶，試試其他名稱。" : "目前沒有有效分享。"); return; }
    const fragment = document.createDocumentFragment();
    for (const entries of groups.values()) {
      const multi = entries.length > 1;
      for (let i = 0; i < entries.length; i++) {
        const {item, index} = entries[i];
        const row = document.createElement("article");
        row.className = "item";
        const number = document.createElement("span");
        number.className = "number";
        number.textContent = i === 0 ? String(index + 1) : "↳";
        const details = document.createElement("div");
        details.className = "details";
        const name = document.createElement("a");
        name.className = "name";
        name.textContent = i === 0 ? item.name : "另一個有效連結";
        name.href = item.url;
        name.target = "_blank";
        name.rel = "noopener noreferrer";
        const expires = document.createElement("div");
        expires.className = "expiry";
        expires.textContent = (item.expires ? "有效至 " + item.expires : "永久有效")
          + (multi ? " · " + (item.created || "日期未知") + " · #" + (item.linkId || "?") : "");
        details.append(name, expires);
        if (multi && i === 0) {
          const warning = document.createElement("div");
          warning.className = "expiry";
          warning.textContent = entries.length + " 個有效連結；請在 ORDER 確認，不自動停用舊連結";
          details.appendChild(warning);
        }
        const copy = document.createElement("button");
        copy.className = "copy";
        copy.type = "button";
        copy.textContent = "📋 複製";
        copy.setAttribute("aria-label", "複製 " + item.name + " 的網址 #" + item.linkId);
        copy.addEventListener("click", () => copyLink(item.url));
        row.append(number, details, copy);
        fragment.appendChild(row);
      }
    }
    dom.list.appendChild(fragment);
    dom.list.hidden = false;
    dom.status.hidden = true;
  }
  async function load() {
    if (!isChina && (!app || !app.initData)) {
      showStatus("請從 Telegram Bot 的「開啟客戶清單」按鈕進入。一般瀏覽器不會顯示公司連結。");
      dom.count.textContent = "未登入";
      return;
    }
    dom.refresh.disabled = true;
    if (dom.sync) dom.sync.hidden = true;
    showStatus("正在載入有效客戶分享…");
    try {
      const response = await fetch(
        isChina ? "/cn/order-links/data" : "/api/telegram/order-shares/directory", {
          method: isChina ? "GET" : "POST",
          headers: isChina ? {} : {"Content-Type": "application/json"},
          credentials: isChina ? "same-origin" : "omit",
          cache: "no-store",
          ...(isChina ? {} : {body: JSON.stringify({initData: app.initData})}),
        });
      const data = await response.json();
      if (!response.ok || !data.ok || !Array.isArray(data.items)) {
        items = [];
        dom.count.textContent = "無法取得資料";
        showStatus(response.status === 403
          ? (isChina ? "登入已失效，請重新整理頁面後輸入密碼。" :
             "沒有權限：請確認 Telegram 帳號已加入公司私人群組，然後重新開啟。")
          : "資料暫時無法載入，請稍後按更新。");
        return;
      }
      items = data.items.map(item => ({
        name: String(item.name || ""),
        url: safeUrl(item.url),
        expires: item.expires ? String(item.expires) : null,
        customerKey: String(item.customer_key || ""),
        linkId: String(item.link_id || ""),
        created: item.created ? String(item.created) : null,
      })).filter(item => item.name && item.url);
      // Same URL repeated is a duplicate row; distinct tokens must remain accessible.
      items = [...new Map(items.map(item => [item.url, item])).values()];
      render();
      showSync(data.sync);
    } catch {
      items = [];
      dom.count.textContent = "讀取失敗";
      showStatus("網路連線失敗，請按更新再試一次。");
    } finally {
      dom.refresh.disabled = false;
    }
  }
  dom.refresh.addEventListener("click", load);
  dom.search.addEventListener("input", render);
  if (app) {
    try { app.ready(); app.expand(); } catch { /* unsupported client */ }
  }
  load();
})();
