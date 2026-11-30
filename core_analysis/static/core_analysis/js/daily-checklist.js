/* Daily checklist — Selected / Watch lists (Fundamentals → Daily Checklist). */
(function () {
  "use strict";
  var CFG = window.CK_CONFIG || {};
  var data = null, view = "best", sortKey = null, sortDir = -1, loading = false, track = null;

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function num(v, d) {
    if (v == null || isNaN(v)) return "—";
    return Number(v).toLocaleString("en-US", { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 });
  }
  function pct(v, d) {
    if (v == null || isNaN(v)) return "<span class='hd-dim'>—</span>";
    var cls = v > 0 ? "hd-pos" : v < 0 ? "hd-neg" : "";
    return "<span class='" + cls + "'>" + (v > 0 ? "+" : "") + num(v, d == null ? 2 : d) + "%</span>";
  }

  // Hover text with the number behind each pass / fail.
  function why(k, r) {
    switch (k) {
      case "trend": return "Close " + num(r.close, 2) + " vs 20-session avg " + num(r.sma20, 2);
      case "momentum": return "5-session return " + (r.ret5 == null ? "—" : num(r.ret5, 2) + "%");
      case "smart": return r.smart == null ? "No floorsheet data" : "Top-3 buyers − top-3 sellers = " + num(r.smart, 1) + "% of shares";
      case "liquidity": return "Avg turnover Rs " + num(r.turnover_cr, 2) + " crore (need 1)";
      case "clean": return r.risk ? "Concentration " + r.risk + " (HHI " + num(r.hhi) + ")" : "No floorsheet data";
      case "valuation":
        if (r.pe == null) return "No P/E (no graded statements)";
        if (r.pe === -1) return "Loss-making (P/E not meaningful)";
        return "P/E " + num(r.pe, 1) + " vs sector median " + num(r.sector_pe, 1) + " (limit " + num(r.sector_pe * 1.2, 1) + ")";
      case "lockin": return r.lockin_till ? "Promoter lock-in ends " + r.lockin_till + " (in " + r.lockin_days + " days)" : "No lock-in ending within 90 days";
    }
    return "";
  }

  function checkCell(k) {
    return function (r) {
      var ok = r.checks[k];
      return "<span class='ck-mark " + (ok ? "ck-pass" : "ck-fail") + "' title='" + esc(why(k, r)) + "'>" + (ok ? "✓" : "✗") + "</span>";
    };
  }

  function baseCols() {
    var cols = [
      { k: "verdict", h: "List", f: function (r) {
          if (r.best) return "<span class='ck-badge ck-best'>★ Top " + r.best_rank + "</span>";
          return r.verdict ? "<span class='ck-badge ck-" + r.verdict.toLowerCase() + "'>" + r.verdict + "</span>" : "<span class='hd-dim'>—</span>"; } },
      { k: "strength", h: "Strength", num: 1, f: function (r) {
          return r.strength == null ? "<span class='hd-dim'>—</span>" :
            "<span class='ck-strength'><i style='width:" + r.strength + "%'></i></span><b>" + num(r.strength, 0) + "</b>"; } },
      { k: "score", h: "Passed", num: 1, f: function (r) { return "<b>" + r.score + "</b>/" + data.rules.total; } },
      { k: "symbol", h: "Symbol", f: function (r) {
          return "<a class='hd-sym' href='" + CFG.stockUrl + encodeURIComponent(r.symbol) + "/'>" + esc(r.symbol) +
            "</a><div class='hd-sub'>" + esc(r.name) + "</div>"; } },
      { k: "sector", h: "Sector", f: function (r) { return esc(r.sector); } },
      { k: "close", h: "Close", num: 1, f: function (r) { return num(r.close, 2) + "<div class='hd-sub'>" + pct(r.chg) + "</div>"; } },
      { k: "ret5", h: "5-day", num: 1, f: function (r) { return pct(r.ret5); } },
      { k: "turnover_cr", h: "Turnover Cr", num: 1, f: function (r) { return num(r.turnover_cr, 2); } },
      { k: "smart", h: "Smart %", num: 1, f: function (r) { return pct(r.smart, 1); } },
      { k: "pe", h: "P/E", num: 1, f: function (r) {
          if (r.pe == null) return "<span class='hd-dim'>—</span>";
          if (r.pe === -1) return "<span class='hd-neg'>loss</span>";
          return num(r.pe, 1) + "<div class='hd-sub'>sector " + num(r.sector_pe, 1) + "</div>"; } }
    ];
    (data.checks || []).forEach(function (c) {
      cols.push({ k: "ck_" + c.key, h: c.label, check: c.key, f: checkCell(c.key), title: c.rule });
    });
    return cols;
  }

  // ── market banner ────────────────────────────────────────────────────────
  function renderBanner() {
    var m = data.market || {}, b = el("ck-banner");
    if (!m.level || m.level === "unknown") { b.hidden = true; return; }
    function bit(ok, txt) { return "<span class='" + (ok ? "ck-ok" : "ck-no") + "'>" + (ok ? "✓ " : "✗ ") + txt + "</span>"; }
    b.className = "ck-banner ck-banner-" + m.level;
    b.innerHTML = "<b>" + esc(m.label) + "</b>" +
      bit(m.above20, "NEPSE " + num(m.nepse, 2) + " vs 20-day avg " + num(m.sma20, 2)) +
      bit(m.above50, "vs 50-day avg " + num(m.sma50, 2)) +
      bit(m.breadth >= 50, num(m.breadth) + "% of stocks above their 20-day avg") +
      (m.regime ? "<span class='ck-regime'>Long-term: " + esc(m.regime) + "</span>" : "");
    b.hidden = false;
  }

  // ── WhatsApp ─────────────────────────────────────────────────────────────
  function waNumber(raw) {
    var d = String(raw || "").replace(/\D/g, "");
    if (/^9[678]\d{8}$/.test(d)) return "977" + d;          // 98XXXXXXXX / 97… / 96…
    if (/^9779[678]\d{8}$/.test(d)) return d;
    return null;
  }
  function waText() {
    var m = data.market || {}, best = data.rows.filter(function (r) { return r.best; });
    var lines = ["*NEPSE Daily Checklist — " + data.as_of + "*"];
    if (m.label) lines.push(m.label + " (NEPSE " + num(m.nepse, 2) + ", breadth " + num(m.breadth) + "%)");
    lines.push("");
    if (best.length) {
      lines.push("★ Top " + best.length + " picks:");
      best.forEach(function (r) {
        lines.push(r.best_rank + ". " + r.symbol + " — " + num(r.close, 2) + " (5-day " + (r.ret5 > 0 ? "+" : "") +
          num(r.ret5, 1) + "%, strength " + num(r.strength, 0) + ")");
      });
    } else {
      lines.push("No stock passed all 7 checks today.");
    }
    lines.push("");
    lines.push("Selected " + data.kpis.selected + " · Watch " + data.kpis.watch + " · " + data.kpis.universe + " stocks checked");
    lines.push("Research list only — not a buy signal.");
    return lines.join("\n");
  }
  function sendWhatsApp() {
    if (!data) return;
    var n = waNumber(el("ck-wa").value);
    if (!n) { alert("Enter a Nepal mobile number, e.g. 98XXXXXXXX"); el("ck-wa").focus(); return; }
    window.open("https://wa.me/" + n + "?text=" + encodeURIComponent(waText()), "_blank", "noopener");
  }

  // ── track record ─────────────────────────────────────────────────────────
  function cellRet(v) { return v == null ? "<span class='hd-dim'>…</span>" : pct(v, 1); }
  function renderTrack() {
    var t = track, box = el("ck-track");
    if (!t) { box.innerHTML = "<div class='dsx-empty'>Loading track record…</div>"; return; }
    if (!t.ok) { box.innerHTML = "<div class='dsx-empty'>" + esc(t.error) + "</div>"; return; }
    var H = t.horizons;
    var head = "<tr><th>Group</th>" + H.map(function (h) {
      return "<th class='num'>" + h + " sessions<br><span class='hd-sub'>avg · vs NEPSE · beat</span></th>";
    }).join("") + "</tr>";
    function line(name, s) {
      return "<tr><td><b>" + name + "</b><div class='hd-sub'>" + s.n + " picks, " + s.sessions + " sessions</div></td>" +
        H.map(function (h) {
          var x = s["h" + h];
          if (!x.n) return "<td class='num'><span class='hd-dim'>not yet</span></td>";
          return "<td class='num'>" + pct(x.avg, 1) + " · " + pct(x.excess, 1) + " · <b>" + num(x.beat) + "%</b>" +
            "<div class='hd-sub'>" + x.n + " measured</div></td>";
        }).join("") + "</tr>";
    }
    var summary = "<table class='dsx-table ck-track-sum'><thead>" + head + "</thead><tbody>" +
      line("★ Top 5 picks", t.top) + line("All Selected", t.selected) + "</tbody></table>";
    var rows = t.recent.map(function (p) {
      return "<tr><td>" + esc(p.session) + (p.source === "backfill" ? " <span class='hd-dim'>estimate</span>" : "") + "</td>" +
        "<td><span class='ck-badge ck-best'>★ " + p.best_rank + "</span></td>" +
        "<td><a class='hd-sym' href='" + CFG.stockUrl + encodeURIComponent(p.symbol) + "/'>" + esc(p.symbol) + "</a></td>" +
        "<td class='num'>" + num(p.close, 2) + "</td>" +
        H.map(function (h) {
          return "<td class='num'>" + cellRet(p["r" + h]) +
            (p["x" + h] == null ? "" : "<div class='hd-sub'>vs NEPSE " + (p["x" + h] > 0 ? "+" : "") + num(p["x" + h], 1) + "</div>") + "</td>";
        }).join("") + "</tr>";
    }).join("");
    var recent = "<div class='ck-track-h'>Recent Top 5 picks</div><div class='dsx-table-wrap'><table class='dsx-table ck-track-list'><thead><tr>" +
      "<th>Session</th><th>Rank</th><th>Symbol</th><th class='num'>Close then</th>" +
      H.map(function (h) { return "<th class='num'>After " + h + "</th>"; }).join("") +
      "</tr></thead><tbody>" + (rows || "<tr><td colspan='7' class='dsx-empty'>No Top picks recorded yet.</td></tr>") + "</tbody></table></div>";
    box.innerHTML = "<div class='dsx-table-wrap'>" + summary + "</div>" + recent;
    el("ck-track-sub").textContent = t.first + " → " + t.last + (t.live_from ? " · live since " + t.live_from : "");
  }
  function loadTrack(refresh) {
    track = null;
    renderTrack();
    fetch(CFG.track + (refresh ? "?refresh=1" : "")).then(function (r) { return r.json(); })
      .then(function (d) { track = d; renderTrack(); })
      .catch(function () { el("ck-track").innerHTML = "<div class='dsx-empty'>Could not load the track record.</div>"; });
  }

  function renderKpis() {
    var k = data.kpis;
    function kpi(label, val, sub, cls) {
      return "<div class='dsx-kpi'><span class='dsx-kpi-label'>" + label + "</span><span class='dsx-kpi-val " + (cls || "") + "'>" +
        val + "</span><span class='dsx-kpi-sub'>" + sub + "</span></div>";
    }
    el("ck-kpis").innerHTML =
      kpi("Session", esc(data.as_of), "latest close in the database") +
      kpi("★ Top picks", topNames(), "strongest of the Selected stocks", "num-pos") +
      kpi("Selected", num(k.selected), "all " + data.rules.total + " checks passed") +
      kpi("Watch", num(k.watch), data.rules.watch_min + " of " + data.rules.total + " passed, liquid") +
      kpi("Stocks checked", num(k.universe), "ordinary shares that traded") +
      kpi("Smart-money window", esc(data.flow_window[0].slice(5)) + " → " + esc(data.flow_window[1].slice(5)),
          k.flow_ok ? "last 5 sessions of floorsheet" : "floorsheet missing — smart money fails", k.flow_ok ? "" : "num-neg") +
      kpi("Lock-ins ≤ 90 days", num(k.lockins), "promoter lock-ins ending soon", k.lockins ? "num-neg" : "");
  }

  function topNames() {
    var b = data.rows.filter(function (r) { return r.best; });
    return b.length ? "<span class='ck-top-names'>" + b.map(function (r) { return esc(r.symbol); }).join(" · ") + "</span>" : "none today";
  }

  function sortVal(r, col) {
    if (col.check) return r.checks[col.check] ? 1 : 0;
    if (col.k === "verdict") return r.best ? 10 - r.best_rank : ({ Selected: 2, Watch: 1 }[r.verdict] || 0);
    return r[col.k];
  }

  function renderTable() {
    el("ck-track-card").hidden = view !== "track";
    el("ck-table-card").hidden = view === "track";
    if (view === "track") { if (!track) loadTrack(false); else renderTrack(); return; }
    var cols = baseCols();
    var q = (el("ck-search").value || "").trim().toLowerCase();
    var sec = el("ck-sector").value;
    var rows = data.rows.filter(function (r) {
      if (view === "best" ? !r.best : (view !== "all" && r.verdict !== view)) return false;
      if (sec && r.sector !== sec) return false;
      if (q && (r.symbol + " " + r.name).toLowerCase().indexOf(q) < 0) return false;
      return true;
    });
    if (sortKey) {
      var col = cols.filter(function (c) { return c.k === sortKey; })[0];
      if (col) rows = rows.slice().sort(function (a, b) {
        var x = sortVal(a, col), y = sortVal(b, col);
        var xn = x == null || x === "", yn = y == null || y === "";
        if (xn && yn) return 0;
        if (xn) return 1;
        if (yn) return -1;
        if (typeof x === "number" && typeof y === "number") return (x - y) * sortDir;
        return String(x).localeCompare(String(y)) * sortDir;
      });
    }
    var head = "<thead><tr>" + cols.map(function (c) {
      var arrow = c.k === sortKey ? (sortDir < 0 ? " ▾" : " ▴") : "";
      return "<th class='hd-th" + (c.num ? " num" : "") + (c.check ? " ck-th" : "") + "' data-k='" + c.k + "'" +
        (c.title ? " title='" + esc(c.title) + "'" : "") + ">" + c.h + arrow + "</th>";
    }).join("") + "</tr></thead>";
    var body = rows.length ? rows.map(function (r) {
      return "<tr class='ck-row'>" + cols.map(function (c) {
        return "<td class='" + (c.num ? "num" : "") + (c.check ? " ck-td" : "") + "'>" + c.f(r) + "</td>";
      }).join("") + "</tr>";
    }).join("") : "<tr><td colspan='" + cols.length + "' class='dsx-empty'>No stocks in this list.</td></tr>";
    el("ck-table").innerHTML = head + "<tbody>" + body + "</tbody>";
    el("ck-sub").textContent = rows.length + " shown · session " + data.as_of;
    el("ck-title").textContent = {
      best: "★ TOP 5 PICKS — THE STRONGEST SET-UPS TODAY",
      Selected: "SELECTED — ALL 7 CHECKS PASSED",
      Watch: "WATCH — ONE CHECK SHORT",
      all: "ALL STOCKS — CHECKLIST RESULTS"
    }[view];
  }

  function fillSectors() {
    var seen = {}, opts = ["<option value=''>All sectors</option>"];
    data.rows.forEach(function (r) { seen[r.sector] = 1; });
    Object.keys(seen).sort().forEach(function (s) { opts.push("<option>" + esc(s) + "</option>"); });
    el("ck-sector").innerHTML = opts.join("");
  }

  function load(refresh) {
    loading = true;
    el("ck-table").innerHTML = "<tbody><tr><td class='dsx-empty'>Running the checklist… (first run takes a few seconds)</td></tr></tbody>";
    fetch(CFG.api + (refresh ? "?refresh=1" : "")).then(function (r) { return r.json(); }).then(function (d) {
      loading = false;
      if (!d.ok) {
        el("ck-kpis").innerHTML = "";
        el("ck-table").innerHTML = "<tbody><tr><td class='dsx-empty'>" + esc(d.error || "No data") + "</td></tr></tbody>";
        return;
      }
      data = d;
      if (d.whatsapp && !el("ck-wa").value) el("ck-wa").value = d.whatsapp;
      // Deep link: /fundamentals/?tab=checklist#track opens the track record.
      if ((location.hash || "").toLowerCase() === "#track") {
        view = "track";
        Array.prototype.forEach.call(el("ck-view").querySelectorAll(".dsx-pill"), function (p) {
          p.classList.toggle("active", p.getAttribute("data-val") === "track");
        });
      }
      renderBanner();
      renderKpis();
      fillSectors();
      renderTable();
    }).catch(function () {
      loading = false;
      el("ck-table").innerHTML = "<tbody><tr><td class='dsx-empty'>Could not load the checklist.</td></tr></tbody>";
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    if (!el("panel-checklist")) return;
    el("ck-view").addEventListener("click", function (e) {
      var pill = e.target.closest(".dsx-pill");
      if (!pill) return;
      view = pill.getAttribute("data-val");
      Array.prototype.forEach.call(el("ck-view").querySelectorAll(".dsx-pill"), function (p) {
        p.classList.toggle("active", p === pill);
      });
      if (data) renderTable();
    });
    el("ck-search").addEventListener("input", function () { if (data) renderTable(); });
    el("ck-sector").addEventListener("change", function () { if (data) renderTable(); });
    el("ck-refresh").addEventListener("click", function () { track = null; load(true); });
    el("ck-wa-send").addEventListener("click", sendWhatsApp);
    el("ck-table").addEventListener("click", function (e) {
      var th = e.target.closest("th.hd-th");
      if (!th) return;
      var k = th.getAttribute("data-k");
      if (k === sortKey) sortDir = -sortDir; else { sortKey = k; sortDir = th.classList.contains("num") || th.classList.contains("ck-th") ? -1 : 1; }
      renderTable();
    });
    // Fetch only when the tab opens (or straight away if it is the active tab).
    var panel = el("panel-checklist"), tab = document.querySelector(".dsx-tab[data-tab='checklist']");
    if (!tab || panel.classList.contains("active")) { load(false); return; }
    tab.addEventListener("click", function () { if (!data && !loading) load(false); });
  });
})();
