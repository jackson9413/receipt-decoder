/* receipt-decoder frontend logic */
"use strict";

const $ = (id) => document.getElementById(id);

let CURRENT_RECEIPT_ID = null;

async function loadSamples() {
  const r = await fetch("/api/samples");
  const data = await r.json();
  const ol = $("samples_list");
  ol.innerHTML = "";
  data.samples.forEach((s, i) => {
    const firstLine = (s.split("\n").find(l => l.trim()) || "(empty)").slice(0, 50);
    const li = document.createElement("li");
    li.textContent = `Sample ${i+1}: ${firstLine}`;
    li.onclick = () => { $("raw_text").value = s; $("raw_text").focus(); };
    ol.appendChild(li);
  });
}

function fmtMoney(v) {
  if (v === null || v === undefined) return "—";
  return Number(v).toFixed(2);
}

function scoreColor(score) {
  if (score >= 88) return "good";
  if (score >= 55) return "warn";
  return "bad";
}

function scoreDeg(score) {
  return Math.round(Math.max(0, Math.min(100, score)) * 3.6);
}

function renderAxes(axes) {
  const wrap = $("axes");
  wrap.innerHTML = "";
  for (const [k, v] of Object.entries(axes)) {
    const label = k.replace(/_/g, " ");
    const fillClass = scoreColor(v);
    const html = `
      <div class="axis">
        <span class="axis-label">${label}</span>
        <div class="axis-bar"><div class="axis-fill ${fillClass}" style="width:${v}%"></div></div>
        <span class="axis-num">${v.toFixed(0)}</span>
      </div>`;
    wrap.insertAdjacentHTML("beforeend", html);
  }
}

function renderReceipt(r) {
  CURRENT_RECEIPT_ID = r.id || null;
  $("result_empty").classList.add("hidden");
  $("result_panel").classList.remove("hidden");

  // Score circle
  const score = r.parse_score || 0;
  $("score_num").textContent = score.toFixed(0);
  const fill = scoreDeg(score);
  $("score_circle").style.background =
    `conic-gradient(var(--accent) ${fill}deg, #e3e6ec ${fill}deg)`;

  const verdict = r.verdict || "—";
  const vc = $("verdict_chip");
  vc.textContent = verdict;
  vc.className = "verdict " + verdict;

  $("vendor_disp").textContent = r.vendor_norm || r.vendor_raw || "Unknown vendor";
  $("cat_disp").textContent = r.category
    ? `${r.category}${r.subcategory ? "/" + r.subcategory : ""}`
    : "—";
  $("currency_disp").textContent = r.currency || "USD";
  $("total_disp").textContent = fmtMoney(r.total);
  const deduct = $("deduct_disp");
  if (r.deductible === 1) {
    deduct.textContent = `✓ Deductible${r.business_pct ? ` (${r.business_pct}% business)` : ""}`;
    deduct.className = "deduct-line deductible";
  } else if (r.deductible === 0) {
    deduct.textContent = `✗ Not deductible (personal)`;
    deduct.className = "deduct-line";
  } else {
    deduct.textContent = `Deductibility unknown`;
    deduct.className = "deduct-line";
  }

  renderAxes(r.parse_axes || {});

  // Fields table
  $("f_vendor").textContent = r.vendor_norm || "—";
  $("f_vendor_raw").textContent = r.vendor_raw || "—";
  $("f_date").textContent = r.receipt_date || "—";
  $("f_cat").textContent = r.category || "—";
  $("f_sub").textContent = r.subcategory || "—";
  $("f_subtotal").textContent = fmtMoney(r.subtotal);
  $("f_tax").textContent = fmtMoney(r.tax);
  $("f_tip").textContent = fmtMoney(r.tip);
  $("f_total").textContent = fmtMoney(r.total);
  $("f_payment").textContent = r.payment_method
    ? `${r.payment_method}${r.last4 ? " (ending " + r.last4 + ")" : ""}`
    : "—";

  // Items
  const tbody = $("items_body");
  tbody.innerHTML = "";
  const items = r.items || [];
  $("items_count").textContent = items.length ? `(${items.length})` : "";
  if (items.length === 0) {
    tbody.innerHTML = `<tr><td colspan="3" style="color:var(--muted);text-align:center;padding:14px;">No line items extracted.</td></tr>`;
  } else {
    items.forEach((it) => {
      tbody.insertAdjacentHTML(
        "beforeend",
        `<tr><td>${it.qty}</td><td>${escapeHtml(it.desc)}</td><td style="text-align:right;font-variant-numeric:tabular-nums">${fmtMoney(it.price)}</td></tr>`
      );
    });
  }

  // Insights / flags / recs
  const insightsUl = $("insights_list");
  insightsUl.innerHTML = "";
  (r.insights || []).forEach((s) => {
    insightsUl.insertAdjacentHTML("beforeend", `<li>${escapeHtml(s)}</li>`);
  });

  const flagsUl = $("flags_list");
  flagsUl.innerHTML = "";
  (r.flags || []).forEach((s) => {
    flagsUl.insertAdjacentHTML("beforeend", `<li>${escapeHtml(s)}</li>`);
  });
  if ((r.flags || []).length === 0) {
    flagsUl.insertAdjacentHTML("beforeend", `<li style="color:var(--muted);list-style:none;margin-left:-20px;">No flags raised.</li>`);
  }

  const recsUl = $("recs_list");
  recsUl.innerHTML = "";
  (r.recommendations || []).forEach((s) => {
    recsUl.insertAdjacentHTML("beforeend", `<li>${escapeHtml(s)}</li>`);
  });

  // Export buttons
  if (r.id) {
    $("btn_export_md").href = `/api/export/${r.id}.md`;
    $("btn_export_md").classList.remove("hidden");
    $("btn_export_json").href = `/api/export/${r.id}.json`;
    $("btn_export_json").classList.remove("hidden");
    $("btn_delete").classList.remove("hidden");
    $("btn_rate").classList.remove("hidden");
    $("rating_row").style.display = "inline-flex";
  } else {
    $("btn_export_md").classList.add("hidden");
    $("btn_export_json").classList.add("hidden");
    $("btn_delete").classList.add("hidden");
    $("btn_rate").classList.add("hidden");
    $("rating_row").style.display = "none";
  }

  // Reset rating stars
  document.querySelectorAll("#rating_row .star").forEach((s) => s.classList.remove("active"));
}

