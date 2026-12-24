/* NRB monthly bank statistics.
 *
 *   NrbMonthly.card(el, symbol)  Stock 360: one bank, month by month
 *   NrbMonthly.ranking(el)       Fundamentals "Banks (NRB)" tab: every bank, one month
 *
 * Source: NRB "Banking and Financial Statistics, Monthly" (bank-wise sheets),
 * loaded by `manage.py sync_nrb_monthly`. NRB publishes Rs million; shown here
 * in Rs crore (1 crore = 10 million), the unit Nepali reports are read in.
 */
(function () {
  "use strict";
  var BANK_API = "/nrb/api/bank/", RANK_API = "/nrb/api/ranking/";
  var MONTHS = ["", "Baishakh", "Jestha", "Ashadh", "Shrawan", "Bhadra", "Ashwin",
                "Kartik", "Mangsir", "Poush", "Magh", "Falgun", "Chaitra"];

  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }
  function cr(mn, dp) {                      // Rs million -> "1,234.5"
    if (mn == null || isNaN(mn)) return "—";
    var v = mn / 10;
    return v.toLocaleString("en-IN", { minimumFractionDigits: dp == null ? 0 : dp,
                                       maximumFractionDigits: dp == null ? 0 : dp });
  }
  function pct(v, signed) {
    if (v == null || isNaN(v)) return '<span class="nrb-muted">—</span>';
    var t = (signed && v > 0 ? "+" : "") + v.toFixed(1) + "%";
    return signed ? '<span class="' + (v >= 0 ? "nrb-up" : "nrb-down") + '">' + t + "</span>" : t;
  }
  function growth(a, b) { return (a != null && b && b > 0) ? (a / b - 1) * 100 : null; }
  function monthName(p) { var m = +String(p).slice(5, 7); return (MONTHS[m] || p) + " " + String(p).slice(0, 4); }
  function shortMonth(p) { var m = +String(p).slice(5, 7); return (MONTHS[m] || "").slice(0, 3); }
  function getJSON(url, params) {
    var q = Object.keys(params || {}).filter(function (k) { return params[k]; })
      .map(function (k) { return encodeURIComponent(k) + "=" + encodeURIComponent(params[k]); }).join("&");
    return fetch(url + (q ? "?" + q : ""), { headers: { Accept: "application/json" } })
      .then(function (r) { return r.json(); });
  }
  function kpi(k, v, s) {
    return '<div class="nrb-kpi"><div class="k">' + esc(k) + '</div><div class="v">' + v +
           '</div><div class="s">' + (s || "") + "</div></div>";
  }

  /* -------------------------------------------------------------- one bank */
  function card(el, symbol) {
    if (!el) return;
    el.innerHTML = '<div class="nrb-empty">Loading NRB monthly data…</div>';
    getJSON(BANK_API, { symbol: symbol }).then(function (d) {
      if (!d.ok) { el.innerHTML = '<div class="nrb-empty">' + esc(d.error || "No NRB data.") + "</div>"; return; }
      render(el, d);
    }).catch(function () { el.innerHTML = '<div class="nrb-empty">Could not load NRB data.</div>'; });
  }

  function render(el, d) {
    var rows = d.rows, by = {};
    rows.forEach(function (r) { by[r.period] = r; });
    var L = by[d.latest], Y = d.yoy_period ? by[d.yoy_period] : null;
    var fm = (+d.latest.slice(5, 7) - 4 + 12) % 12 + 1;      // month of the fiscal year (Shrawan = 1)

    var html = '<div class="nrb-kpis">' +
      kpi("Net profit · FY to date", cr(L.net_profit_ytd, 1) + " cr",
          (Y ? pct(growth(L.net_profit_ytd, Y.net_profit_ytd), true) + " vs same month last year · " : "") +
          fm + " month" + (fm > 1 ? "s" : "")) +
      kpi("Profit this month", cr(L.net_profit_month, 1) + " cr", esc(monthName(d.latest))) +
      kpi("Net interest income · FYTD", cr(L.nii_ytd, 1) + " cr",
          Y ? pct(growth(L.nii_ytd, Y.nii_ytd), true) + " YoY" : "") +
      kpi("Deposits", cr(L.deposits) + " cr", Y ? pct(growth(L.deposits, Y.deposits), true) + " YoY" : "") +
      kpi("Loans", cr(L.loans) + " cr", Y ? pct(growth(L.loans, Y.loans), true) + " YoY" : "") +
      kpi("Loans / deposits", pct(L.loan_deposit_pct), "simple ratio, not NRB's CD ratio") +
      kpi("Loan-loss provision held", cr(L.loan_loss_provision) + " cr",
          Y ? pct(growth(L.loan_loss_provision, Y.loan_loss_provision), true) + " YoY" : "") +
      kpi("Provision charged · FYTD", cr(L.provision_ytd, 1) + " cr",
          Y ? "last year " + cr(Y.provision_ytd, 1) + " cr" : "");
    // Quarterly Key Financial Indicators (commercial banks only): spread, NPL, CAR.
    var K = (d.kfi || []), KL = K[K.length - 1], KY = null;
    if (KL) {
      var want = (+KL.period.slice(0, 4) - 1) + KL.period.slice(4);
      K.forEach(function (q) { if (q.period === want) KY = q; });
      var chg = function (k) {
        if (!KY || KY[k] == null || KL[k] == null) return "";
        var dlt = KL[k] - KY[k];
        return (dlt >= 0 ? "+" : "") + dlt.toFixed(2) + " pts YoY";
      };
      html +=
        kpi("NPL (bad loans)", '<span class="' + (KL.npl >= 5 ? "nrb-down" : KL.npl < 3 ? "nrb-up" : "") + '">' +
            (KL.npl != null ? KL.npl.toFixed(2) + "%" : "—") + "</span>", chg("npl") + " · " + esc(quarterName(KL.period))) +
        kpi("Capital adequacy (CAR)", KL.car != null ? KL.car.toFixed(2) + "%" : "—",
            "CCAR " + (KL.ccar != null ? KL.ccar.toFixed(2) + "%" : "—") + " · NRB minimum 11%") +
        kpi("Spread", KL.spread != null ? KL.spread.toFixed(2) + "%" : "—",
            (KL.base_rate != null ? "base rate " + KL.base_rate.toFixed(2) + "% · " : "") + chg("spread")) +
        kpi("CD ratio (NRB)", KL.cd_ratio != null ? KL.cd_ratio.toFixed(2) + "%" : "—", "regulatory limit 90%");
    }
    html += "</div>";

    // monthly profit bars, last 24 months
    var last = rows.slice(-24).filter(function (r) { return r.net_profit_month != null; });
    if (last.length > 2) {
      var max = Math.max.apply(null, last.map(function (r) { return Math.abs(r.net_profit_month); })) || 1;
      html += '<div class="nrb-sub">Net profit each month (Rs crore)</div><div class="nrb-bars">' +
        last.map(function (r) {
          var h = Math.max(2, Math.abs(r.net_profit_month) / max * 100);
          return '<div class="nrb-bar' + (r.net_profit_month < 0 ? " neg" : "") + '" style="height:' + h +
                 '%" title="' + esc(monthName(r.period)) + ": " + cr(r.net_profit_month, 1) + ' cr"></div>';
        }).join("") + '</div><div class="nrb-barlbl">' +
        last.map(function (r) { return "<span>" + shortMonth(r.period) + "</span>"; }).join("") + "</div>";
    }

    // loan mix + monthly table side by side
    var mix = [["Hydro (electricity, gas, water)", L.loan_hydro], ["Real estate", L.loan_real_estate],
               ["Home loans", L.loan_home], ["Margin loans", L.loan_margin], ["Consumption", L.loan_consumption]];
    var mixHtml = '<div class="nrb-sub">Loan exposure · ' + esc(monthName(d.latest)) + '</div><div class="nrb-mix">' +
      mix.map(function (m) {
        var share = L.loans ? (m[1] || 0) / L.loans * 100 : 0;
        return "<div>" + esc(m[0]) + '</div><div class="track"><div class="fill" style="width:' +
               Math.min(100, share * 2) + '%"></div></div><div class="pct">' + share.toFixed(1) + "%</div>";
      }).join("") + "</div>";

    var tbl = '<div class="nrb-sub">Month by month (Rs crore)</div><div class="nrb-wrap"><table class="nrb-table">' +
      "<thead><tr><th>Month</th><th>Deposits</th><th>Loans</th><th>L/D %</th><th>NII</th>" +
      "<th>Provision</th><th>Net profit</th><th>Profit FYTD</th></tr></thead><tbody>" +
      rows.slice().reverse().slice(0, 24).map(function (r) {
        return "<tr><td>" + esc(monthName(r.period)) + "</td><td>" + cr(r.deposits) + "</td><td>" + cr(r.loans) +
               "</td><td>" + (r.loan_deposit_pct != null ? r.loan_deposit_pct.toFixed(1) : "—") +
               "</td><td>" + cr(r.nii_month, 1) + "</td><td>" + cr(r.provision_month, 1) +
               '</td><td class="' + (r.net_profit_month < 0 ? "nrb-down" : "") + '">' + cr(r.net_profit_month, 1) +
               "</td><td>" + cr(r.net_profit_ytd, 1) + "</td></tr>";
      }).join("") + "</tbody></table></div>";

    if (K.length) {
      var f2 = function (v) { return v == null ? "—" : v.toFixed(2); };
      mixHtml += '<div class="nrb-sub">Quarterly indicators (%)</div><div class="nrb-wrap" style="max-height:300px">' +
        '<table class="nrb-table"><thead><tr><th>Quarter</th><th>Spread</th><th>Base rate</th><th>NPL</th>' +
        "<th>Net NPL</th><th>CAR</th><th>CCAR</th><th>CD ratio</th></tr></thead><tbody>" +
        K.slice().reverse().slice(0, 16).map(function (q) {
          return "<tr><td>" + esc(quarterName(q.period)) + "</td><td>" + f2(q.spread) + "</td><td>" + f2(q.base_rate) +
                 '</td><td class="' + (q.npl >= 5 ? "nrb-down" : "") + '">' + f2(q.npl) + "</td><td>" + f2(q.net_npl) +
                 "</td><td>" + f2(q.car) + "</td><td>" + f2(q.ccar) + "</td><td>" + f2(q.cd_ratio) + "</td></tr>";
        }).join("") + "</tbody></table></div>";
    }
    html += '<div class="nrb-two"><div>' + mixHtml + "</div><div>" + tbl + "</div></div>";
    html += '<div class="nrb-note"><b>Source:</b> NRB "Banking and Financial Statistics, Monthly", ' +
      esc(d.latest_label) + " (NRB name: " + esc(d.nrb_code) + "). Unaudited monthly figures; NRB publishes each " +
      "month about four weeks after it ends. Profit and income are fiscal-year-to-date in NRB's file; the month's " +
      "own figure is this month's total less last month's. Banks book most provisions at quarter-end, so " +
      "monthly profit jumps around Ashwin, Poush, Chaitra and Ashadh." +
      (K.length ? " Spread, NPL, CAR and CD ratio come from NRB's quarterly <b>Key Financial Indicators</b> " +
        "of commercial banks (" + K.length + " quarters loaded)." : "") + "</div>";
    el.innerHTML = html;
  }

  /* -------------------------------------------------------------- all banks */
  var COLS = [
    { k: "symbol", t: "Bank", l: true },
    { k: "total_assets", t: "Total assets", f: function (v) { return cr(v); } },
    { k: "deposits", t: "Deposits", f: function (v) { return cr(v); } },
    { k: "deposit_growth", t: "Deposits YoY", f: function (v) { return pct(v, true); } },
    { k: "loans", t: "Loans", f: function (v) { return cr(v); } },
    { k: "loan_growth", t: "Loans YoY", f: function (v) { return pct(v, true); } },
    { k: "loan_deposit_pct", t: "L/D %", f: function (v) { return v == null ? "—" : v.toFixed(1); } },
    { k: "nii_ytd", t: "NII FYTD", f: function (v) { return cr(v, 1); } },
    { k: "nii_growth", t: "NII YoY", f: function (v) { return pct(v, true); } },
    { k: "provision_ytd", t: "Provision FYTD", f: function (v) { return cr(v, 1); } },
    { k: "net_profit_ytd", t: "Net profit FYTD", f: function (v) { return cr(v, 1); } },
    { k: "profit_growth", t: "Profit YoY", f: function (v) { return pct(v, true); } },
    { k: "spread", t: "Spread %", kfi: true, f: function (v) { return v == null ? "—" : v.toFixed(2); } },
    { k: "npl", t: "NPL %", kfi: true, f: function (v) {
        return v == null ? "—" : '<span class="' + (v >= 5 ? "nrb-down" : v < 3 ? "nrb-up" : "") + '">' + v.toFixed(2) + "</span>"; } },
    { k: "car", t: "CAR %", kfi: true, f: function (v) {
        return v == null ? "—" : '<span class="' + (v < 11.5 ? "nrb-down" : "") + '">' + v.toFixed(2) + "</span>"; } },
    { k: "loan_loss_provision", t: "LLP held", f: function (v) { return cr(v); } }
  ];
  function quarterName(p) {                  // quarter-end month: "Ashwin 2083 (Q1)"
    var q = { "06": "Q1", "09": "Q2", "12": "Q3", "03": "Q4" }[String(p).slice(5, 7)];
    return monthName(p) + (q ? " (" + q + ")" : "");
  }

  function ranking(el) {
    if (!el || el.dataset.ready) return;
    el.dataset.ready = "1";
    el.innerHTML =
      '<div class="dsx-controls">' +
        '<div class="dsx-field">Group <select class="dsx-select" id="nrb-group"></select></div>' +
        '<div class="dsx-field">Month <select class="dsx-select" id="nrb-period"></select></div>' +
        '<div class="dsx-field">Search <input class="dsx-select" id="nrb-q" type="search" placeholder="Symbol or name"></div>' +
      "</div>" +
      '<div id="nrb-head" class="nrb-note" style="margin:0 0 10px"></div>' +
      '<div class="nrb-wrap" style="max-height:640px"><table class="nrb-table" id="nrb-rank"></table></div>' +
      '<div class="nrb-note"><b>Source:</b> NRB "Banking and Financial Statistics, Monthly", bank-wise sheets, ' +
      "loaded straight from nrb.org.np and cross-checked line by line against funda.aurasrp.com.np. " +
      "Rs crore. FYTD = Shrawan to the selected month; YoY compares the same month a year earlier. " +
      "L/D % is loans ÷ deposits (NRB's regulatory CD ratio also counts core capital). LLP held = loan-loss " +
      "provision on the balance sheet. Click a heading to sort; click a bank to open its Stock 360.</div>";
    var state = { group: "Commercial Bank", period: "", rows: [], sort: "total_assets", dir: -1 };
    var g = el.querySelector("#nrb-group"), p = el.querySelector("#nrb-period"), q = el.querySelector("#nrb-q");

    function draw() {
      var needle = (q.value || "").trim().toLowerCase();
      var rows = state.rows.filter(function (r) {
        return !needle || (r.symbol + " " + r.code + " " + r.name).toLowerCase().indexOf(needle) >= 0;
      }).sort(function (a, b) {
        var x = a[state.sort], y = b[state.sort];
        if (state.sort === "symbol") { x = a.symbol || a.code; y = b.symbol || b.code; return x.localeCompare(y) * state.dir; }
        if (x == null && y == null) return 0;
        if (x == null) return 1;
        if (y == null) return -1;
        return (x - y) * state.dir;
      });
      var t = el.querySelector("#nrb-rank");
      var cols = COLS.filter(function (c) { return !c.kfi || state.hasKfi; });
      t.innerHTML = "<thead><tr>" + cols.map(function (c) {
        var on = c.k === state.sort;
        return '<th data-k="' + c.k + '" class="' + (c.l ? "l " : "") + (on ? "sorted" : "") +
               '" data-dir="' + (on ? (state.dir > 0 ? "▴" : "▾") : "") + '">' + esc(c.t) + "</th>";
      }).join("") + "</tr></thead><tbody>" + (rows.length ? rows.map(function (r) {
        return "<tr>" + cols.map(function (c) {
          if (c.k === "symbol") {
            var name = esc(r.name || r.code);
            return '<td class="l" title="' + name + '">' + (r.symbol
              ? '<a href="/stock/' + encodeURIComponent(r.symbol) + '/">' + esc(r.symbol) + "</a>"
              : esc(r.code) + ' <span class="nrb-muted">(not listed)</span>') + "</td>";
          }
          return "<td>" + c.f(r[c.k]) + "</td>";
        }).join("") + "</tr>";
      }).join("") : '<tr><td colspan="' + cols.length + '" class="nrb-empty">No banks match.</td></tr>') + "</tbody>";
      [].forEach.call(t.querySelectorAll("th"), function (th) {
        th.addEventListener("click", function () {
          var k = th.getAttribute("data-k");
          if (k === state.sort) state.dir = -state.dir;
          else { state.sort = k; state.dir = k === "symbol" ? 1 : -1; }
          draw();
        });
      });
    }

    function load() {
      el.querySelector("#nrb-head").textContent = "Loading…";
      getJSON(RANK_API, { group: state.group, period: state.period }).then(function (d) {
        if (!d.ok) { el.querySelector("#nrb-head").textContent = d.error || "No data."; return; }
        state.rows = d.rows; state.period = d.period; state.hasKfi = !!d.kfi_period;
        g.innerHTML = d.groups.map(function (x) {
          return '<option' + (x === d.group ? " selected" : "") + ">" + esc(x) + "</option>"; }).join("");
        p.innerHTML = d.periods.map(function (x) {
          return '<option value="' + x + '"' + (x === d.period ? " selected" : "") + ">" + esc(monthName(x)) + "</option>"; }).join("");
        var tot = function (k) { return d.rows.reduce(function (s, r) { return s + (r[k] || 0); }, 0); };
        el.querySelector("#nrb-head").innerHTML = "<b>" + d.rows.length + " " + esc(d.group.toLowerCase()) +
          (d.rows.length === 1 ? "" : "s") + " · " + esc(monthName(d.period)) + "</b> · deposits " + cr(tot("deposits")) +
          " cr · loans " + cr(tot("loans")) + " cr · net profit FYTD " + cr(tot("net_profit_ytd"), 1) + " cr" +
          (tot("net_profit_prev_ytd") ? " (" + pct(growth(tot("net_profit_ytd"), tot("net_profit_prev_ytd")), true) + " YoY)" : "") +
          (d.kfi_period ? '<br>Spread, NPL and CAR: NRB quarterly Key Financial Indicators, <b>' +
            esc(quarterName(d.kfi_period)) + "</b> (the newest quarter at or before this month). " +
            'NPL in <span class="nrb-down">red</span> at 5% or more, CAR in red below 11.5% (NRB minimum 11%).' : "");
        draw();
      }).catch(function () { el.querySelector("#nrb-head").textContent = "Could not load NRB data."; });
    }
    g.addEventListener("change", function () { state.group = g.value; load(); });
    p.addEventListener("change", function () { state.period = p.value; load(); });
    q.addEventListener("input", draw);
    load();
  }

  window.NrbMonthly = { card: card, ranking: ranking };

  document.addEventListener("DOMContentLoaded", function () {
    var c = document.getElementById("nrbCard");
    if (c) card(c, c.getAttribute("data-symbol"));
    var panel = document.getElementById("panel-nrb"), tab = document.querySelector(".dsx-tab[data-tab='nrb']");
    if (panel) {
      var host = document.getElementById("nrb-rank-host");
      if (panel.classList.contains("active")) ranking(host);
      if (tab) tab.addEventListener("click", function () { ranking(host); });
    }
  });
})();
