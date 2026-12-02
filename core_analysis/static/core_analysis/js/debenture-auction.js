/* Latest YTM tab — live debenture YTM vs the current interest rate (fair price, under/overvalued), next coupon (book closure), auction bids. */
(function () {
  "use strict";
  var CFG = window.DA_CONFIG || {};
  var data = null, loading = false, sortKey = null, sortDir = 1;
  var LS_KEY = "da-bids-v1";

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function num(v, d) {
    if (v == null || isNaN(v)) return "<span class='hd-dim'>—</span>";
    return Number(v).toLocaleString("en-US", { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 });
  }
  function crore(v) { return v == null ? "—" : (v / 1e7).toLocaleString("en-US", { maximumFractionDigits: 2 }) + " cr"; }

  // Same maths as services/debenture_auction.py, so edits re-price instantly.
  function pv(flows, rate) {
    var s = 0;
    for (var i = 0; i < flows.length; i++) s += flows[i][1] / Math.pow(1 + rate, flows[i][0] / 365);
    return s;
  }
  function irr(flows, price) {
    if (!flows.length || !(price > 0)) return null;
    var lo = -0.99, hi = 10;
    if ((pv(flows, lo) - price) * (pv(flows, hi) - price) > 0) return null;
    for (var i = 0; i < 200; i++) {
      var mid = (lo + hi) / 2, f = pv(flows, mid) - price;
      if (Math.abs(f) < 1e-7) break;
      if (f > 0) lo = mid; else hi = mid;
    }
    return (lo + hi) / 2 * 100;
  }

  // Our bids: start from the stored plan; edits on this page are kept in this browser.
  function savedBids() {
    try { return JSON.parse(localStorage.getItem(LS_KEY + ":" + data.auction.id) || "{}") || {}; } catch (e) { return {}; }
  }
  function saveBids(b) {
    try { localStorage.setItem(LS_KEY + ":" + data.auction.id, JSON.stringify(b)); } catch (e) {}
  }
  function bidFor(r) {
    var b = savedBids();
    return Object.prototype.hasOwnProperty.call(b, r.symbol) ? b[r.symbol] : r.bid_rate;
  }
  function qtyFor(r) {
    var b = savedBids()["qty:" + r.symbol];
    return b != null ? b : null;
  }
  // Current interest rate (%) every debenture is valued against; blank = the benchmark.
  function rate() {
    var v = parseFloat(el("da-rate").value);
    return isNaN(v) ? data.benchmark.pct : v;
  }
  function valuation(ytm, r) {
    if (ytm == null) return null;
    var band = data.fair_band || 0.25;
    return ytm >= r + band ? "Undervalued" : ytm <= r - band ? "Overvalued" : "Fair";
  }

  var STATUS = {
    ok: ["", ""], "stale price": ["da-st-warn", "LTP is more than 10 days old"],
    "matures soon": ["da-st-warn", "Matures within 30 days — annualised yield is not meaningful"],
    "negative yield": ["da-st-bad", "Price is above everything it still pays"],
    matured: ["da-st-bad", "Already matured and repaid — remove from the bid"],
    "no price": ["da-st-warn", "No trade found in NEPSE data"]
  };

  function computed() {
    var rt = rate();
    return data.rows.map(function (r) {
      var bid = bidFor(r), qty = qtyFor(r);
      var o = Object.assign({}, r);
      o.bid = bid;
      o.fair = r.flows.length ? pv(r.flows, rt / 100) : null;
      o.gap_pct = o.fair && r.price ? (r.price - o.fair) / o.fair * 100 : null;
      o.spread_bp = r.ytm == null ? null : Math.round((r.ytm - rt) * 100);
      o.valuation = r.status === "matured" || r.status === "matures soon" ? null : valuation(r.ytm, rt);
      o.bidYtm = bid ? irr(r.flows, bid) : null;
      o.qty = qty;
      o.cost = bid && qty ? bid * qty : null;
      o.nc_by = r.next_coupon ? (r.next_coupon.eligible ? r.next_coupon.buy_by : "z" + r.next_coupon.buy_by) : null;
      return o;
    });
  }

  var COLS = [
    { k: "symbol", h: "Debenture" },
    { k: "status", h: "Status" },
    { k: "units", h: "Units", num: 1 },
    { k: "coupon", h: "Coupon", num: 1 },
    { k: "maturity", h: "Maturity" },
    { k: "years_left", h: "Yrs", num: 1 },
    { k: "price", h: "LTP", num: 1 },
    { k: "ytm", h: "YTM at LTP", num: 1 },
    { k: "spread_bp", h: "Spread vs RATE", num: 1 },
    { k: "fair", h: "Fair price @ RATE", num: 1 },
    { k: "gap_pct", h: "LTP vs fair", num: 1 },
    { k: "valuation", h: "Valuation" },
    { k: "nc_by", h: "Next coupon · last buy day" },
    { k: "bid", h: "Our bid", num: 1 },
    { k: "bidYtm", h: "YTM at our bid", num: 1 },
    { k: "qty", h: "Units to buy", num: 1 },
    { k: "cost", h: "Cost", num: 1 }
  ];

  function couponSoon(r) {
    var n = r.next_coupon, lim = (data.rules || {}).coupon_soon_days || 15;
    return !!(n && n.eligible && n.days_to_buy_by <= lim && r.status !== "matured");
  }
  function shortDate(iso) {
    var m = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    var p = String(iso).split("-");
    return +p[2] + " " + m[+p[1] - 1] + (p[0] !== data.today.slice(0, 4) ? " " + p[0] : "");
  }
  // The coupon date most rows share (all pay ~14 Jan / 16 Jul) - shown once in the heading.
  function commonCoupon() {
    var count = {}, best = null;
    data.rows.forEach(function (r) {
      var n = r.next_coupon;
      if (!n || r.status === "matured") return;
      var k = n.date + "|" + n.buy_by;
      count[k] = (count[k] || 0) + 1;
      if (!best || count[k] > count[best]) best = k;
    });
    return best ? { date: best.split("|")[0], buy_by: best.split("|")[1] } : null;
  }
  function couponCell(r) {
    var n = r.next_coupon;
    if (!n || r.status === "matured") return "<span class='hd-dim'>—</span>";
    var cc = commonCoupon();
    if (cc && n.date === cc.date && n.buy_by === cc.buy_by) {      // same date as the heading: amount only
      var tipShort = "Coupon Rs " + n.amount + " per unit, paid about " + n.date + "; buy on or before " + n.buy_by +
        " to receive it (estimate — confirm the book-closure notice).";
      var cls = !n.eligible ? " da-nc-ex" : couponSoon(r) ? " da-nc-soon" : "";
      return "<span class='da-nc" + cls + "' title='" + esc(tipShort) + "'>" + (n.eligible ? "" : "ex · ") + "Rs " + num(n.amount, 2) + "</span>";
    }
    var tip = "Coupon Rs " + n.amount + " per unit paid about " + n.date + ". Buy on or before " + n.buy_by +
      " (estimate — confirm the book-closure notice) to receive the full coupon.";
    if (!n.eligible) {
      return "<span class='da-nc da-nc-ex' title='Too late for the " + esc(n.date) + " coupon: it goes to the seller and is not counted in the YTM.'>ex · " +
        esc(shortDate(n.date)) + " Rs " + num(n.amount, 2) + "</span>";
    }
    var soon = couponSoon(r);
    return "<span class='da-nc" + (soon ? " da-nc-soon" : "") + "' title='" + esc(tip) + "'>" + esc(shortDate(n.date)) + " · Rs " + num(n.amount, 2) +
      " · buy by " + esc(shortDate(n.buy_by)) + (soon ? " (" + n.days_to_buy_by + "d)" : "") + "</span>";
  }

  function render() {
    var rt = rate(), rows = computed();
    var q = (el("da-search").value || "").trim().toLowerCase(), show = el("da-show").value;
    rows = rows.filter(function (r) {
      if (q && r.symbol.toLowerCase().indexOf(q) < 0) return false;
      if (show === "bids" && !r.bid) return false;
      if (show === "live" && r.status === "matured") return false;
      if (show === "under" && r.valuation !== "Undervalued") return false;
      if (show === "over" && r.valuation !== "Overvalued") return false;
      if (show === "coupon" && !couponSoon(r)) return false;
      return true;
    });
    if (sortKey) {
      rows.sort(function (a, b) {
        var x = a[sortKey], y = b[sortKey];
        var xn = x == null || x === "", yn = y == null || y === "";
        if (xn && yn) return 0; if (xn) return 1; if (yn) return -1;
        return (typeof x === "number" ? x - y : String(x).localeCompare(String(y))) * sortDir;
      });
    }
    var head = "<thead><tr>" + COLS.map(function (c) {
      var h = c.h.replace("RATE", rt + "%");
      if (c.k === "nc_by") h = "Coupon (Rs)";
      var arrow = c.k === sortKey ? (sortDir < 0 ? " ▾" : " ▴") : "";
      return "<th class='da-th" + (c.num ? " num" : "") + "' data-k='" + c.k + "'>" + h + arrow + "</th>";
    }).join("") + "</tr></thead>";
    var body = rows.map(function (r) {
      var st = STATUS[r.status] || ["", ""];
      var dead = r.status === "matured";
      var tone = function (v) { return v === "Undervalued" ? "hd-pos" : v === "Overvalued" ? "hd-neg" : ""; };
      var ytmCls = tone(r.valuation);
      var bidCls = tone(valuation(r.bidYtm, rt));
      var valTag = r.valuation
        ? "<span class='da-val da-val-" + r.valuation.toLowerCase() + "' title='YTM " + (r.ytm == null ? "—" : r.ytm.toFixed(2)) +
          "% vs rate " + rt + "%'>" + r.valuation + "</span>"
        : "<span class='hd-dim'>—</span>";
      var ageNote = r.price_date ? "Last trade " + r.price_date + (r.price_age ? " (" + r.price_age + " days ago)" : "") : "";
      return "<tr class='da-row" + (dead ? " da-dead" : "") + "' data-sym='" + esc(r.symbol) + "'>" +
        "<td><b>" + esc(r.symbol) + "</b></td>" +
        "<td>" + (r.status === "ok" ? "<span class='hd-dim'>ok</span>" : "<span class='da-st " + st[0] + "' title='" + esc(st[1]) + "'>" + esc(r.status) + "</span>") + "</td>" +
        "<td class='num'>" + num(r.units) + "</td>" +
        "<td class='num'>" + (r.coupon == null ? "—" : num(r.coupon, 2) + "%") + "</td>" +
        "<td>" + esc(r.maturity || "—") + "</td>" +
        "<td class='num'>" + num(r.years_left, 2) + "</td>" +
        "<td class='num' title='" + esc(ageNote) + "'>" + num(r.price, 1) + "</td>" +
        "<td class='num " + ytmCls + "' title='Simple yield (workbook method): " + (r.simple_ytm == null ? "—" : r.simple_ytm.toFixed(2) + "%") + "'>" +
          (r.ytm == null ? "<span class='hd-dim'>—</span>" : r.ytm.toFixed(2) + "%") + "</td>" +
        "<td class='num " + ytmCls + "'>" + (r.spread_bp == null ? "<span class='hd-dim'>—</span>" : (r.spread_bp > 0 ? "+" : "") + r.spread_bp + " bp") + "</td>" +
        "<td class='num'>" + num(r.fair, 2) + "</td>" +
        "<td class='num " + ytmCls + "'>" + (r.gap_pct == null ? "<span class='hd-dim'>—</span>" : (r.gap_pct > 0 ? "+" : "") + r.gap_pct.toFixed(1) + "%") + "</td>" +
        "<td>" + valTag + "</td>" +
        "<td>" + couponCell(r) + "</td>" +
        "<td class='num'>" + (dead ? "" : "<input class='da-in' type='number' step='0.01' min='0' data-f='bid' value='" + (r.bid == null ? "" : r.bid) + "' placeholder='—'>") + "</td>" +
        "<td class='num " + bidCls + "'>" + (r.bidYtm == null ? "<span class='hd-dim'>—</span>" : r.bidYtm.toFixed(2) + "%") + "</td>" +
        "<td class='num'>" + (dead ? "" : "<input class='da-in da-qty' type='number' step='1' min='0' data-f='qty' value='" + (r.qty == null ? "" : r.qty) + "' placeholder='0'>") + "</td>" +
        "<td class='num" + (r.qty && r.units && r.qty > r.units ? " hd-neg' title='More than the units on offer" : "") + "'>" +
          (r.cost ? num(r.cost, 0) : "<span class='hd-dim'>—</span>") + "</td>" +
        "</tr>";
    }).join("") || "<tr><td colspan='" + COLS.length + "' class='dsx-empty'>Nothing matches.</td></tr>";
    el("da-table").innerHTML = head + "<tbody>" + body + "</tbody>";
    el("da-sub").textContent = rows.length + " shown · prices to " + (data.kpis.latest_price || "—");
    renderKpis();
  }

  function renderKpis() {
    var k = data.kpis, rows = computed();
    var cost = rows.reduce(function (s, r) { return s + (r.cost || 0); }, 0);
    var picked = rows.filter(function (r) { return r.cost; });
    var wy = picked.length ? picked.reduce(function (s, r) { return s + (r.bidYtm || 0) * r.cost; }, 0) / cost : null;
    function kpi(label, val, sub, cls) {
      return "<div class='dsx-kpi'><span class='dsx-kpi-label'>" + label + "</span><span class='dsx-kpi-val " + (cls || "") + "'>" +
        val + "</span><span class='dsx-kpi-sub'>" + sub + "</span></div>";
    }
    var left = k.budget - cost, rt = rate(), b = data.benchmark;
    var under = rows.filter(function (r) { return r.valuation === "Undervalued"; }).length;
    var over = rows.filter(function (r) { return r.valuation === "Overvalued"; }).length;
    var rateKpi = kpi("Current interest rate", rt + "%",
      rt === b.pct ? "govt bond benchmark" + (b.as_of ? ", " + esc(b.as_of) : "") : "your rate · benchmark " + b.pct + "%");
    var valKpi = kpi("Undervalued / Overvalued", "<span class='num-pos'>" + under + "</span> / <span class='num-neg'>" + over + "</span>",
      "YTM above / below " + rt + "% (±" + (data.fair_band || 0.25) + "% = fair)");
    if (data.source === "all") {
      el("da-kpis").innerHTML =
        rateKpi + valKpi +
        kpi("Listed debentures", k.live + " / " + k.lots, k.matured ? k.matured + " matured, still in the register" : "all still live") +
        kpi("Coupon buy window open", k.coupon_soon, "last buy day within 15 days — full 6-month coupon", k.coupon_soon ? "num-pos" : "") +
        kpi("Prices to", esc(k.latest_price || "—"), "latest NEPSE close per debenture") +
        (picked.length ? kpi("Planned cost", crore(cost), picked.length + " lines typed on this page") +
          kpi("Avg YTM at our bids", wy == null ? "—" : wy.toFixed(2) + "%", "weighted by cost") : "");
      return;
    }
    el("da-kpis").innerHTML = rateKpi + valKpi +
      kpi("Debentures on offer", k.live + " / " + k.lots, k.matured ? k.matured + " already matured" : "all still live", k.matured ? "num-neg" : "") +
      kpi("Offer value at LTP", crore(k.offer_value), "units × last price, live lots") +
      kpi("Fund budget", crore(k.budget), data.funds.map(function (f) { return esc(f.fund) + " " + crore(f.budget); }).join(" · ") || "no budgets") +
      kpi("Buy target", esc(data.auction.buy_target || "—"), "from the workbook") +
      kpi("Planned cost", crore(cost), picked.length + " lines · " + (left >= 0 ? crore(left) + " budget left" : crore(-left) + " OVER budget"),
          left < 0 ? "num-neg" : cost ? "num-pos" : "") +
      kpi("Avg YTM at our bids", wy == null ? "—" : wy.toFixed(2) + "%", "weighted by cost") +
      kpi("Coupon buy window open", k.coupon_soon, "last buy day within 15 days — full 6-month coupon", k.coupon_soon ? "num-pos" : "");
  }

  function load() {
    loading = true;
    var url = CFG.api + "?id=" + encodeURIComponent(el("da-list").value || "") + "&rate=" + encodeURIComponent(el("da-rate").value);
    fetch(url).then(function (r) { return r.json(); }).then(function (d) {
      loading = false;
      if (!d.ok) {
        el("da-table").innerHTML = "<tbody><tr><td class='dsx-empty'>" + esc(d.error || "No auction") + "</td></tr></tbody>";
        return;
      }
      data = d;
      el("da-list").innerHTML = "<option value=''>All listed debentures</option>" +
        d.auctions.map(function (a) { return "<option value='" + a.id + "'>" + esc(a.name) + "</option>"; }).join("");
      el("da-list").value = d.source === "all" ? "" : String(d.auction.id);
      if (el("da-rate").value === "") el("da-rate").value = d.benchmark.pct;
      el("da-title").textContent = "LATEST YTM VS CURRENT INTEREST RATE";
      render();
    }).catch(function () {
      loading = false;
      el("da-table").innerHTML = "<tbody><tr><td class='dsx-empty'>Could not load the auction.</td></tr></tbody>";
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    if (!el("panel-auction")) return;
    el("da-rate").addEventListener("input", function () { if (data) render(); });
    el("da-search").addEventListener("input", function () { if (data) render(); });
    el("da-show").addEventListener("change", function () { if (data) render(); });
    el("da-refresh").addEventListener("click", load);
    el("da-list").addEventListener("change", function () { sortKey = null; load(); });
    el("da-csv").addEventListener("click", function () {
      el("da-csv").href = CFG.api + "?format=csv&id=" + encodeURIComponent(el("da-list").value || "") + "&rate=" + encodeURIComponent(el("da-rate").value);
    });
    el("da-reset").addEventListener("click", function () {
      if (!data) return;
      try { localStorage.removeItem(LS_KEY + ":" + data.auction.id); } catch (e) {}
      render();
    });
    el("da-table").addEventListener("click", function (e) {
      var th = e.target.closest("th.da-th");
      if (!th) return;
      var k = th.getAttribute("data-k");
      if (k === sortKey) sortDir = -sortDir; else { sortKey = k; sortDir = th.classList.contains("num") ? -1 : 1; }
      render();
    });
    el("da-table").addEventListener("change", function (e) {
      var inp = e.target.closest("input.da-in");
      if (!inp) return;
      var sym = inp.closest("tr").getAttribute("data-sym"), b = savedBids(), v = parseFloat(inp.value);
      var key = inp.getAttribute("data-f") === "qty" ? "qty:" + sym : sym;
      b[key] = isNaN(v) || v <= 0 ? null : v;
      saveBids(b);
      render();
    });
    var panel = el("panel-auction"), tab = document.querySelector(".dsx-tab[data-tab='auction']");
    if (!tab || panel.classList.contains("active")) { load(); return; }
    tab.addEventListener("click", function () { if (!data && !loading) load(); });
  });
})();
