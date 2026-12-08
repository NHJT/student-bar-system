// 歷史數據頁：列出每個營業日，點一下展開當天明細

document.addEventListener("DOMContentLoaded", () => {
  const list = document.getElementById("history-list");
  const countLabel = document.getElementById("history-count");

  const fmtMinutes = (v) => (v == null ? "－" : `${fmtQty(v)} 分`);
  // 營業額：這個欄位出現之前結算的日子是 null
  const fmtRevenue = (v) => (v == null ? "－" : `NT$ ${Number(v).toLocaleString("en-US")}`);

  // 摘要列：日期、訂單數、售出杯數、平均製作時間
  function summaryRow(day) {
    return `
      <div class="history-row" role="button" tabindex="0">
        <strong class="history-date">${escapeHtml(day.business_date)}</strong>
        <span>訂單 <strong>${day.total_orders}</strong></span>
        <span>售出 <strong>${day.drinks_sold}</strong> 杯</span>
        <span>營業額 <strong>${fmtRevenue(day.revenue)}</strong></span>
        <span class="history-prep">平均製作 ${fmtMinutes(day.avg_prep_minutes)}</span>
        <span class="history-toggle">展開 ▾</span>
      </div>`;
  }

  // 展開後的明細：其餘指標 + 熱門飲品前三名
  function detail(day) {
    const top3 = day.top_drinks.slice(0, 3);
    return `
      <div class="history-detail" hidden>
        <div class="history-stats">
          <div class="stat-tile"><div class="stat-label">總訂單數</div>
            <div class="stat-value">${day.total_orders}</div></div>
          <div class="stat-tile"><div class="stat-label">售出杯數</div>
            <div class="stat-value">${day.drinks_sold}</div></div>
          <div class="stat-tile"><div class="stat-label">營業額</div>
            <div class="stat-value">${fmtRevenue(day.revenue)}</div></div>
          <div class="stat-tile"><div class="stat-label">平均製作時間</div>
            <div class="stat-value">${fmtMinutes(day.avg_prep_minutes)}</div></div>
          <div class="stat-tile"><div class="stat-label">最長等待時間</div>
            <div class="stat-value">${fmtMinutes(day.max_wait_minutes)}</div></div>
          <div class="stat-tile ${day.overdue_orders ? "stat-warn" : ""}">
            <div class="stat-label">超時訂單</div>
            <div class="stat-value">${day.overdue_orders}</div></div>
          <div class="stat-tile ${day.unpaid_orders ? "stat-warn" : ""}">
            <div class="stat-label">未付款</div>
            <div class="stat-value">${day.unpaid_orders}</div></div>
          <div class="stat-tile"><div class="stat-label">訂單修改率</div>
            <div class="stat-value">${fmtQty(day.edit_rate)}%</div></div>
        </div>

        <h3 class="history-subtitle">熱門飲品前三名</h3>
        ${top3.length
          ? `<div class="bar-list">${top3
              .map((d) => {
                const max = top3[0].qty;
                return `
                  <div class="bar-row" title="${escapeHtml(d.name)}：${d.qty} 杯">
                    <span class="bar-name">${escapeHtml(d.name)}</span>
                    <span class="bar-track"><span class="bar-fill"
                      style="width:${(d.qty / max) * 100}%"></span></span>
                    <span class="bar-value">${d.qty}</span>
                  </div>`;
              })
              .join("")}</div>`
          : '<span class="placeholder">當天沒有售出紀錄</span>'}

        <h3 class="history-subtitle">逐筆訂單</h3>
        <div class="order-detail" data-orders="${day.business_date}">
          ${day.raw_orders > 0
            ? '<span class="placeholder">載入中…</span>'
            : '<span class="placeholder">這一天結算時還沒有保留原始訂單</span>'}
        </div>

        <div class="history-actions">
          ${day.raw_orders > 0
            ? `<a class="btn btn-small btn-primary"
                  href="/api/history/${encodeURIComponent(day.business_date)}/orders.csv"
                  download>下載 CSV</a>
               <span class="history-hint">
                 ${day.raw_orders} 筆原始訂單，每筆含品項清單、各階段時間戳與付款、修改次數
               </span>`
            : `<span class="history-hint">
                 這一天結算時還沒有保留原始訂單，因此無法下載 CSV
               </span>`}
        </div>
      </div>`;
  }

  // 逐筆訂單表格。資料來源 historical_orders，純唯讀，不寫入任何東西。
  const COLS = [
    ["#", (o) => o.order_id],
    ["桌號", (o) => escapeHtml(tableLabel(o.table_number))],
    ["品項", (o) => escapeHtml(o.items || "—").replaceAll(" | ", "<br>")],
    ["備註", (o) => (o.notes ? escapeHtml(o.notes).replaceAll(" | ", "<br>") : "—")],
    ["點單", (o) => formatTime(o.placed_at) || "—"],
    ["開始", (o) => formatTime(o.started_at) || "—"],
    ["完成", (o) => formatTime(o.completed_at) || "—"],
    ["送達", (o) => formatTime(o.delivered_at) || "—"],
    ["付款", (o) => (o.payment_status === "paid" ? "已付款" : "未付款")],
    ["付款時間", (o) => formatTime(o.payment_completed_at) || "—"],
    ["修改次數", (o) => o.modify_count ?? 0],
    ["狀態", (o) =>
      o.status === "cancelled"
        ? '<span class="badge badge-cancelled">已取消</span>'
        : STATUS_LABELS[o.status] ?? o.status],
  ];

  function orderTable(orders) {
    if (!orders.length) return '<span class="placeholder">這一天沒有原始訂單紀錄</span>';
    return `
      <div class="table-scroll">
        <table class="history-table">
          <thead><tr>${COLS.map(([h]) => `<th>${h}</th>`).join("")}</tr></thead>
          <tbody>
            ${orders
              .map((o) => `<tr class="${o.status === "cancelled" ? "row-cancelled" : ""}">
                ${COLS.map(([, get]) => `<td>${get(o)}</td>`).join("")}
              </tr>`)
              .join("")}
          </tbody>
        </table>
      </div>`;
  }

  // 點開才抓，避免一次載入 90 天的明細
  const loadedOrders = new Set();
  async function loadOrders(box) {
    const day = box.dataset.orders;
    if (loadedOrders.has(day)) return;
    loadedOrders.add(day);
    try {
      box.innerHTML = orderTable(await apiGet(`/history/${encodeURIComponent(day)}/orders`));
    } catch (err) {
      loadedOrders.delete(day);
      box.innerHTML = `<span class="placeholder">讀取失敗：${escapeHtml(err.message)}</span>`;
    }
  }

  async function load() {
    let data;
    try {
      data = await apiGet("/history");
    } catch (err) {
      list.innerHTML = `<li class="placeholder">讀取失敗：${escapeHtml(err.message)}</li>`;
      return;
    }

    countLabel.textContent = `（保留最近 ${data.limit} 個營業日，目前 ${data.days.length} 筆）`;
    if (data.days.length === 0) {
      list.innerHTML =
        '<li class="placeholder">尚無歷史資料。每天凌晨 05:01 結算前一個營業夜，有訂單才會留下紀錄。</li>';
      return;
    }
    list.innerHTML = data.days
      .map((day) => `<li class="history-item">${summaryRow(day)}${detail(day)}</li>`)
      .join("");
  }

  // 點整列展開／收合（鍵盤也可操作）
  function toggle(row) {
    const item = row.closest(".history-item");
    const panel = item.querySelector(".history-detail");
    panel.hidden = !panel.hidden;
    if (!panel.hidden) {
      const box = panel.querySelector("[data-orders]");
      if (box && box.querySelector(".placeholder")?.textContent.includes("載入中")) {
        loadOrders(box);
      }
    }
    row.querySelector(".history-toggle").textContent = panel.hidden ? "展開 ▾" : "收合 ▴";
    item.classList.toggle("open", !panel.hidden);
  }

  list.addEventListener("click", (e) => {
    const row = e.target.closest(".history-row");
    if (row) toggle(row);
  });
  list.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const row = e.target.closest(".history-row");
    if (!row) return;
    e.preventDefault();
    toggle(row);
  });

  load();
  // 結算完成時（每天 05:01）自動更新列表
  connectWebSocket((msg) => {
    if (msg.event === "day_settled") load();
  });
});