function escapeHtml(s) {
  if (s === null || s === undefined) return "";
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

async function parseReceipt() {
  const text = $("raw_text").value.trim();
  if (!text) { alert("Paste a receipt first."); return; }
  const payload = {
    raw_text: text,
    business_pct: parseFloat($("business_pct").value || "0"),
    notes: $("notes").value.trim(),
  };
  $("btn_parse").disabled = true;
  $("btn_parse").textContent = "Parsing…";
  try {
    const r = await fetch("/api/parse", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await r.json();
    if (!data.ok) {
      alert("Parse error: " + (data.error || "unknown"));
      return;
    }
    renderReceipt(data.receipt);
    await loadHistory();
    await loadStats();
  } catch (e) {
    alert("Network error: " + e.message);
  } finally {
    $("btn_parse").disabled = false;
    $("btn_parse").textContent = "Parse receipt";
  }
}

async function loadHistory() {
  const r = await fetch("/api/receipts");
  const data = await r.json();
  const tbody = $("history_body");
  tbody.innerHTML = "";
  if (!data.receipts.length) {
    tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;color:var(--muted);padding:14px;">No receipts yet.</td></tr>`;
    return;
  }
  data.receipts.forEach((r) => {
    const score = r.parse_score || 0;
    const scoreClass = score >= 88 ? "s-good" : score >= 55 ? "s-mid" : "s-bad";
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>${r.id}</td>
      <td>${r.receipt_date || "—"}</td>
      <td>${escapeHtml(r.vendor_norm || r.vendor || "—")}</td>
      <td><span style="font-size:11px;color:var(--muted)">${escapeHtml(r.category || "—")}</span></td>
      <td style="text-align:right;font-variant-numeric:tabular-nums">${fmtMoney(r.total)}</td>
      <td><span class="score-pill ${scoreClass}">${score.toFixed(0)}</span></td>
      <td>${escapeHtml(r.verdict || "")}</td>
      <td>${r.rating ? "★".repeat(r.rating) : "—"}</td>
      <td><button class="ghost" data-id="${r.id}">Open</button></td>`;
    tbody.appendChild(tr);
  });
  tbody.querySelectorAll("button[data-id]").forEach((b) => {
    b.onclick = async () => {
      const id = b.getAttribute("data-id");
      const r = await fetch(`/api/receipts/${id}`);
      const data = await r.json();
      if (data.ok) renderReceipt(data.receipt);
    };
  });
}

async function loadStats() {
  const r = await fetch("/api/stats");
  const data = await r.json();
  if (!data.stats) {
    $("stats_empty").classList.remove("hidden");
    $("stats_panel").classList.add("hidden");
    return;
  }
  $("stats_empty").classList.add("hidden");
  $("stats_panel").classList.remove("hidden");

  const s = data.stats;
  $("stat_count").textContent = s.count;
  $("stat_spend").textContent = "$" + s.total_spend.toFixed(2);
  $("stat_deduct").textContent = "$" + s.deductible_total.toFixed(2);
  $("stat_business").textContent = "$" + s.deductible_business_value.toFixed(2);

  $("avg_score_num").textContent = s.avg_parse_score.toFixed(0);
  const fill = scoreDeg(s.avg_parse_score);
  $("avg_score_circle").style.background =
    `conic-gradient(var(--accent) ${fill}deg, #e3e6ec ${fill}deg)`;

  const bars = $("cat_bars");
  bars.innerHTML = "";
  const entries = Object.entries(s.by_category).sort((a,b) => b[1] - a[1]);
  const max = entries.length ? entries[0][1] : 1;
  entries.forEach(([cat, amt]) => {
    const pct = max ? Math.round((amt / max) * 100) : 0;
    bars.insertAdjacentHTML("beforeend", `
      <div class="cat-bar">
        <span class="cat-bar-label">${escapeHtml(cat)}</span>
        <div class="cat-bar-track"><div class="cat-bar-fill" style="width:${pct}%"></div></div>
        <span class="cat-bar-amt">$${amt.toFixed(2)}</span>
      </div>`);
  });
}

async function deleteCurrent() {
  if (!CURRENT_RECEIPT_ID) return;
  if (!confirm("Delete receipt #" + CURRENT_RECEIPT_ID + "?")) return;
  await fetch(`/api/receipts/${CURRENT_RECEIPT_ID}`, { method: "DELETE" });
  CURRENT_RECEIPT_ID = null;
  $("result_panel").classList.add("hidden");
  $("result_empty").classList.remove("hidden");
  await loadHistory();
  await loadStats();
}

async function rateCurrent(stars) {
  if (!CURRENT_RECEIPT_ID) return;
  await fetch(`/api/receipts/${CURRENT_RECEIPT_ID}/rate`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ rating: stars }),
  });
  document.querySelectorAll("#rating_row .star").forEach((s) => {
    s.classList.toggle("active", parseInt(s.getAttribute("data-v")) <= stars);
  });
  await loadHistory();
}

// Wire up
window.addEventListener("DOMContentLoaded", () => {
  $("btn_parse").onclick = parseReceipt;
  $("btn_sample").onclick = () => {
    if ($("raw_text").value.trim()) {
      if (!confirm("Replace current text with first sample?")) return;
    }
    $("raw_text").value = `APPLE STORE #R098
One Apple Park Way
Cupertino, CA 95014
408-996-1010

2026-08-22  14:23  Register 3
================================
Magic Mouse                    79.00
USB-C Cable                    19.00
AppleCare+                     29.00
--------------------------------
Subtotal                      127.00
Tax                             10.16
================================
TOTAL                         137.16
Paid   VISA ****4242
Auth #A12345  APPROVED
Thank you for shopping Apple`;
  };
  $("btn_clear").onclick = () => {
    $("raw_text").value = "";
    $("notes").value = "";
    $("business_pct").value = 0;
    $("result_panel").classList.add("hidden");
    $("result_empty").classList.remove("hidden");
    CURRENT_RECEIPT_ID = null;
  };
  $("btn_delete").onclick = deleteCurrent;
  document.querySelectorAll("#rating_row .star").forEach((s) => {
    s.onclick = () => rateCurrent(parseInt(s.getAttribute("data-v")));
  });
  loadSamples();
  loadHistory();
  loadStats();
});
