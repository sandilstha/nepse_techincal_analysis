/* Statistics desk (/statistics/): screener, single stock/index detail, correlation, SOP
 * and the Forecast tab (quant-forecast.js)
 * (the SOP text is in templates/core_analysis/includes/_quant_sop.html).
 * All figures come from services/quant_stats.py; this file only displays them.
 * The view, period and symbol live in the URL, so a page can be bookmarked or shared. */
(function () {
  "use strict";
  var root = document.getElementById("quantDesk");
  if (!root) return;
  var $ = function (id) { return document.getElementById(id); };
  var VIEWS = ["screen", "profile", "corr", "forecast", "guide"], PERIODS = { "1Y": "1 year", "2Y": "2 years", "3Y": "3 years", "ALL": "all history" };
  var SECTORS = ["BANKING SUBINDEX", "DEVELOPMENT BANK INDEX", "FINANCE INDEX", "HYDROPOWER INDEX", "LIFE INSURANCE", "NON LIFE INSURANCE",
    "MICROFINANCE INDEX", "MANUFACTURING AND PROCESSING", "HOTELS AND TOURISM INDEX", "INVESTMENT INDEX", "OTHERS INDEX", "TRADING INDEX"];
  var FREQ = { D: "Daily", W: "Weekly", M: "Monthly (EN)", B: "Monthly (BS)" }, FK = ["D", "W", "M", "B"];
  var MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function num(v, d) { return v == null ? "–" : Number(v).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d }); }
  function pct(v, d) { return v == null ? "–" : num(v, d == null ? 1 : d) + "%"; }
  function chg(v, d) { return v == null ? "–" : "<span class='" + (v > 0 ? "up" : v < 0 ? "dn" : "") + "'>" + (v > 0 ? "+" : "") + pct(v, d) + "</span>"; }
  function msg(text) { return "<div class='qd-msg'>" + esc(text) + "</div>"; }
  function css(name) { return getComputedStyle(root).getPropertyValue(name).trim(); }

  // ── State ──────────────────────────────────────────────────────────────
  var q = new URLSearchParams(location.search);
  var st = {
    view: VIEWS.indexOf(q.get("view")) >= 0 ? q.get("view") : "screen",
    period: PERIODS[q.get("period")] ? q.get("period") : "1Y",
    symbol: (q.get("symbol") || "NEPSE INDEX").toUpperCase(),
    corr: q.get("symbols") ? q.get("symbols").toUpperCase().split(",").filter(Boolean).slice(0, 15) : SECTORS.slice(),
    freq: FREQ[q.get("freq")] ? q.get("freq") : "D",
    cols: ["price", "risk", "market", "beta", "stats"].indexOf(q.get("cols")) >= 0 ? q.get("cols") : "price", sort: "ret", desc: true
  };
  function saveUrl() {
    var p = new URLSearchParams({ view: st.view, period: st.period });
    if (st.view === "screen" && st.cols !== "price") p.set("cols", st.cols);
    if (st.view === "screen" && st.cols === "stats") p.set("freq", st.freq);
    if (st.view === "profile") p.set("symbol", st.symbol);
    if (st.view === "corr") p.set("symbols", st.corr.join(","));
    history.replaceState(null, "", "?" + p);
  }

  var latest = {};   // newest request per view: a slow old reply never overwrites a newer one
  function load(view, url, done, fail) {
    var id = latest[view] = (latest[view] || 0) + 1;
    fetch(url).then(function (r) { return r.json(); }).then(function (d) {
      if (id !== latest[view]) return;
      if (d.ok) done(d); else fail(d.error || "Unable to load this view.");
    }).catch(function () { if (id === latest[view]) fail("Unable to load. Check the connection and try again."); });
  }

  // ── Screener ───────────────────────────────────────────────────────────
  // key: [header, meaning, kind (chg = signed %, pct, num), digits]
  var C = {
    close: ["Close", "Latest closing price", "num", 2], ret: ["Return", "Price change over the chosen period", "chg", 1],
    cagr: ["Per year", "Period return as a yearly rate", "chg", 1],
    "trail.1D": ["1D", "Since the previous session", "chg", 1], "trail.1W": ["1W", "1 week", "chg", 1], "trail.1M": ["1M", "1 month", "chg", 1],
    "trail.3M": ["3M", "3 months", "chg", 1], "trail.6M": ["6M", "6 months", "chg", 1], "trail.YTD": ["YTD", "Since 31 December (AD)", "chg", 1],
    "trail.1Y": ["1Y", "1 year", "chg", 1], "trail.3Y": ["3Y", "3 years", "chg", 1],
    pos52: ["52w position", "0% = at the 52-week low close, 100% = at the high", "pct", 0],
    vol: ["Volatility", "Yearly volatility of daily returns", "pct", 1], mdd: ["Max drawdown", "Deepest fall from a peak in the period", "chg", 1],
    dd_now: ["Drawdown now", "Below the period's highest close", "chg", 1], var95: ["VaR 95%", "On 1 day in 20 the loss was this much or worse", "chg", 2],
    cvar95: ["CVaR 95%", "Average loss on those worst days", "chg", 2], sharpe: ["Sharpe", "Return above the Treasury bill rate per unit of risk", "num", 2],
    sortino: ["Sortino", "Like Sharpe, counting only downside risk", "num", 2], calmar: ["Calmar", "Yearly return divided by max drawdown", "num", 2],
    skew: ["Skew", "Above 0: the biggest moves were mostly up", "num", 2], pos_days: ["Up days", "Share of sessions that closed higher", "pct", 0],
    beta: ["Beta", "Move for each 1% move in NEPSE", "num", 2], corr: ["Correlation", "With NEPSE, from -1 to 1", "num", 2],
    alpha: ["Alpha", "Yearly return beyond what beta explains", "chg", 1], te: ["Tracking error", "How far returns stray from NEPSE", "pct", 1],
    ir: ["Info ratio", "Return above NEPSE per unit of tracking error", "num", 2], up_cap: ["Up capture", "Share of NEPSE's average rise captured", "pct", 0],
    down_cap: ["Down capture", "Share of NEPSE's average fall suffered; lower is better", "pct", 0], traded: ["Days traded", "Share of sessions with a trade", "pct", 0],
    // "s." = statistics at the chosen interval; "f.D.", "f.W." … = a fixed interval
    "s.mean": ["Mean", "Average return per interval", "chg", 3], "s.sd": ["Std dev", "Typical distance of a return from the mean", "pct", 3],
    "s.var": ["Variance", "Standard deviation squared, as a decimal", "num", 6], "s.cv": ["CV", "Standard deviation divided by mean: risk taken per unit of average return", "num", 2],
    "s.skew": ["Skew", "Above 0: the biggest moves were mostly up", "num", 2], "s.kurt": ["Kurtosis", "Excess kurtosis. Above 0: more extreme moves than a normal curve", "num", 2],
    "s.down": ["Downside", "Like standard deviation, counting only negative returns", "pct", 3],
    "s.var95": ["VaR 95%", "1 interval in 20 was this bad or worse", "chg", 2], "s.var99": ["VaR 99%", "1 interval in 100 was this bad or worse; needs 100 returns", "chg", 2],
    "s.n": ["N", "Number of returns used", "num", 0]
  };
  FK.forEach(function (k) {
    var n = FREQ[k];
    C["f." + k + ".beta"] = [n, "Beta from " + n.toLowerCase().replace("(en)", "(EN)").replace("(bs)", "(BS)") + " returns", "num", 2];
    C["f." + k + ".r2"] = [n, "Share of its moves that NEPSE explains, " + n, "pct", 0];
    C["f." + k + ".se"] = [n, "Standard error of beta: the true value is likely within 2 of these either side", "num", 2];
  });
  var SETS = {
    price: ["close", "ret", "cagr", "trail.1D", "trail.1W", "trail.1M", "trail.3M", "trail.6M", "trail.YTD", "trail.1Y", "trail.3Y", "pos52"],
    risk: ["ret", "vol", "mdd", "dd_now", "var95", "cvar95", "sharpe", "sortino", "calmar", "skew", "pos_days", "traded"],
    market: ["ret", "beta", "corr", "alpha", "te", "ir", "up_cap", "down_cap", "traded"],
    beta: ["beta", "se", "r2"].reduce(function (a, m) { return a.concat(FK.map(function (k) { return "f." + k + "." + m; })); }, []).concat("traded"),
    stats: ["s.mean", "s.sd", "s.var", "s.cv", "s.skew", "s.kurt", "s.down", "s.var95", "s.var99", "mdd", "s.n"]
  };
  var HEADS = {        // group headings over the columns: [text, columns covered]
    beta: [["Beta", 4], ["± Standard error", 4], ["R² (explained by NEPSE)", 4], ["", 1]],
    stats: [["Central & dispersion", 4], ["Shape", 2], ["Downside & tail risk", 4], ["", 1]]
  };
  var FIRST = { beta: "f.W.beta", stats: "s.sd" };       // opening sort
  var NEED = { D: 60, W: 26, M: 18, B: 18 };
  var screenData = null;
  function val(r, k) {
    if (k.slice(0, 6) === "trail.") return r.trail[k.slice(6)];
    if (k.slice(0, 2) === "s.") return r.f[st.freq][k.slice(2)];
    if (k.slice(0, 2) === "f.") return r.f[k.charAt(2)][k.slice(4)];
    return r[k];
  }
  function cell(r, k) { var c = C[k], v = val(r, k); return c[2] === "chg" ? chg(v, c[3]) : c[2] === "pct" ? pct(v, c[3]) : num(v, c[3]); }

  function rows() {
    var find = $("qdFind").value.trim().toLowerCase(), sec = $("qdSector").value, full = $("qdFull").checked;
    var out = screenData.rows.filter(function (r) {
      if (sec === "shares" ? r.kind !== "stock" : sec !== "all" && r.sector !== sec) return false;
      if (full && r.short) return false;
      return !find || r.symbol.toLowerCase().indexOf(find) >= 0 || (r.name || "").toLowerCase().indexOf(find) >= 0;
    });
    var k = st.sort, s = st.desc ? -1 : 1;
    return out.sort(function (a, b) {
      if (k === "symbol" || k === "sector") return s * String(a[k]).localeCompare(String(b[k])) || a.symbol.localeCompare(b.symbol);
      var x = val(a, k), y = val(b, k);
      if (x == null || y == null) return (x == null) - (y == null);       // blanks always last
      return s * (x - y);
    });
  }
  function drawScreen() {
    if (!screenData) return;
    var cols = SETS[st.cols], list = rows();
    var th = function (k, label, tip, left) {
      var on = st.sort === k;
      return "<th scope='col' class='" + (left ? "l " : "") + (on ? "sorted" : "") + "' aria-sort='" + (on ? (st.desc ? "descending" : "ascending") : "none") +
        "'><button type='button' data-sort='" + k + "' title='" + esc(tip) + "'>" + esc(label) + (on ? (st.desc ? " ↓" : " ↑") : "") + "</button></th>";
    };
    var heads = HEADS[st.cols];
    $("qdTable").tHead.innerHTML = (heads ? "<tr class='qd-grp'><th></th><th class='qd-nm'></th><th></th>" + heads.map(function (h) { return "<th scope='colgroup' colspan='" + h[1] + "'>" + esc(h[0]) + "</th>"; }).join("") + "</tr>" : "") +
      "<tr>" + th("symbol", "Symbol", "Sort by symbol", 1) + "<th scope='col' class='l qd-nm'>Name</th>" +
      th("sector", "Group", "Sort by group", 1) + cols.map(function (k) { return th(k, C[k][0], C[k][1]); }).join("") + "</tr>";
    $("qdTable").tBodies[0].innerHTML = list.map(function (r) {
      var tag = r.short ? "<span class='qd-tag' title='Price history starts " + esc(r.start) + ", after the period began'>short</span>" : "";
      if (r.breaks) tag += "<span class='qd-tag' title='Has a one-day move beyond the 15% limit; it is left out of the risk figures'>check</span>";
      return "<tr><td><button type='button' class='qd-sym' data-sym='" + esc(r.symbol) + "'>" + esc(r.symbol) + "</button>" + tag + "</td><td class='l qd-nm' title='" +
        esc(r.name) + "'>" + esc(r.name) + "</td><td class='l'>" + esc(r.sector) + "</td>" +
        cols.map(function (k) { return "<td>" + cell(r, k) + "</td>"; }).join("") + "</tr>";
    }).join("") || "<tr><td colspan='" + (cols.length + 3) + "'>" + msg("Nothing matches these filters.") + "</td></tr>";
    $("qdFreq").hidden = st.cols !== "stats";
    root.querySelectorAll("#qdFreq button").forEach(function (b) { b.classList.toggle("on", b.dataset.f === st.freq); b.setAttribute("aria-pressed", b.dataset.f === st.freq); });
    var tip = st.cols === "beta" ? "Beta = average move for each 1% move in NEPSE, measured on daily, weekly and monthly returns. Monthly beta needs 18 full months, so choose 2 years or more; 3 years is best."
      : st.cols === "stats" ? FREQ[st.freq] + " returns. Every figure is per " + { D: "day", W: "week", M: "month", B: "Nepali month" }[st.freq] + ", not per year; Max drawdown always uses daily closes. At least " + NEED[st.freq] + " returns are needed." : "";
    if (tip && st.period === "1Y" && (st.freq === "M" || st.freq === "B") && st.cols === "stats") tip += " One year is too short for monthly figures: choose 2 years or more.";
    $("qdColNote").textContent = tip; $("qdColNote").hidden = !tip;
    $("qdCount").textContent = list.length + " of " + screenData.rows.length;
    root.querySelectorAll("#qdCols button").forEach(function (b) { b.classList.toggle("on", b.dataset.c === st.cols); b.setAttribute("aria-pressed", b.dataset.c === st.cols); });
  }
  function loadScreen() {
    if (screenData && screenData.period === st.period) return drawScreen();
    $("qdTable").tHead.innerHTML = "";
    $("qdTable").tBodies[0].innerHTML = "<tr><td>" + msg("Calculating…") + "</td></tr>";
    load("screen", root.dataset.screen + "?period=" + st.period, function (d) {
      screenData = d;
      var secs = {}; d.rows.forEach(function (r) { secs[r.sector] = 1; });
      var cur = $("qdSector").value || "shares";
      $("qdSector").innerHTML = "<option value='shares'>All shares</option><option value='all'>Everything</option>" +
        Object.keys(secs).sort().map(function (s) { return "<option value='" + esc(s) + "'>" + esc(s === "Index" ? "Indices" : s) + "</option>"; }).join("");
      $("qdSector").value = cur;
      $("qdScreenNote").textContent = "As of " + d.as_of + ". Prices are adjusted for bonus and rights; cash dividends are not included. Stock history starts " + d.floor +
        ". “short” means less history than the chosen period, so those figures are not comparable with the rest. Click a symbol for detail.";
      drawScreen();
    }, function (e) { $("qdTable").tBodies[0].innerHTML = "<tr><td>" + msg(e) + "</td></tr>"; });
  }
  function csv() {
    if (!screenData) return;
    var keys = SETS.price.concat(SETS.risk, SETS.market, SETS.beta, SETS.stats).filter(function (k, i, a) { return a.indexOf(k) === i; });
    var quote = function (v) { v = v == null ? "" : String(v); return /[",\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; };
    var lines = [["Symbol", "Name", "Group", "From", "To"].concat(keys.map(function (k) {
      var pre = k.slice(0, 2) === "f." ? { beta: "Beta ", se: "Beta std error ", r2: "R2 " }[k.slice(4)] : "", post = k.slice(0, 2) === "s." ? " " + FREQ[st.freq] : "";
      return pre + C[k][0] + post + (C[k][2] === "num" ? "" : " (%)");
    })).join(",")];
    rows().forEach(function (r) {
      lines.push([r.symbol, r.name, r.sector, r.start, r.end].concat(keys.map(function (k) { return val(r, k); })).map(quote).join(","));
    });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob(["\ufeff" + lines.join("\r\n")], { type: "text/csv;charset=utf-8" }));
    a.download = "nepse_statistics_" + st.period + "_" + screenData.as_of + ".csv";
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
  }

  // ── Detail ─────────────────────────────────────────────────────────────
  var charts = [], profileData = null;
  function chart(id, opts, list) {
    var el = $(id);
    if (!el || typeof ApexCharts === "undefined") return;
    var dark = document.documentElement.getAttribute("data-theme") !== "light";
    opts.chart = Object.assign({ background: "transparent", toolbar: { show: false }, zoom: { enabled: false }, animations: { enabled: false }, fontFamily: "Manrope, sans-serif", foreColor: css("--ink-2") }, opts.chart);
    opts.theme = { mode: dark ? "dark" : "light" };
    opts.grid = { borderColor: css("--line"), strokeDashArray: 0, padding: { left: 8, right: 8 } };
    opts.dataLabels = { enabled: false };
    opts.legend = { show: false };
    var c = new ApexCharts(el, opts);
    c.render(); (list || charts).push(c);
  }
  function clearCharts() { charts.forEach(function (c) { c.destroy(); }); charts = []; }
  function timeAxis() { return { type: "datetime", tooltip: { enabled: false }, axisBorder: { show: false }, axisTicks: { show: false }, labels: { datetimeUTC: true } }; }
  function pts(d, v) { return d.map(function (x, i) { return [Date.parse(x), v[i]]; }); }
  function drawCharts() {
    clearCharts();
    var d = profileData;
    if (!d || !d.series) return;
    var S = css("--q-s"), B = css("--q-b"), s = d.series;
    var fmt = function (digits, suffix) { return { formatter: function (v) { return v == null ? "" : num(v, digits) + (suffix || ""); } }; };
    chart("qdcPrice", {
      chart: { type: "line", height: 280 }, colors: [S, B], stroke: { width: 2, curve: "straight" }, xaxis: timeAxis(),
      series: [{ name: d.symbol, data: pts(s.dates, s.price) }].concat(s.bench ? [{ name: "NEPSE", data: pts(s.dates, s.bench) }] : []),
      yaxis: { labels: fmt(0) }, tooltip: { shared: true, x: { format: "dd MMM yyyy" }, y: fmt(1) }
    });
    chart("qdcDd", {
      chart: { type: "area", height: 220 }, colors: [S], stroke: { width: 2, curve: "straight" }, fill: { type: "solid", opacity: 0.16 }, xaxis: timeAxis(),
      series: [{ name: "Below peak", data: pts(s.dates, s.dd) }], yaxis: { max: 0, labels: fmt(0, "%") }, tooltip: { x: { format: "dd MMM yyyy" }, y: fmt(1, "%") }
    });
    if (s.vol.length) chart("qdcVol", {
      chart: { type: "line", height: 220 }, colors: [S], stroke: { width: 2, curve: "straight" }, xaxis: timeAxis(),
      series: [{ name: "Volatility", data: pts(s.vol_dates, s.vol) }], yaxis: { min: 0, labels: fmt(0, "%") }, tooltip: { x: { format: "dd MMM yyyy" }, y: fmt(1, "%") }
    });
    var h = d.hist, a = 0, z = h.length - 1;
    while (a < z && !h[a].n) a++;
    while (z > a && !h[z].n) z--;
    h = h.slice(a, z + 1);
    var band = function (b) { return b.from <= -8 ? "-7.5% or worse" : b.to >= 8 ? "+7.5% or better" : num(b.from, 1) + "% to " + num(b.to, 1) + "%"; };
    chart("qdcHist", {
      chart: { type: "bar", height: 220 }, colors: [S], plotOptions: { bar: { columnWidth: "86%", borderRadius: 2, borderRadiusApplication: "end" } },
      series: [{ name: "Days", data: h.map(function (b) { return b.n; }) }],
      xaxis: {
        categories: h.map(function (b) { return b.from; }), tickAmount: 8, axisBorder: { show: false }, axisTicks: { show: false },
        labels: { rotate: 0, hideOverlappingLabels: true, formatter: function (v) { return num(v, 1) + "%"; } }
      },
      yaxis: { labels: fmt(0) }, tooltip: { x: { formatter: function (v, o) { return band(h[o.dataPointIndex]); } }, y: fmt(0) }
    });
  }
  function reading(d) {
    var t = [], per = st.period === "ALL" ? "since " + d.start : "over " + PERIODS[st.period], b = d.bench;
    if (d.short) t.push("Price history only starts on " + d.start + ", so treat these figures with care.");
    t.push(d.symbol + " " + (d.ret >= 0 ? "gained " : "lost ") + pct(Math.abs(d.ret)) + " " + (d.short ? "since then" : per) +
      (b && b.ret != null && !d.short ? ", while NEPSE " + (b.ret >= 0 ? "gained " : "lost ") + pct(Math.abs(b.ret)) : "") + ".");
    if (d.mdd != null) t.push("Its deepest fall from a peak was " + pct(Math.abs(d.mdd)) + (d.dd_now < -0.05 ? "; it is now " + pct(Math.abs(d.dd_now)) + " below its high for the period." : "; it is at its high for the period."));
    if (d.beta != null) t.push(d.r2 < 20 ? "NEPSE explains only " + pct(d.r2, 0) + " of its moves, so its beta of " + num(d.beta, 2) + " says little."
      : "When NEPSE moved 1%, it moved about " + num(d.beta, 2) + "% on average; NEPSE explains " + pct(d.r2, 0) + " of its moves.");
    if (d.var95 != null) t.push("On the worst 1 day in 20 it lost " + pct(Math.abs(d.var95)) + " or more.");
    return t.join(" ");
  }
  function heat(v, full) {
    if (v == null) return "";
    return " style='background:rgba(var(" + (v < 0 ? "--q-neg" : "--q-pos") + ")," + (Math.min(Math.abs(v) / full, 1) * 0.5).toFixed(2) + ")'";
  }
  function block(title, note, body) { return "<div class='qd-block'><h3>" + title + "</h3><p class='qd-note'>" + note + "</p>" + body + "</div>"; }
  function betaText(d) {
    var got = FK.filter(function (k) { return d.f[k].beta != null; });
    if (!got.length) return "Too little shared history with NEPSE for a beta.";
    var w = d.f.W, t = [];
    if (w.beta != null) {
      var lo = w.beta - 2 * w.se, hi = w.beta + 2 * w.se;
      t.push("Use the weekly beta, " + num(w.beta, 2) + ", as the main figure. Its likely range is " + num(lo, 2) + " to " + num(hi, 2) + ".");
      if (w.r2 < 20) t.push("NEPSE explains only " + num(w.r2, 0) + "% of its weekly moves, so beta is a weak guide here.");
      else t.push(lo > 1 ? "It moves more than the market." : hi < 1 ? "It moves less than the market." : "The range includes 1, so it is not clearly more or less sensitive than the market.");
    }
    if (d.f.D.beta != null && w.beta != null && w.beta - d.f.D.beta > 0.15) t.push("Daily beta is lower, which often happens when a stock reacts late or trades thinly.");
    if (d.f.M.beta == null) t.push("Monthly beta needs at least 18 full months: choose 2 years or more.");
    else if (d.f.M.pairs < 36) t.push("Monthly beta rests on only " + d.f.M.pairs + " months, so treat it as rough.");
    return t.join(" ");
  }
  function betaBlock(d) {
    var dec = function (v) { return v == null ? "–" : Number(v).toFixed(6); };
    return block("Beta against NEPSE", "Beta = covariance ÷ variance of NEPSE. The SOP tab shows each step.", "<p class='qd-read'>" + esc(betaText(d)) + "</p><div class='qd-scroll'><table class='qd-table'><thead><tr><th scope='col'>Returns</th>" +
      ["Beta", "Likely range", "Covariance", "NEPSE variance", "Correlation", "R²", "Returns used"].map(function (h) { return "<th scope='col'>" + h + "</th>"; }).join("") + "</tr></thead><tbody>" +
      FK.map(function (k) {
        var x = d.f[k], has = x.beta != null;
        return "<tr><td>" + FREQ[k] + "</td><td><b>" + num(x.beta, 2) + "</b></td><td>" + (has ? num(x.beta - 2 * x.se, 2) + " to " + num(x.beta + 2 * x.se, 2) : "–") + "</td><td>" + dec(x.cov) + "</td><td>" + dec(x.var_b) +
          "</td><td>" + num(x.corr, 2) + "</td><td>" + pct(x.r2, 0) + "</td><td>" + (has ? x.pairs : num(x.n, 0) + " of " + NEED[k] + " needed") + "</td></tr>";
      }).join("") + "</tbody></table></div>");
  }
  function statsBlock(d) {
    var keys = ["mean", "sd", "var", "cv", "skew", "kurt", "down", "var95", "var99", "n"];
    return block("Statistics by return interval", "Each figure is for one day, one week or one month, not per year.", "<div class='qd-scroll'><table class='qd-table'><thead><tr><th scope='col'>Measure</th>" +
      FK.map(function (k) { return "<th scope='col'>" + FREQ[k] + "</th>"; }).join("") + "</tr></thead><tbody>" +
      keys.map(function (m) {
        var c = C["s." + m];
        return "<tr><td><span title='" + esc(c[1]) + "'>" + esc(c[0]) + "</span></td>" + FK.map(function (k) { var v = d.f[k][m]; return "<td>" + (c[2] === "chg" ? chg(v, c[3]) : c[2] === "pct" ? pct(v, c[3]) : num(v, c[3])) + "</td>"; }).join("") + "</tr>";
      }).join("") + "</tbody></table></div>");
  }
  function drawProfile() {
    var d = profileData;
    if (!d) return;
    var isIdx = d.kind === "index";
    var tile = function (l, v, tip) { return "<div class='qd-tile' title='" + esc(tip) + "'><span>" + esc(l) + "</span><b>" + v + "</b></div>"; };
    var html = "<div class='qd-head'><h2>" + esc(d.symbol) + "</h2>" + (isIdx ? "" : "<span>" + esc(d.name) + (d.sector ? " · " + esc(d.sector) : "") + "</span>") + "<b>" + num(d.close, 2) +
      "</b><span class='qd-note'>" + esc(d.date) + "</span>" + (isIdx ? "" : "<a class='qd-note' href='" + esc(root.dataset.stock + encodeURIComponent(d.symbol) + "/") + "'>Open in Stock 360</a>") + "</div>";
    if (!d.series) { $("qdProfile").innerHTML = html + msg("No trades in this period. Choose a longer one."); return; }
    html += "<p class='qd-read'>" + esc(reading(d)) + "</p><div class='qd-tiles'>" +
      ["1D", "1W", "1M", "3M", "6M", "YTD", "1Y", "3Y"].map(function (k) { return tile(k, chg(d.trail[k]), C["trail." + k][1]); }).join("") +
      tile("52-week range", num(d.lo52, 0) + "–" + num(d.hi52, 0), "Lowest and highest close in 52 weeks") + "</div>";
    html += block("Performance", d.series.bench ? "Both lines start at 100." : "Starts at 100.",
      (d.series.bench ? "<div class='qd-legend'><span><i></i>" + esc(d.symbol) + "</span><span><i class='b'></i>NEPSE</span></div>" : "") + "<div id='qdcPrice'></div>");

    var keys = ["ret", "cagr", "vol", "mdd", "var95", "cvar95", "sharpe", "sortino", "calmar", "pos_days", "skew", "beta", "corr", "alpha", "te", "up_cap", "down_cap", "traded"];
    // A short history covers fewer days than the index columns, so the columns would not compare.
    var sec = d.short ? null : d.sector_stats, b = d.short ? null : d.bench;
    var three = function (name, cells) { return "<tr><td>" + name + "</td><td>" + cells(d, 1) + "</td>" + (sec ? "<td>" + cells(sec) + "</td>" : "") + (b ? "<td>" + cells(b) + "</td>" : "") + "</tr>"; };
    var day = function (k) { return function (x, own) { return chg(x[k]) + (own ? " <span class='qd-tag'>" + esc(x[k + "_date"]) + "</span>" : ""); }; };
    var table = "<div class='qd-scroll'><table class='qd-table'><thead><tr><th scope='col'>Measure</th><th scope='col'>" + esc(d.symbol) + "</th>" + (sec ? "<th scope='col'>Sector index</th>" : "") + (b ? "<th scope='col'>NEPSE</th>" : "") + "</tr></thead><tbody>" +
      keys.filter(function (k) { return d[k] != null; }).map(function (k) {
        return three("<span title='" + esc(C[k][1]) + "'>" + esc(C[k][0]) + "</span>", function (x) { return cell(x, k); });
      }).join("") + (d.best != null ? three("Best day", day("best")) + three("Worst day", day("worst")) : "") + "</tbody></table></div>";
    var why = d.vol == null ? "Too few trading days in this period for risk figures (60 needed)." : d.sharpe == null ? "Yearly ratios such as Sharpe and alpha need about a year of history."
      : "Same period for all columns. Beta here is the weekly one. The SOP tab explains each measure.";
    html += "<div class='qd-cols'>" + block("Measures", why, table) + "<div>" +
      block("Drawdown", "How far below its earlier peak it was on each day.", "<div id='qdcDd'></div>") +
      block("Daily returns", "Number of days in each 0.5% band.", "<div id='qdcHist'></div>") +
      (d.series.vol.length ? block("Rolling volatility", "Last 60 sessions, as a yearly rate.", "<div id='qdcVol'></div>") : "") + "</div></div>";
    html += (d.symbol === "NEPSE INDEX" ? "" : betaBlock(d)) + statsBlock(d);
    html += block("Monthly returns (%)", "All available history, by AD calendar month. Blue is up, red is down.", "<div class='qd-scroll'><table class='qd-table qd-heat'><thead><tr><th scope='col'>Year</th>" +
      MON.map(function (m) { return "<th scope='col'>" + m + "</th>"; }).join("") + "<th scope='col'>Year total</th></tr></thead><tbody>" +
      d.monthly.map(function (y) {
        return "<tr><td>" + y.year + "</td>" + y.months.map(function (v) { return "<td class='h'" + heat(v, 15) + ">" + (v == null ? "" : num(v, 1)) + "</td>"; }).join("") + "<td><b>" + chg(y.total) + "</b></td></tr>";
      }).join("") + "</tbody></table></div>");
    html += "<p class='qd-note'>" + (d.breaks ? d.breaks + " one-day move(s) beyond the 15% limit were left out of the risk figures. " : "") + "Period " + esc(d.start) + " to " + esc(d.end) + ", " + num(d.n, 0) + " daily returns." +
      (d.rf == null ? "" : " Risk-free rate " + num(d.rf, 2) + "% a year: NRB's 91-day Treasury bill, averaged over the period.") +
      (isIdx ? "" : " Prices are adjusted for bonus and rights; cash dividends are not included.") + "</p>";
    $("qdProfile").innerHTML = html;
    drawCharts();
  }
  function loadProfile() {
    $("qdSym").value = st.symbol;
    if (profileData && profileData.symbol === st.symbol && profileData.period === st.period) return drawProfile();
    clearCharts(); profileData = null;
    $("qdProfile").innerHTML = msg("Calculating…");
    load("profile", root.dataset.profile + "?period=" + st.period + "&symbol=" + encodeURIComponent(st.symbol), function (d) {
      profileData = d;
      if (st.view === "profile") drawProfile();
    }, function (e) { $("qdProfile").innerHTML = msg(e); });
  }
  function openProfile(sym) { sym = sym.trim().toUpperCase(); if (sym) { st.symbol = sym; show("profile"); } }

  // ── Correlation ────────────────────────────────────────────────────────
  function loadCorr() {
    saveUrl();
    $("qdChips").innerHTML = st.corr.map(function (s) { return "<button type='button' data-x='" + esc(s) + "' aria-label='Remove " + esc(s) + "'>" + esc(s) + " ✕</button>"; }).join("");
    if (st.corr.length < 2) { latest.corr = (latest.corr || 0) + 1; $("qdCorr").innerHTML = msg("Add at least two stocks or indices to compare."); return; }
    $("qdCorr").innerHTML = msg("Calculating…");
    load("corr", root.dataset.corr + "?period=" + st.period + "&symbols=" + encodeURIComponent(st.corr.join(",")), function (d) {
      var s = d.symbols, hi = null, lo = null;
      for (var i = 0; i < s.length; i++) for (var j = i + 1; j < s.length; j++) {
        var v = d.matrix[i][j];
        if (v == null) continue;
        if (!hi || v > hi[2]) hi = [s[i], s[j], v];
        if (!lo || v < lo[2]) lo = [s[i], s[j], v];
      }
      var pair = function (p) { return p[0] + " and " + p[1] + " (" + num(p[2], 2) + ")"; };
      $("qdCorr").innerHTML = (hi && hi[2] !== lo[2] ? "<p class='qd-read'>" + esc("Most alike: " + pair(hi) + ". Least alike: " + pair(lo) + ".") + "</p>" : "") +
        "<div class='qd-scroll'><table class='qd-table qd-corr'><thead><tr><th></th>" + s.map(function (x) { return "<th scope='col'>" + esc(x) + "</th>"; }).join("") + "</tr></thead><tbody>" +
        s.map(function (x, i) {
          return "<tr><td><button type='button' class='qd-sym' data-sym='" + esc(x) + "'>" + esc(x) + "</button></td>" + s.map(function (y, j) {
            var v = d.matrix[i][j];
            return "<td title='" + esc(x + " and " + y + ": " + d.weeks[i][j] + " shared weeks") + "'" + (i === j ? "" : heat(v, 1)) + ">" + (i === j ? "1" : num(v, 2)) + "</td>";
          }).join("") + "</tr>";
        }).join("") + "</tbody></table></div><p class='qd-note'>From weekly returns. 1 = move together, 0 = unrelated, below 0 = move opposite ways. Holdings with low correlation spread risk better. “–” means fewer than 26 shared weeks." +
        (d.missing.length ? " No price history for: " + esc(d.missing.join(", ")) + "." : "") + "</p>";
    }, function (e) { $("qdCorr").innerHTML = msg(e); });
  }
  function addCorr(sym) {
    sym = sym.trim().toUpperCase();
    if (!sym) return;
    $("qdCorrSym").value = "";
    if (st.corr.indexOf(sym) >= 0) return;
    if (st.corr.length >= 15) { $("qdCorr").insertAdjacentHTML("afterbegin", "<p class='qd-note'>The limit is 15. Remove one first.</p>"); return; }
    st.corr.push(sym); loadCorr();
  }

  // ── Symbol suggestions ─────────────────────────────────────────────────
  function suggest(input, list, pick) {
    var timer, seq = 0, at = -1;
    var close = function () { list.hidden = true; at = -1; seq++; };
    input.addEventListener("input", function () {
      clearTimeout(timer);
      var text = input.value.trim(), id = ++seq;
      if (text.length < 2) return close();
      timer = setTimeout(function () {
        fetch(root.dataset.symbols + "?fast=1&q=" + encodeURIComponent(text)).then(function (r) { return r.json(); }).then(function (d) {
          if (id !== seq) return;
          list.innerHTML = (d.results || []).slice(0, 12).map(function (r) { return "<button type='button' tabindex='-1' data-v='" + esc(r.value) + "'>" + esc(r.label || r.value) + "</button>"; }).join("");
          list.hidden = !list.innerHTML; at = -1;
        }).catch(close);
      }, 180);
    });
    input.addEventListener("keydown", function (e) {
      var items = list.querySelectorAll("button");
      if (e.key === "Escape") return close();
      if (list.hidden || !items.length) return;
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        at = at < 0 ? (e.key === "ArrowDown" ? 0 : items.length - 1) : (at + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
        items.forEach(function (b, i) { b.classList.toggle("on", i === at); });
        items[at].scrollIntoView({ block: "nearest" });
      } else if (e.key === "Enter" && at >= 0) { e.preventDefault(); var v = items[at].dataset.v; close(); pick(v); }
    });
    list.addEventListener("mousedown", function (e) { var b = e.target.closest("button"); if (b) { e.preventDefault(); close(); pick(b.dataset.v); } });
    input.addEventListener("blur", close);
    input.form.addEventListener("submit", function (e) { e.preventDefault(); clearTimeout(timer); close(); pick(input.value); });
  }
  suggest($("qdSym"), $("qdSymList"), openProfile);
  suggest($("qdCorrSym"), $("qdCorrList"), addCorr);
  var forecast = window.quantForecast({ root: root, $: $, esc: esc, num: num, pct: pct, chg: chg, msg: msg, css: css, block: block, chart: chart, load: load, suggest: suggest, st: st, q: q });

  // ── Wiring ─────────────────────────────────────────────────────────────
  function show(view) {
    st.view = view;
    VIEWS.forEach(function (v) { $("qd-" + v).hidden = v !== view; });
    root.querySelectorAll(".qd-tabs button").forEach(function (b) { var on = b.dataset.view === view; b.classList.toggle("on", on); b.setAttribute("aria-selected", on); });
    root.querySelectorAll("#qdPeriod button").forEach(function (b) { var on = b.dataset.p === st.period; b.classList.toggle("on", on); b.setAttribute("aria-pressed", on); });
    $("qdPeriod").style.visibility = view === "guide" || view === "forecast" ? "hidden" : "";
    saveUrl();
    if (view === "screen") loadScreen(); else if (view === "profile") loadProfile(); else if (view === "corr") loadCorr(); else if (view === "forecast") forecast.show();
  }
  root.addEventListener("click", function (e) {
    var b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.view) show(b.dataset.view);
    else if (b.dataset.p) { st.period = b.dataset.p; show(st.view); }
    else if (b.dataset.c) {
      st.cols = b.dataset.c;
      if (st.sort !== "symbol" && st.sort !== "sector" && SETS[st.cols].indexOf(st.sort) < 0) { st.sort = FIRST[st.cols] || "ret"; st.desc = true; }
      saveUrl(); drawScreen();
    } else if (b.dataset.f) { st.freq = b.dataset.f; saveUrl(); drawScreen();
    } else if (b.dataset.sort) {
      if (st.sort === b.dataset.sort) st.desc = !st.desc;
      else { st.sort = b.dataset.sort; st.desc = st.sort !== "symbol" && st.sort !== "sector"; }
      drawScreen();
    } else if (b.dataset.sym) { openProfile(b.dataset.sym); window.scrollTo(0, 0); }
    else if (b.dataset.x) { st.corr = st.corr.filter(function (s) { return s !== b.dataset.x; }); loadCorr(); }
    else if (b.id === "qdCsv") csv();
    else if (b.id === "qdCorrSectors") { st.corr = SECTORS.slice(); loadCorr(); }
    else if (b.id === "qdCorrClear") { st.corr = []; loadCorr(); }
  });
  $("qdFind").addEventListener("input", drawScreen);
  $("qdSector").addEventListener("change", drawScreen);
  $("qdFull").addEventListener("change", drawScreen);
  // Chart colours are read from the theme, so redraw when it changes.
  new MutationObserver(function () { if (st.view === "profile") drawCharts(); else if (st.view === "forecast") forecast.redraw(); }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  st.sort = FIRST[st.cols] || "ret";
  show(st.view);
})();
