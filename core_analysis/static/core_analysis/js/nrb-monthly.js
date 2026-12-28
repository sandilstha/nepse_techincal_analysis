/* NRB monthly bank statistics.
 *
 *   NrbMonthly.card(el, symbol)  Stock 360: one bank, month by month
 *   NrbMonthly.ranking(el)       Fundamentals "Banks (NRB)" tab: every bank, one month
 *   NrbMonthly.forecastTest(el)  its "Quarter forecast" sub-tab: next quarter, and the accuracy test
 *   NrbMonthly.fullYear(el)      its "Full-year P&L" sub-tab: the projected fiscal year
 *
 * Source: NRB "Banking and Financial Statistics, Monthly" (bank-wise sheets),
 * loaded by `manage.py sync_nrb_monthly`. NRB publishes Rs million; shown here
 * in Rs crore (1 crore = 10 million), the unit Nepali reports are read in.
 */
(function () {
  "use strict";
  var BANK_API = "/nrb/api/bank/", RANK_API = "/nrb/api/ranking/", TEST_API = "/nrb/api/forecast-test/",
      STMT_API = "/nrb/api/forecast-statement/", YEAR_API = "/nrb/api/full-year/";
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
    var t = (signed && v > 0 ? "+" : "") + v.toFixed(1).replace(/^-0\.0$/, "0.0") + "%";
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
    { k: "spread", t: "Spread %", rate: true, f: function (v, r) { return dated(v, r.spread_period, r.spread_origin); } },
    { k: "base_rate", t: "Base rate %", rate: true, f: function (v, r) {
        return dated(v, r.base_period, r.base_origin, r.avg_base_rate != null ? "Average of the last 3 months: " + r.avg_base_rate.toFixed(2) + "%" : ""); } },
    { k: "npl", t: "NPL %", kfi: true, f: function (v) {
        return v == null ? "—" : '<span class="' + (v >= 5 ? "nrb-down" : v < 3 ? "nrb-up" : "") + '">' + v.toFixed(2) + "</span>"; } },
    { k: "car", t: "CAR %", kfi: true, f: function (v) {
        return v == null ? "—" : '<span class="' + (v < 11.5 ? "nrb-down" : "") + '">' + v.toFixed(2) + "</span>"; } },
    { k: "loan_loss_provision", t: "LLP held", f: function (v) { return cr(v); } }
  ];
  var MARK = { file: "*", site: "†" };       // where a figure came from, when not the bank's own site
  var spreadNewest = null;                   // newest month any bank on screen has published
  function dated(v, period, origin, tip) {   // figure with its own month underneath
    if (v == null) return "—";
    var late = period && spreadNewest && period < spreadNewest;
    return '<span title="' + esc(tip || "") + '">' + v.toFixed(2) + (MARK[origin] || "") + "</span>" +
      '<div class="nrb-mo' + (late ? " late" : "") + '">' + esc(monthName(period)) + "</div>";
  }
  function spreadTable(d) {                  // last months side by side, with each bank's own page
    var m = d.spread_months, P = m && m.periods || [];
    if (!P.length) return "";
    var key = function (r) { return r.symbol || r.code; };
    var rows = d.rows.filter(function (r) { return m.rows[key(r)] || r.spread_url; })
      .sort(function (a, b) { return key(a).localeCompare(key(b)); });
    return '<div class="nrb-sub">Interest spread by month (%)</div><div class="nrb-wrap"><table class="nrb-table nrb-plain">' +
      "<thead><tr><th>Bank</th>" + P.map(function (p) { return "<th>" + esc(monthName(p)) + "</th>"; }).join("") +
      "<th>Change</th><th>Source</th></tr></thead><tbody>" + rows.map(function (r) {
        var x = m.rows[key(r)] || {}, a = x[P[0]], b = x[P[1]];
        var ch = a && b ? a.v - b.v : null;
        return "<tr><td>" + esc(key(r)) + "</td>" + P.map(function (p) {
          return "<td>" + (x[p] ? x[p].v.toFixed(2) + (MARK[x[p].o] || "") : '<span class="nrb-muted">—</span>') + "</td>";
        }).join("") + "<td>" + (ch == null ? '<span class="nrb-muted">—</span>' : '<span class="' +
          (ch > 0.004 ? "nrb-up" : ch < -0.004 ? "nrb-down" : "") + '">' + (ch > 0.004 ? "+" : "") + ch.toFixed(2) + "</span>") +
          "</td><td>" + (/^https?:/.test(r.spread_url) ? '<a href="' + esc(r.spread_url) +
          '" target="_blank" rel="noopener">Open page ↗</a>' : "—") + "</td></tr>";
      }).join("") + "</tbody></table></div>" +
      '<div class="nrb-note">No mark = read from the bank\'s own website. † = from ' +
      '<a href="https://bankstatsnepal.com/base-rate-spread/commercial-banks/" target="_blank" rel="noopener">BankStatsNepal</a>, ' +
      "which collects the banks' disclosures. * = entered by hand, not confirmed. — = no figure for that month yet. " +
      "Change compares the two newest months.</div>";
  }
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
      '<div id="nrb-spread"></div>' +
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
      var cols = COLS.filter(function (c) { return (!c.kfi || state.hasKfi) && (!c.rate || spreadNewest); });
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
          return "<td>" + c.f(r[c.k], r) + "</td>";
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
        spreadNewest = d.rows.reduce(function (s, r) { return r.spread_period > (s || "") ? r.spread_period : s; }, null);
        el.querySelector("#nrb-spread").innerHTML = spreadTable(d);
        g.innerHTML = d.groups.map(function (x) {
          return '<option' + (x === d.group ? " selected" : "") + ">" + esc(x) + "</option>"; }).join("");
        p.innerHTML = d.periods.map(function (x) {
          return '<option value="' + x + '"' + (x === d.period ? " selected" : "") + ">" + esc(monthName(x)) + "</option>"; }).join("");
        var tot = function (k) { return d.rows.reduce(function (s, r) { return s + (r[k] || 0); }, 0); };
        el.querySelector("#nrb-head").innerHTML = "<b>" + d.rows.length + " " + esc(d.group.toLowerCase()) +
          (d.rows.length === 1 ? "" : "s") + " · " + esc(monthName(d.period)) + "</b> · deposits " + cr(tot("deposits")) +
          " cr · loans " + cr(tot("loans")) + " cr · net profit FYTD " + cr(tot("net_profit_ytd"), 1) + " cr" +
          (tot("net_profit_prev_ytd") ? " (" + pct(growth(tot("net_profit_ytd"), tot("net_profit_prev_ytd")), true) + " YoY)" : "") +
          (spreadNewest ? '<br>Spread and base rate: the newest month each one has published, shown under the figure (<span class="nrb-late">amber</span> = ' +
            "older than " + esc(monthName(spreadNewest)) + "). † = from BankStatsNepal, * = entered by hand." +
            (d.kfi_period ? " NRB's quarterly figure is used where there is no monthly one." : "") : "") +
          (d.kfi_period ? " NPL and CAR: NRB quarterly Key Financial Indicators, <b>" +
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

  /* --------------------------------------------------------- forecast test */
  var LINES = [["nii", "Net interest income"], ["other", "Other income less running costs"],
               ["ppop", "Profit before provisions"], ["provision", "Loan-loss provisions"], ["profit", "Net profit"]];
  var STAGES = [["0", "Before the quarter's data"], ["1", "1 NRB month in"], ["2", "2 NRB months in"]];

  // The same rules as services/bank_forecast.py: change both together.
  var METHOD = '<details class="nrb-method"><summary>Detailed method: how each figure is calculated</summary><ol>' +
    "<li><b>Turn published figures into single quarters.</b> Reports and NRB's file run from Shrawan to date, so a quarter = this total − the previous quarter's total. Q1 is used as it is.</li>" +
    "<li><b>Average loans</b> = the average of four points: loans at the end of the month before the quarter, and at the end of each of its three months. A month NRB has not published yet is the last known one grown at the bank's own pace of the past 12 months.</li>" +
    "<li><b>The bank's own margin</b> = net interest income ÷ average loans, worked out for each of the last 3 quarters and then averaged. It is a rate for one quarter, not a year.</li>" +
    "<li><b>Net interest income.</b> Base = margin × average loans.<ul>" +
      "<li>No NRB month out: the base.</li>" +
      "<li>1 month out: ½ × (that month's income × 3) + ½ × base.</li>" +
      "<li>2 months out: the two months' actual income + ⅓ × base for the third.</li>" +
      "<li>3 months out: NRB's actual income.</li></ul>" +
      "Interest income and interest expense use the same steps separately, so their difference is exactly this figure.</li>" +
    "<li><b>Fees, trading and other income, staff and other costs, depreciation, non-operating items</b> = ½ × the last 4 quarters' average + ½ × the same quarter last year.</li>" +
    "<li><b>Profit before provisions</b> = net interest income + fees (net) + trading + other income − staff − other costs − depreciation.</li>" +
    "<li><b>Provisions</b> = the average of the last 8 quarters (at least 4 are needed). Write-backs count as negative.</li>" +
    "<li><b>Net profit</b> = 65% × (profit before provisions − provisions). Across these banks, net profit has been about 64% of operating profit. Income tax is the difference between profit before tax and net profit. When NRB's quarter-end month is out, its own net profit is used and the provision is set to fit it.</li>" +
    "<li><b>Net profit range.</b> Each past miss is measured as (published − forecast) ÷ forecast profit before provisions. A bank's usual miss is its own average, blended with 4 quarters' worth of the all-bank average. All misses are divided by their bank's usual miss, the lowest and highest tenth are dropped, and what is left is scaled back to this bank and added to the forecast.</li>" +
    "<li><b>Scoring.</b> Every past quarter is forecast using earlier quarters only. Miss = the gap between forecast and published, ÷ published.</li>" +
    "</ol><p>Not used in the forecast: the interest spread and the base rate. The table above shows that adding the change in spread did not make net interest income clearly closer. " +
    "Not covered: rule changes, mergers, one-off recoveries or write-backs, and a bank's own plans.</p></details>";

  function forecastTest(el) {
    if (!el || el.dataset.ready) return;
    el.dataset.ready = "1";
    el.innerHTML = '<div class="nrb-empty">Working out the forecast…</div>';
    getJSON(TEST_API).then(function (d) {
      if (!d.ok) { el.innerHTML = '<div class="nrb-empty">' + esc(d.error || "No data.") + "</div>"; return; }
      el.innerHTML = '<div id="nrb-next"></div><div id="nrb-test"></div>';
      drawNext(el.querySelector("#nrb-next"), d);
      drawTest(el.querySelector("#nrb-test"), d);
    }).catch(function () { delete el.dataset.ready; el.innerHTML = '<div class="nrb-empty">Could not load the forecast.</div>'; });
  }

  function drawNext(el, d) {
    var x = d.next;
    if (!x) return;
    var state = { sort: "ppop", dir: -1 };
    var miss = d.stages[String(Math.min(x.months_in, 2))].all;
    var w = function (v) { return cr(Math.round(v / 10) * 10 || 0); };      // whole crore, never "-0"
    var range = function (a, b) { return a == null ? "—" : Math.abs(a - b) < 0.05 ? w(a) : w(a) + " to " + w(b); };
    var exact = function (r) { return r.published ? "published" : x.months_in === 3 ? "NRB figure" : ""; };
    x.rows.forEach(function (r) {
      r.nii_growth = growth(r.nii, r.last_nii); r.ppop_growth = growth(r.ppop, r.last_ppop);
      r.loan_pct = r.loan_growth == null ? null : r.loan_growth * 100;
      r.loan_gap = r.loan_pct == null || x.bfi_growth == null ? null : r.loan_pct - x.bfi_growth * 100;
      r.bank_miss = miss.banks[r.s] && miss.banks[r.s].nii ? miss.banks[r.s].nii.miss : null;
    });
    var cols = [["s", "Bank", function (r) { return '<button type="button" class="nrb-pick" data-bank="' + esc(r.s) + '" title="Open the full profit and loss forecast">' + esc(r.s) + "</button>" + (exact(r) ? '<div class="nrb-mo">' + exact(r) + "</div>" : ""); }],
      ["loan_pct", "Loans, 1 year", function (r) { return pct(r.loan_pct, true); }],
      ["loan_gap", "Against all BFIs", function (r) { return r.loan_gap == null ? "—" : '<span class="' + (r.loan_gap >= 0 ? "nrb-up" : "nrb-down") + '">' + (r.loan_gap > 0 ? "+" : "") + r.loan_gap.toFixed(1) + " pts</span>"; }],
      ["nii", "Net interest income", function (r) { return "<b>" + cr(r.nii) + "</b>"; }],
      ["nii_growth", "vs last year", function (r) { return pct(r.nii_growth, true); }],
      ["bank_miss", "Past average miss", function (r) { return r.bank_miss == null ? "—" : "±" + r.bank_miss.toFixed(1) + "%"; }],
      ["ppop", "Profit before provisions", function (r) { return "<b>" + cr(r.ppop) + "</b>"; }],
      ["ppop_growth", "vs last year", function (r) { return pct(r.ppop_growth, true); }],
      ["low", "Net profit, low to high", function (r) { return "<b>" + range(r.low, r.high) + "</b>"; }],
      ["last_profit", "Net profit " + x.last_label, function (r) { return cr(r.last_profit); }]];
    if (x.quarter > 1) cols.push(["ytd_low", "Net profit, " + x.quarter * 3 + " months to date", function (r) { return range(r.ytd_low, r.ytd_high); }]);
    var known = x.months.slice(0, x.months_in).map(monthName).join(", ");
    function draw() {
      var rows = x.rows.slice().sort(function (a, b) {
        var p = a[state.sort], q = b[state.sort];
        if (state.sort === "s") return p.localeCompare(q) * state.dir;
        if (p == null || q == null) return p == null ? (q == null ? 0 : 1) : -1;
        return (p - q) * state.dir;
      });
      el.innerHTML = '<div class="nrb-sub" style="margin-top:0">FY ' + esc(x.label) + " forecast (Rs crore, this quarter alone)</div>" +
        '<div class="nrb-wrap" style="max-height:none"><table class="nrb-table" id="nrb-next-table"><thead><tr>' + cols.map(function (c) {
          var on = c[0] === state.sort;
          return '<th data-k="' + c[0] + '"' + (on ? ' class="sorted" data-dir="' + (state.dir > 0 ? "▴" : "▾") + '"' : "") + ">" + esc(c[1]) + "</th>"; }).join("") +
        "</tr></thead><tbody>" + rows.map(function (r) {
          return "<tr>" + cols.map(function (c) { return "<td>" + c[2](r) + "</td>"; }).join("") + "</tr>"; }).join("") + "</tbody></table></div>" +
        '<div class="nrb-note">' + (known ? "Uses NRB's figures for " + esc(known) + " and updates itself when the next month is loaded. " : "Made before any NRB month of this quarter is out. ") +
          (x.bfi_growth == null ? "" : "Loans of all banks, development banks and finance companies together grew <b>" + (x.bfi_growth * 100).toFixed(1) + "%</b> in the year to " + esc(monthName(x.loan_month)) +
            "; a plus against that means the bank is gaining share. ") +
          (x.months_in === 3 ? "Net profit is NRB's own quarter-end figure. " :
          "Net profit is a range because provisions cannot be predicted: ranges made the same way held the published profit in " + x.held[0] + " of " + x.held[1] + " past cases. " +
          "A loss at the low end means a loss has been possible for that bank, not that one is expected. ") +
          "This is a calculation from past figures, not the bank's guidance. <b>Click a bank for its full profit and loss statement.</b></div>";
      [].forEach.call(el.querySelectorAll(".nrb-pick"), function (b) {
        b.addEventListener("click", function () { open(b.dataset.bank); });
      });
      [].forEach.call(el.querySelectorAll("th"), function (th) {
        th.addEventListener("click", function () {
          var k = th.dataset.k;
          state = k === state.sort ? { sort: k, dir: -state.dir } : { sort: k, dir: k === "s" ? 1 : -1 };
          draw();
        });
      });
    }
    function open(sym) {                      // the bank's statement takes the table's place
      el.innerHTML = '<div class="nrb-empty">Loading ' + esc(sym) + "…</div>";
      getJSON(STMT_API, { symbol: sym }).then(function (s) { drawStatement(sym, s); })
        .catch(function () { drawStatement(sym, { ok: false, error: "Could not load the statement." }); });
    }
    function drawStatement(sym, s) {
      var six = s.ok && s.quarter > 1, was = function (v) { return v == null ? "—" : cr(v, 1); };
      var change = function (r) {              // a % change means little across zero
        return r.value == null || r.last_year == null || r.last_year <= 0 || r.value < 0 ? '<span class="nrb-muted">—</span>'
          : '<span>' + pct(growth(r.value, r.last_year), true).replace(/<[^>]+>/g, "") + "</span>"; };
      var head = '<div class="nrb-stmt-bar"><button type="button" class="dsx-select" id="nrb-back">← All banks</button>' +
        '<label>Bank <select class="dsx-select" id="nrb-stmt-bank">' + x.rows.map(function (r) { return r.s; }).sort().map(function (c) {
          return "<option" + (c === sym ? " selected" : "") + ">" + esc(c) + "</option>"; }).join("") + "</select></label>" +
        '<a href="/stock/' + encodeURIComponent(sym) + '/">Open Stock 360</a></div>';
      if (!s.ok) el.innerHTML = head + '<div class="nrb-empty">' + esc(s.error || "No data.") + "</div>";
      else {
        var word = s.published ? "Published" : "Forecast", span = 6 + (six ? 2 : 0) + (s.month ? 1 : 0);
        var rough = s.rows.some(function (r) { return r.month_rough; });
        el.innerHTML = head + '<div class="nrb-sub">' + esc(sym) + " · profit and loss · FY " + esc(s.label) + " " + word.toLowerCase() + " (Rs crore)</div>" +
          '<div class="nrb-wrap" style="max-height:none"><table class="nrb-table nrb-plain nrb-stmt"><thead><tr><th>Line</th><th>' +
          esc(s.last_label) + "<br>published</th><th>" + esc(s.previous_label) + "<br>published</th>" + (s.month ? "<th>" + esc(monthName(s.month)) + "<br>NRB, 1 month</th>" : "") + '<th class="fc">' + esc(s.label) + "<br>" + word.toLowerCase() +
          "</th><th>vs last year</th><th>Typical miss<br>all banks</th>" +
          (six ? "<th>" + s.quarter * 3 + " months<br>last year</th><th>" + s.quarter * 3 + " months<br>" + word.toLowerCase() + "</th>" : "") + "</tr></thead><tbody>" +
          s.rows.map(function (r) {
            var row = '<tr class="' + r.kind + '"><td>' + esc(r.name) + "</td><td>" + was(r.last_year) + "</td><td>" + was(r.previous) + "</td>" +
              (s.month ? "<td>" + (r.key === "depreciation" ? '<span class="nrb-muted">in the line above</span>' : (r.month_rough ? "≈ " : "") + was(r.month)) + "</td>" : "") +
              '<td class="fc">' + was(r.value) + "</td><td>" + change(r) + "</td><td>" + (r.typical == null ? "—" : r.typical.toFixed(0) + "%") + "</td>" +
              (six ? "<td>" + was(r.ytd_last_year) + "</td><td>" + was(r.ytd) + "</td>" : "") + "</tr>";
            if (r.key === "profit" && s.range) row += '<tr class="rng"><td colspan="' + span + '">Likely range for net profit: <b>' +
              cr(s.range[0]) + " to " + cr(s.range[1]) + " crore</b> for the quarter (8 in 10 past results fell inside)</td></tr>";
            return row; }).join("") + "</tbody></table></div>" +
          '<div class="nrb-note">Expense and provision lines are shown as positive amounts and are taken away. ' +
            (s.month ? "<b>" + esc(monthName(s.month)) + "</b> is that month alone, from NRB's monthly file; a quarter is three such months. " +
              "Banks book most provisions at quarter-end, so profit in the other months looks high. " +
              (rough ? "≈ = " + esc(sym) + " groups this line differently in NRB's form, so it does not compare exactly with the published column. " : "") : "") + (s.published ? "" :
            "Interest lines come from loans, the bank's own margin and NRB's monthly figures. Fees, costs and non-operating lines are half the last 4 quarters' average and half the same quarter last year. " +
            "Provisions are the average of the last 8 quarters and are the weakest line, so treat everything below them as a middle estimate. " +
            "Net profit is 65% of operating profit, the banks' usual share, and income tax is the difference. " +
            "The reserve transfers and distributable profit are not forecast; they depend on year-end rules. ") +
            "Typical miss is the middle miss of this method on past quarters of all " + d.banks + " banks.</div>";
      }
      el.querySelector("#nrb-back").addEventListener("click", function () {
        draw(); var b = el.querySelector('.nrb-pick[data-bank="' + sym + '"]'); if (b) b.focus(); });
      el.querySelector("#nrb-stmt-bank").addEventListener("change", function () { open(this.value); });
      el.querySelector("#nrb-back").focus({ preventScroll: true });
    }
    draw();
  }

  function drawTest(el, d) {
    var state = { stage: "1", bank: "NABIL" };
    var p1 = function (x, k) { return x ? x[k || "miss"].toFixed(1) + "%" : "—"; };
    var span = function (s) { return s ? esc(s[0]) + " to " + esc(s[1]) : ""; };
    var VERDICT = { yes: ["nrb-up", "Beats a plain guess"], late: ["nrb-late", "Only in the later quarters"],
                    early: ["nrb-late", "Only in the first year"], no: ["nrb-muted", "No better than a plain guess"] };
    var best = function (l) { return !l.last ? l.avg4 : !l.avg4 || l.last.miss < l.avg4.miss ? l.last : l.avg4; };

    function draw() {
      var s = d.stages[state.stage], A = s.all, E = s.early.lines, L = s.late.lines;
      var codes = Object.keys(A.banks).sort(function (a, b) { return A.banks[a].nii.miss - A.banks[b].nii.miss; });
      if (codes.indexOf(state.bank) < 0) state.bank = codes[0];
      var rows = s.rows.filter(function (r) { return r.s === state.bank; }).sort(function (a, b) { return b.t - a.t; });
      var n = A.lines.nii.own ? A.lines.nii.own.n : 0;
      var diff = function (x) { return x && x[1] ? pct((x[0] / Math.abs(x[1]) - (x[1] < 0 ? -1 : 1)) * 100, true).replace(/nrb-(up|down)/, "") : "—"; };
      el.innerHTML = '<h3 class="nrb-h">Accuracy test: how past forecasts did</h3>' +
        '<div class="dsx-controls"><div class="dsx-field"><label for="nrb-ft-stage">Forecast made</label> <select class="dsx-select" id="nrb-ft-stage">' +
          STAGES.map(function (x) { return '<option value="' + x[0] + '"' + (x[0] === state.stage ? " selected" : "") + ">" + x[1] + "</option>"; }).join("") +
        "</select></div></div>" +
        '<div class="nrb-kpis">' +
          kpi("Net interest income", p1(A.lines.nii.own, "typical"), "typical miss") +
          kpi("Profit before provisions", p1(A.lines.ppop.own, "typical"), "typical miss") +
          kpi("Net profit", p1(A.lines.profit.own, "typical"), "typical miss") +
          kpi("Net profit, if provisions were known", p1(A.known_provision, "typical"), "typical miss: provisions are the main unknown") +
        "</div>" +
        '<div class="nrb-sub">How close, line by line · ' + d.banks + " banks, " + n + " bank-quarters</div>" +
        '<div class="nrb-wrap"><table class="nrb-table nrb-plain"><thead><tr><th>Line</th><th>Typical miss</th><th>Within 10%</th>' +
          "<th>Average miss<br>" + esc(d.early[0].slice(0, 7)) + "</th><th>Plain guess<br>" + esc(d.early[0].slice(0, 7)) + "</th>" +
          "<th>Average miss<br>since " + esc(d.late[0].slice(0, 7)) + "</th><th>Plain guess<br>since " + esc(d.late[0].slice(0, 7)) + '</th><th class="l">Verdict</th></tr></thead><tbody>' +
        LINES.map(function (x) {
          var k = x[0], v = VERDICT[s.verdicts[k]];
          return "<tr><td>" + x[1] + "</td><td><b>" + p1(A.lines[k].own, "typical") + "</b></td><td>" +
            (A.lines[k].own ? A.lines[k].own.in10.toFixed(0) + "%" : "—") + "</td><td>" + p1(E[k].own) + "</td><td>" + p1(best(E[k])) +
            "</td><td>" + p1(L[k].own) + "</td><td>" + p1(best(L[k])) + '</td><td class="l"><span class="' + v[0] + '">' + v[1] + "</span></td></tr>";
        }).join("") + "</tbody></table></div>" +
        '<div class="nrb-note">Typical miss = the middle one of all misses. Average miss = all misses added up ÷ all published figures, so big banks and bad quarters count more. ' +
          "Plain guess = the better of last quarter repeated and the last 4 quarters' average. A forecast must cut that miss by a tenth in both periods to count as beating it.</div>" +

        '<div class="nrb-two"><div>' +
        '<div class="nrb-sub">Does the interest spread help?</div><div class="nrb-wrap"><table class="nrb-table nrb-plain"><thead><tr><th>Net interest income from</th><th>Typical miss</th><th>Average miss</th></tr></thead><tbody>' +
          [["Loans, own margin" + (state.stage === "0" ? "" : ", NRB months (used)"), A.spread["without"]],
           ["The same + change in spread", A.spread["with"]],
           state.stage === "0" ? null : ["Loans, own margin and spread, no NRB income", A.spread.only]].filter(Boolean).map(function (x) {
            return "<tr><td>" + x[0] + "</td><td>" + p1(x[1], "typical") + "</td><td>" + p1(x[1]) + "</td></tr>"; }).join("") +
          "</tbody></table></div>" +
          '<div class="nrb-note">Same ' + (A.spread["with"] ? A.spread["with"].n : 0) + " bank-quarters in each row, where a spread was published in time.</div>" +
        '<div class="nrb-sub">By bank: average miss</div><div class="nrb-wrap" style="max-height:420px"><table class="nrb-table nrb-plain"><thead><tr><th>Bank</th><th>Net interest income</th><th>Before provisions</th><th>Net profit</th></tr></thead><tbody>' +
          codes.map(function (c) { var b = A.banks[c];
            return "<tr" + (c === state.bank ? ' class="nrb-on"' : "") + '><td><button type="button" class="nrb-pick" data-bank="' + esc(c) + '">' + esc(c) + "</button></td><td>" + p1(b.nii) + "</td><td>" + p1(b.ppop) + "</td><td>" + p1(b.profit) + "</td></tr>"; }).join("") +
          "</tbody></table></div></div><div>" +
        '<div class="nrb-sub">' + esc(state.bank) + ': forecast against published (Rs crore, quarter alone)</div><div class="nrb-wrap" style="max-height:none"><table class="nrb-table nrb-plain"><thead><tr><th rowspan="2">Quarter</th><th colspan="3">Net interest income</th><th colspan="3">Net profit</th></tr><tr><th>Forecast</th><th>Published</th><th>Off by</th><th>Forecast</th><th>Published</th><th>Off by</th></tr></thead><tbody>' +
          rows.map(function (r) {
            var c = function (x) { return x ? "<td>" + cr(x[0], 1) + "</td><td>" + cr(x[1], 1) + "</td><td>" + diff(x) + "</td>" : "<td>—</td><td>—</td><td>—</td>"; };
            return "<tr><td>" + esc(d.labels[r.t]) + "</td>" + c(r.nii) + c(r.profit) + "</tr>"; }).join("") +
          '</tbody></table></div><div class="nrb-note">Pick a bank in the list to see its quarters.</div></div></div>' +

        '<div class="nrb-note"><b>How it works:</b> each quarter from ' + span([d.early[0], d.late[1]]) + " is forecast with only what was out at the time, then compared with the published report. " +
          "Net interest income = loans × the bank's own margin over the last 3 quarters, mixed with NRB's monthly income once it is out. " +
          "Other income and costs, and provisions, follow the bank's own past quarters. Net profit = 65% of what is left, after tax and non-operating items. " +
          "The method was settled with these same quarters in view, so new quarters may miss by a little more.<br>" +
          "NRB's file for the last month of a quarter shows the same net profit as the published report in " + d.nrb_match[0] + " of " + d.nrb_match[1] + " cases.</div>" + METHOD;
      el.querySelector("#nrb-ft-stage").addEventListener("change", function () { state.stage = this.value; draw(); el.querySelector("#nrb-ft-stage").focus(); });
      [].forEach.call(el.querySelectorAll(".nrb-pick"), function (b) {
        b.addEventListener("click", function () {
          var top = b.closest(".nrb-wrap").scrollTop; state.bank = b.dataset.bank; draw();
          var again = el.querySelector('.nrb-pick[data-bank="' + state.bank + '"]');
          again.closest(".nrb-wrap").scrollTop = top; again.focus({ preventScroll: true });
        });
      });
    }
    draw();
  }

  /* -------------------------------------------------- full-year projection */
  function fullYear(el) {
    if (!el || el.dataset.ready) return;
    el.dataset.ready = "1";
    el.innerHTML = '<div class="nrb-empty">Projecting the year…</div>';
    getJSON(YEAR_API).then(function (d) {
      if (!d.ok) { el.innerHTML = '<div class="nrb-empty">' + esc(d.error || "No data.") + "</div>"; return; }
      drawYear(el, d);
    }).catch(function () { delete el.dataset.ready; el.innerHTML = '<div class="nrb-empty">Could not load the projection.</div>'; });
  }

  function drawYear(el, d) {
    var state = { sort: "best", workings: false };
    var n2 = function (v) { return v == null ? "—" : v.toFixed(2); };
    var w = function (v) { return v == null ? "—" : cr(Math.round(v / 10) * 10 || 0); };
    var pc = function (v) { return v == null ? "—" : v.toFixed(2) + "%"; };
    var plain = function (html) { return html.replace(/<[^>]+>/g, ""); };
    var grow = function (a, b) { return b > 0 ? pct(growth(a, b), true) : '<span class="nrb-muted">' + (b == null ? "—" : "from a loss") + "</span>"; };
    var miss = function (v) { return v == null ? "—" : Math.abs(v) > 200 ? "over 200%" : Math.abs(v).toFixed(0) + "%"; };
    var signed = function (v) { return (v > 0 ? "+" : v < 0 ? "-" : "") + cr(Math.abs(v)); };
    d.banks.forEach(function (b) {
      var m = b.track.map(function (t) { return Math.abs(t.miss); }).sort(function (x, y) { return x - y; });
      b.growth = b.last > 0 ? growth(b.best, b.last) : null;
      b.past = m.length ? m[Math.floor((m.length - 1) / 2)] : null;
      b.loan = b.drivers.loans.yoy ? (b.drivers.loans.yoy - 1) * 100 : null;
    });
    var SORTS = [["best", "Largest profit", -1], ["growth", "Fastest growth", -1], ["eps", "Highest EPS", -1], ["pe", "Lowest P/E", 1],
                 ["loan", "Fastest loan growth", -1], ["past", "Closest in past years", 1], ["s", "Name", 1]];

    /* One scale for every bank, so ranges can be compared down the page. */
    function scale(values, room) {
      var v = values.filter(function (x) { return x != null; }), lo = Math.min.apply(null, v.concat(0)), hi = Math.max.apply(null, v);
      var raw = (hi - lo) / room, mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10));
      var step = [1, 2, 2.5, 5, 10].map(function (k) { return k * mag; }).filter(function (k) { return k >= raw; })[0];
      lo = Math.floor(lo / step) * step; hi = Math.ceil(hi / step) * step;
      var ticks = [];
      for (var t = lo; t <= hi + step / 2; t += step) ticks.push(Math.round(t));
      return { at: function (x) { return ((x - lo) / (hi - lo) * 100).toFixed(2); }, ticks: ticks };
    }
    function track(b, sc, big) {
      var tip = b.s + ": best estimate " + cr(b.best) + ", likely " + w(b.low) + " to " + w(b.high) + ", last year " + cr(b.last) + " crore";
      return '<span class="yr-track' + (big ? " big" : "") + '" role="img" aria-label="' + esc(tip) + '" title="' + esc(tip) + '">' +
        '<i class="zero" style="left:' + sc.at(0) + '%"></i>' +
        (b.low == null ? "" : '<i class="range" style="left:' + sc.at(b.low) + "%;width:" + (sc.at(b.high) - sc.at(b.low)).toFixed(2) + '%"></i>') +
        '<i class="was" style="left:' + sc.at(b.last) + '%"></i><i class="dot" style="left:' + sc.at(b.best) + '%"></i></span>';
    }
    function axis(sc) {
      return '<span class="yr-axis" aria-hidden="true">' + sc.ticks.map(function (t) { return '<i style="left:' + sc.at(t) + '%">' + cr(t) + "</i>"; }).join("") + "</span>";
    }
    var LEGEND = '<span class="yr-key"><i class="dot"></i>Best estimate</span><span class="yr-key"><i class="range"></i>Likely range</span><span class="yr-key"><i class="was"></i>Last year</span>';

    /* ------------------------------------------------------------ all banks */
    function list() {
      var how = SORTS.filter(function (x) { return x[0] === state.sort; })[0], T = d.test;
      var rows = d.banks.slice().sort(function (a, b) {
        var x = a[how[0]], y = b[how[0]];
        if (how[0] === "s") return x.localeCompare(y);
        if (x == null || y == null) return x == null ? (y == null ? 0 : 1) : -1;
        return (x - y) * how[2];
      });
      var sum = function (k) { return d.banks.reduce(function (s, b) { return s + b[k]; }, 0); };
      var up = d.banks.filter(function (b) { return b.best > b.last; }).length;
      var sc = scale([].concat.apply([], d.banks.map(function (b) { return [b.low, b.high, b.last, b.best]; })), 6);
      var top = Math.max(T.best.typical, T.line.typical, T.last.typical, T.straight.typical);
      var test = function (name, k) {
        return "<tr" + (k === "best" ? ' class="used"' : "") + "><td>" + name + '</td><td class="yr-bar"><i style="width:' + (T[k].typical / top * 100).toFixed(1) + '%"></i></td><td>' +
          T[k].typical.toFixed(1) + "%</td><td>" + T[k].miss.toFixed(1) + "%</td><td>" + T[k].in25.toFixed(0) + "%</td></tr>"; };
      el.innerHTML = '<div class="yr"><div class="yr-lead"><h3>Net profit for FY ' + esc(d.fy) + ": Rs " + cr(sum("best")) + " crore across " + d.banks.length + " banks</h3>" +
        "<p>That is " + Math.abs(growth(sum("best"), sum("last"))).toFixed(1) + "% " + (sum("best") >= sum("last") ? "more" : "less") + " than last year. " + up + " banks are projected to earn more and " + (d.banks.length - up) + " to earn less. " +
          "It starts from the Q" + d.q + " reports and NRB's figures to " + esc(monthName(d.month)) + ".</p></div>" +
        '<div class="yr-tools"><div class="yr-legend">' + LEGEND + '</div><label>Sort by <select class="dsx-select" id="yr-sort">' +
          SORTS.map(function (x) { return '<option value="' + x[0] + '"' + (x[0] === state.sort ? " selected" : "") + ">" + x[1] + "</option>"; }).join("") + "</select></label></div>" +
        '<div class="yr-list" id="nrb-year-table" role="table" aria-label="Projected net profit by bank">' +
          '<div class="yr-row head" role="row"><span role="columnheader">Bank</span><span role="columnheader" class="yr-scale"><b>Net profit, Rs crore</b>' + axis(sc) + "</span>" +
          ["Best estimate", "Growth", "EPS, Rs", "P/E", "Loans, 1 year", "Past miss"].map(function (h) { return '<span role="columnheader" class="n">' + h + "</span>"; }).join("") + "</div>" +
        rows.map(function (b) {
          var cell = function (label, v, cls) { return '<span role="cell" class="n ' + (cls || "") + '" data-label="' + label + '">' + v + "</span>"; };
          return '<div class="yr-row" role="row"><span role="cell" class="who"><button type="button" class="nrb-pick" data-bank="' + esc(b.s) + '">' + esc(b.s) + "</button><small>" + esc(b.name || "") + "</small></span>" +
            '<span role="cell" class="yr-scale">' + track(b, sc) + "</span>" + cell("Best estimate", cr(b.best), "best") + cell("Growth", grow(b.best, b.last), "grow") +
            cell("EPS, Rs", n2(b.eps)) + cell("P/E", b.pe == null ? "—" : b.pe.toFixed(1)) + cell("Loans, 1 year", plain(pct(b.loan, true))) + cell("Past miss", miss(b.past)) + "</div>";
        }).join("") + "</div>" +
        '<p class="yr-foot">Open a bank to see its full profit and loss. The likely range comes from how far past projections were off: ranges made this way held the actual profit in ' + d.held[0] + " of " + d.held[1] +
          " past cases. Past miss is the bank's own middle miss over the last three years." + (d.price_as_of ? " P/E uses the " + esc(d.price_as_of) + " close." : "") + " This is a calculation, not the banks' guidance.</p>" +
        '<section class="yr-block"><h4>How close this has been</h4><p>The last three years, each projected from the same point of the year with only what was out then.</p>' +
          '<div class="yr-scroll"><table class="yr-table yr-test"><thead><tr><th>Year\'s profit taken from</th><th class="yr-bar"></th><th>Typical miss</th><th>Average miss</th><th>Within 25%</th></tr></thead><tbody>' +
          test("Best estimate, used here", "best") + test("Line by line only", "line") + test("Last year's profit unchanged", "last") + test("Booked months carried on", "straight") + "</tbody></table></div>" +
          '<p class="yr-foot">' + T.best.n + " bank-years. Typical miss is the middle one; average miss adds all misses up against all profits, so big banks count more. " +
          "The best estimate is partly last year\'s profit because, this early in the year, that alone is hard to beat.</p></section></div>";
      el.querySelector("#yr-sort").addEventListener("change", function () { state.sort = this.value; list(); el.querySelector("#yr-sort").focus(); });
      [].forEach.call(el.querySelectorAll(".yr-list .yr-row:not(.head)"), function (row) {     // the whole row opens the bank
        row.addEventListener("click", function () { one(row.querySelector(".nrb-pick").dataset.bank); });
      });
    }

    /* ------------------------------------------------- last year to this year */
    function bridge(b) {
      var L = {}; b.lines.forEach(function (r) { L[r.key] = r; });
      var ch = function (k) { return L[k].total - L[k].last; };
      var steps = [["Net interest income", ch("nii")], ["Fees, trading and other income", ch("fee_in") - ch("fee_out") + ch("trading") + ch("other_in")],
        ["Running costs", -(ch("staff") + ch("office") + ch("depreciation"))], ["Loan-loss provisions", -ch("provision")],
        ["Non-operating items", ch("nonop_in") - ch("nonop_out")], ["Income tax", -ch("tax")]];
      var rows = [{ name: "Net profit " + d.last_fy, from: 0, to: b.last, total: true }], at = b.last;
      steps.forEach(function (x) { rows.push({ name: x[0], from: at, to: at + x[1], v: x[1] }); at += x[1]; });
      rows.push({ name: "Line by line", from: 0, to: b.line, total: true });
      if (b.weight < 1) rows.push({ name: "Held back towards last year", from: b.line, to: b.best, v: b.best - b.line });
      rows.push({ name: "Best estimate " + d.fy, from: 0, to: b.best, total: true, best: true });
      var sc = scale([].concat.apply([], rows.map(function (r) { return [r.from, r.to]; })), 5);
      return '<div class="yr-bridge">' + rows.map(function (r) {
        var a = Math.min(r.from, r.to), z = Math.max(r.from, r.to), cls = r.best ? "best" : r.total ? "sum" : r.v >= 0 ? "up" : "down";
        return '<div class="step ' + (r.total ? "total" : "") + '"><span>' + esc(r.name) + '</span><span class="lane"><i class="zero" style="left:' + sc.at(0) + '%"></i><i class="' + cls + '" style="left:' + sc.at(a) + "%;width:" +
          Math.max(sc.at(z) - sc.at(a), 0.3).toFixed(2) + '%"></i></span><b>' + (r.total ? cr(r.to) : signed(r.v)) + "</b></div>"; }).join("") + "</div>";
    }

    /* -------------------------------------------------------------- one bank */
    function one(sym) {
      var b = d.banks.filter(function (x) { return x.s === sym; })[0], D = b.drivers;
      var sc = scale([b.low, b.high, b.last, b.best, b.line, b.booked], 5);
      var body = b.lines.map(function (r) {
        var kind = r.kind === "total" ? "total" : "line", name = r.key === "profit" ? "Net profit, line by line" : r.name;
        return '<tr class="' + kind + '"><td><button type="button" class="yr-open" aria-expanded="false">' + esc(name) + "</button></td><td>" + cr(r.booked, 1) + "</td><td>" + cr(r.rest, 1) + '</td><td class="fc">' + cr(r.total, 1) + "</td><td>" + cr(r.last, 1) +
          "</td><td>" + (r.last > 0 && r.total >= 0 ? plain(pct(growth(r.total, r.last), true)) : "—") + '</td></tr><tr class="work" hidden><td colspan="6">' + r.months + " months booked, against " + cr(r.same, 1) +
          " in the same months last year. Projected as " + esc(r.why) + ".</td></tr>"; }).join("") +
        '<tr class="total best"><td>Net profit, best estimate</td><td>' + cr(b.booked, 1) + "</td><td>" + cr(b.best - b.booked, 1) + '</td><td class="fc">' + cr(b.best, 1) + "</td><td>" + cr(b.last, 1) + "</td><td>" + (b.last > 0 ? plain(grow(b.best, b.last)) : "—") + "</td></tr>";
      var drv = function (name, a, now, next, note) { return "<tr><td>" + name + "</td><td>" + a + "</td><td>" + now + "</td><td><b>" + next + '</b></td><td class="l">' + note + "</td></tr>"; };
      var vol = function (name, v) { return drv(name + ", Rs crore", cr(v.booked), cr(v.now), cr(v.rest), (v.yoy ? plain(pct((v.yoy - 1) * 100, true)) + " in a year; " : "") + "grown " + (v.growth * 100).toFixed(2) + "% a month"); };
      var peak = Math.max.apply(null, b.track.map(function (t) { return Math.max(Math.abs(t.actual), Math.abs(t.best)); }).concat(1));
      var bar = function (v, cls) { return '<span class="lane"><i class="' + cls + (v < 0 ? " neg" : "") + '" style="width:' + (Math.abs(v) / peak * 100).toFixed(1) + '%"></i></span><b>' + cr(v) + "</b>"; };
      el.innerHTML = '<div class="yr"><div class="nrb-stmt-bar"><button type="button" class="dsx-select" id="nrb-yback">← All banks</button><label>Bank <select class="dsx-select" id="nrb-ybank">' +
          d.banks.map(function (x) { return x.s; }).sort().map(function (c) { return "<option" + (c === sym ? " selected" : "") + ">" + esc(c) + "</option>"; }).join("") +
        '</select></label><button type="button" class="dsx-select" id="nrb-yprint">Print or save as PDF</button><a href="/stock/' + encodeURIComponent(sym) + '/">Open Stock 360</a></div>' +
        '<div id="nrb-ydoc"><div class="yr-hero"><div class="yr-lead"><h3>' + esc(b.name || sym) + "</h3><p>Projected net profit, FY " + esc(d.fy) + '</p><p class="yr-big">Rs ' + cr(b.best) + " crore</p><p>Likely between " + w(b.low) + " and " + w(b.high) + ". Last year it " + (b.last < 0 ? "lost " : "earned ") + cr(Math.abs(b.last)) + ".</p></div>" +
          '<dl class="yr-facts"><div><dt>Growth</dt><dd>' + grow(b.best, b.last) + "</dd></div><div><dt>EPS</dt><dd>Rs " + n2(b.eps) + "<small>last year " + n2(b.eps_last) + "</small></dd></div><div><dt>P/E</dt><dd>" + (b.pe == null ? "—" : b.pe.toFixed(1)) + "<small>" + (b.price ? "at Rs " + b.price.toLocaleString("en-IN") : "no price") +
          "</small></dd></div><div><dt>Booked by Q" + d.q + "</dt><dd>" + cr(b.booked) + "<small>" + (b.best > 0 ? (b.booked / b.best * 100).toFixed(0) + "% of the estimate" : "Rs crore") + "</small></dd></div></dl>" +
          '<div class="yr-herotrack nrb-noprint">' + track(b, sc, true) + axis(sc) + '<div class="yr-legend">' + LEGEND + "</div></div></div>" +
        '<section class="yr-block nrb-noprint"><h4>What moves profit from last year to this year</h4><p>Rs crore. Each bar starts where the one above it ends.</p>' + bridge(b) + "</section>" +
        '<section class="yr-block"><div class="yr-head"><h4>Projected profit and loss, Rs crore</h4><button type="button" class="dsx-select nrb-noprint" id="yr-work" aria-pressed="false">Show all workings</button></div>' +
          '<div class="yr-scroll"><table class="yr-table yr-pl"><thead><tr><th>Line</th><th>Booked</th><th>Rest of year</th><th class="fc">Projected ' + esc(d.fy) + "</th><th>" + esc(d.last_fy) + "</th><th>Change</th></tr></thead><tbody>" + body + "</tbody></table></div>" +
          '<p class="yr-foot"><span class="nrb-noprint">Open a line to see how it is projected. </span>Costs and provisions are positive amounts and are taken away. ' + (b.weight < 1 ? "Best estimate = " + (b.weight * 100).toFixed(0) + "% line by line + " + ((1 - b.weight) * 100).toFixed(0) + "% last year's profit." : "Last year was a loss, so the best estimate is the line-by-line figure.") +
            (b.pref ? " EPS is after a preference dividend of Rs " + cr(b.pref, 1) + " crore a year." : "") +
            (b.issued ? " EPS uses the " + cr(b.shares, 2) + " crore shares listed now, as new shares were listed after the Q" + d.q + " report." : "") + "</p></section>" +
        '<div class="yr-pair"><section class="yr-block"><h4>Rates and growth behind it</h4><div class="yr-scroll"><table class="yr-table yr-drv"><thead><tr><th></th><th>Booked months</th><th>Newest</th><th>Rest of year</th><th class="l">Note</th></tr></thead><tbody>' +
          drv("Spread", pc(D.spread_avg), pc(D.spread), pc(D.spread), D.spread_at ? esc(monthName(D.spread_at)) : "not published") + drv("Base rate", pc(D.base_avg), pc(D.base), pc(D.base), D.base_at ? esc(monthName(D.base_at)) : "not published") +
          (D["yield"] == null ? "" : drv("Income earned on loans", "—", pc(D["yield"]), pc(D.yield_next), "all interest income ÷ loans") + drv("Cost of deposits", "—", pc(D.cost), pc(D.cost_next), "all interest expense ÷ deposits")) +
          vol("Loans", D.loans) + vol("Deposits", D.deposits) + "</tbody></table></div></section>" +
        '<section class="yr-block"><h4>The same projection in past years</h4>' + (b.track.length ? '<div class="yr-past">' + b.track.map(function (t) {
            return '<div class="yr-year"><strong>' + esc(t.fy) + "</strong><small>off by " + (Math.abs(t.miss) > 200 ? "over 200%" : (t.miss > 0 ? "+" : "-") + Math.abs(t.miss).toFixed(1) + "%") + '</small><span>Projected</span>' + bar(t.best, "best") + "<span>Actual</span>" + bar(t.actual, "sum") + "</div>"; }).join("") + "</div>"
            : "<p>No past year can be tested for this bank.</p>") + "</section></div></div></div>";

      function openLine(btn, on) { btn.setAttribute("aria-expanded", on); btn.closest("tr").nextElementSibling.hidden = !on; }
      var lines = [].slice.call(el.querySelectorAll(".yr-open")), all = el.querySelector("#yr-work");
      function showAll(on) { state.workings = on; all.setAttribute("aria-pressed", on); all.textContent = on ? "Hide workings" : "Show all workings"; lines.forEach(function (x) { openLine(x, on); }); }
      lines.forEach(function (x) { x.addEventListener("click", function () { openLine(x, x.getAttribute("aria-expanded") !== "true"); }); });
      all.addEventListener("click", function () { showAll(!state.workings); });
      if (state.workings) showAll(true);
      el.querySelector("#nrb-yback").addEventListener("click", function () { list(); var x = el.querySelector('.nrb-pick[data-bank="' + sym + '"]'); if (x) x.focus(); });
      el.querySelector("#nrb-ybank").addEventListener("change", function () { one(this.value); });
      el.querySelector("#nrb-yprint").addEventListener("click", function () {   // the browser's own "Save as PDF", workings included
        var win = window.open("", "_blank"), doc = el.querySelector("#nrb-ydoc").cloneNode(true);
        if (!win) return;
        [].forEach.call(doc.querySelectorAll(".nrb-noprint"), function (x) { x.remove(); });
        [].forEach.call(doc.querySelectorAll("[hidden]"), function (x) { x.hidden = false; });
        [].forEach.call(doc.querySelectorAll(".yr-open"), function (x) { x.replaceWith(x.textContent); });
        win.document.write('<!doctype html><title>' + esc(sym) + " projected P&L FY " + esc(d.fy).replace("/", "-") + '</title><style>@page{size:A4;margin:11mm}body{font:9.5px Arial,sans-serif;color:#111}h3{font-size:16px;margin:0}h4{font-size:12px;margin:12px 0 4px}p{margin:3px 0;color:#444}.yr-big{font-size:19px;font-weight:700;color:#111}.yr-hero{display:flex;justify-content:space-between;gap:20px}.yr-facts{display:flex;gap:18px;margin:0}dt{color:#555}dd{margin:2px 0;font-size:13px;font-weight:700}small{display:block;font-size:9px;font-weight:400;color:#555}' +
          'table{width:100%;border-collapse:collapse}th,td{padding:2.5px 5px;border-bottom:1px solid #ddd;text-align:right}th:first-child,td:first-child,.l{text-align:left}.total td{font-weight:700;background:#f1f4f8}.work td{color:#555;font-size:8.5px;border-bottom-color:#eee}tr{break-inside:avoid}.yr-year{display:grid;grid-template-columns:70px 1fr 70px 60px 60px 60px;gap:4px;padding:2px 0}.lane{display:none}section{break-inside:avoid-page}</style>' + doc.innerHTML);
        win.document.close(); win.focus(); win.print();
      });
      el.querySelector("#nrb-yback").focus({ preventScroll: true });
      var y = el.getBoundingClientRect().top;
      if (y < 0) window.scrollBy(0, y - 110);          // opened from far down the list
    }
    list();
  }

  window.NrbMonthly = { card: card, ranking: ranking, forecastTest: forecastTest, fullYear: fullYear };

  document.addEventListener("DOMContentLoaded", function () {
    var c = document.getElementById("nrbCard");
    if (c) card(c, c.getAttribute("data-symbol"));
    var panel = document.getElementById("panel-nrb"), tab = document.querySelector(".dsx-tab[data-tab='nrb']");
    if (panel) {
      var host = document.getElementById("nrb-rank-host");
      if (panel.classList.contains("active")) ranking(host);
      if (tab) tab.addEventListener("click", function () { ranking(host); });
      var subs = [["nrb-st-rank", host], ["nrb-st-test", document.getElementById("nrb-test-host")],
                  ["nrb-st-year", document.getElementById("nrb-year-host")]];
      subs.forEach(function (x) {
        document.getElementById(x[0]).addEventListener("click", function () {
          subs.forEach(function (y) {
            document.getElementById(y[0]).setAttribute("aria-selected", y === x);
            y[1].hidden = y !== x;
          });
          if (x[0] === "nrb-st-test") forecastTest(x[1]);
          if (x[0] === "nrb-st-year") fullYear(x[1]);
        });
      });
    }
  });
})();
