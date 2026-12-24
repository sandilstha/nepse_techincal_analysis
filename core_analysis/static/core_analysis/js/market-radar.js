/* Market Radar — unusual-trading alerts (services/market_radar.py, /floorsheet/api/radar/).
 *
 *   MarketRadar.panel(el)   alert feed + hot stocks, filters; refreshes every 30 s while live
 *
 * "New" = an alert that appeared since your last visit (per trading day, this device) or
 * while you are watching; it stays marked for 5 minutes.
 */
(function () {
  "use strict";
  var API = "/floorsheet/api/radar/";
  var REFRESH_MS = 30000;
  var NEW_MS = 5 * 60000;
  var TYPES = [
    ["volume", "Volume spike", "Traded volume so far is 3x / 5x / 10x the stock's normal volume by this time of day"],
    ["move", "Unusual move", "Change is at least 2x the stock's average daily move over 20 sessions (and 3% or more)"],
    ["breakout", "20-day breakout", "0.5% above the 20-day high on normal volume or more (breakdown: 0.5% below the 20-day low)"],
    ["level52", "52-week high/low", "0.5% above the 52-week high, or 0.5% below the 52-week low"],
    ["burst", "5-min burst", "2% or more inside 5 minutes on 3x the normal 5-minute volume"],
    ["circuit", "Circuit", "At the +/-10% daily limit"]
  ];
  var LABEL = {}, HELP = {};
  TYPES.forEach(function (t) { LABEL[t[0]] = t[1]; HELP[t[0]] = t[2]; });

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function nf(n) { return n == null ? "-" : Math.round(n).toLocaleString("en-IN"); }
  function px(n) { return n == null ? "-" : Number(n).toFixed(2); }
  function pct(n) { return n == null ? "-" : (n > 0 ? "+" : "") + n.toFixed(2) + "%"; }
  function tone(n) { return n > 0 ? "mr-up" : n < 0 ? "mr-down" : ""; }
  function hm(t) { return t ? t.slice(0, 5) : "-"; }
  function seenKey(day) { return "mr_seen_" + day; }
  function seen(day) { try { return localStorage.getItem(seenKey(day)) || ""; } catch (e) { return ""; } }
  function markSeen(day, t) { try { if (t > seen(day)) localStorage.setItem(seenKey(day), t); } catch (e) { /* private mode */ } }

  function chip(type, dir) {
    return "<span class='mr-chip mr-" + type + " " + (dir === "down" ? "dn" : "up") + "' title='" + esc(HELP[type]) + "'>" +
      (dir === "down" ? "▼ " : "▲ ") + esc(type === "breakout" ? (dir === "down" ? "20-day breakdown" : "20-day breakout")
        : type === "level52" ? (dir === "down" ? "52-week low" : "52-week high") : LABEL[type]) + "</span>";
  }

  function panel(root) {
    var st = { type: "", dir: "", mine: false, sym: "", data: null, timer: null, day: "", newAt: {}, known: null };
    root.classList.add("mr-root");
    root.innerHTML =
      "<div class='mr-head'>" +
      "  <div class='mr-title'><b>Market Radar</b> <span class='mr-meta'></span></div>" +
      "  <div class='mr-tools'>" +
      "    <div class='mr-seg mr-dir'><button data-d='' class='on'>All</button><button data-d='up'>▲ Up</button><button data-d='down'>▼ Down</button></div>" +
      "    <label class='mr-lbl'><input type='checkbox' class='mr-mine'> My stocks</label>" +
      "    <input class='mr-sym' type='search' placeholder='Stock…' maxlength='20'>" +
      "    <button class='mr-btn mr-refresh' type='button'>Refresh</button>" +
      "  </div>" +
      "</div>" +
      "<div class='mr-cards'></div>" +
      "<div class='mr-grid'>" +
      "  <section class='mr-box'><h4>Alert feed <span class='mr-dim mr-feed-n'></span></h4><div class='mr-feed'></div></section>" +
      "  <section class='mr-box'><h4>Hot stocks <span class='mr-dim'>· most alert types</span></h4><div class='mr-hot'></div></section>" +
      "</div>" +
      "<details class='mr-how'><summary>How the radar works</summary><ul>" +
      TYPES.map(function (t) { return "<li><b>" + esc(t[1]) + "</b>: " + esc(t[2]) + ".</li>"; }).join("") +
      "<li>Volume, move and burst alerts need Rs 20 lakh traded in the stock first, so odd lots in illiquid stocks are ignored. " +
      "Promoter shares, debentures and mutual funds are left out.</li>" +
      "<li>\"Normal volume by this time\" = the stock's 20-day average volume × the share of a day's volume the whole market " +
      "usually trades by that minute (from the last 10 official floorsheets).</li>" +
      "<li>On a bonus/right book-close day NEPSE adjusts the previous close: the change uses NEPSE's adjusted close, and the " +
      "20-day / 52-week levels (not adjusted) give no alerts for that stock (marked <i>adj.</i>). If the adjusted close is not " +
      "available, a trade beyond the 10% circuit reveals it and the stock's change alerts are skipped too.</li>" +
      "<li>Built only from the trades already captured, so it sends no extra requests to NEPSE.</li></ul></details>";

    var $ = function (sel) { return root.querySelector(sel); };

    root.addEventListener("click", function (e) {
      var b = e.target.closest("[data-d]");
      if (b) { st.dir = b.getAttribute("data-d"); setOn(".mr-dir button", b); render(); return; }
      var c = e.target.closest("[data-t]");
      if (c) { var t = c.getAttribute("data-t"); st.type = st.type === t ? "" : t; render(); return; }
      var s = e.target.closest("[data-sym]");
      if (s) { e.preventDefault(); var v = s.getAttribute("data-sym"); st.sym = st.sym === v ? "" : v; $(".mr-sym").value = st.sym; render(); return; }
      if (e.target.closest(".mr-refresh")) load();
    });
    $(".mr-mine").addEventListener("change", function () { st.mine = this.checked; render(); });
    $(".mr-sym").addEventListener("input", function () { st.sym = this.value.trim().toUpperCase(); render(); });

    function setOn(sel, btn) {
      root.querySelectorAll(sel).forEach(function (x) { x.classList.toggle("on", x === btn); });
    }

    function load() {
      clearTimeout(st.timer);
      return fetch(API, { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (d) {
        trackNew(d);
        st.data = d;
        render();
        if (d.ok && d.alerts.length) markSeen(d.date, d.alerts[0].time);
        schedule(d.live);
      }).catch(function () {
        $(".mr-meta").textContent = "· could not load, retrying…";
        schedule(true);
      });
    }
    function key(a) { return a.time + "|" + a.symbol + "|" + a.type + "|" + a.text; }
    // First load of a day: alerts after your last visit are new. Later loads: anything not seen before.
    function trackNew(d) {
      if (!d.ok) return;
      var now = Date.now(), first = st.day !== d.date, last = first ? seen(d.date) : "";
      if (first) { st.day = d.date; st.known = {}; st.newAt = {}; }
      d.alerts.forEach(function (a) {
        var k = key(a);
        if (st.known[k]) return;
        st.known[k] = 1;
        if (first ? (last && a.time > last) : true) st.newAt[k] = now;
      });
    }
    function isNew(a) { var t = st.newAt[key(a)]; return t && Date.now() - t < NEW_MS; }
    function schedule(live) {
      if (live) st.timer = setTimeout(function () { if (!document.hidden) load(); else schedule(true); }, REFRESH_MS);
    }

    function keep(a) {
      return (!st.type || a.type === st.type) && (!st.dir || a.dir === st.dir) &&
        (!st.mine || a.held) && (!st.sym || a.symbol.indexOf(st.sym) === 0);
    }

    function render() {
      var d = st.data;
      if (!d) return;
      if (!d.ok) {
        $(".mr-meta").textContent = "";
        $(".mr-feed").innerHTML = "<div class='mr-empty'>" + esc(d.reason || "No data") + "</div>";
        return;
      }
      $(".mr-meta").innerHTML = (d.live ? "<span class='mr-dot live'></span>Live · " : "<span class='mr-dot'></span>") +
        esc(d.date) + (d.last_time ? " · last trade " + esc(hm(d.last_time)) : "") + " · " + nf(d.contracts) + " trades · " +
        nf(d.stocks_scanned) + " stocks scanned" + (d.live ? " · updates every 30 s" : d.source === "eod" ? " · official floorsheet" : "");

      $(".mr-cards").innerHTML = TYPES.map(function (t) {
        return "<button type='button' class='mr-card mr-" + t[0] + (st.type === t[0] ? " on" : "") + "' data-t='" + t[0] +
          "' title='" + esc(t[2]) + "'><span>" + esc(t[1]) + "</span><b>" + nf(d.counts[t[0]] || 0) + "</b></button>";
      }).join("");

      var list = d.alerts.filter(keep);
      $(".mr-feed-n").textContent = "· " + nf(list.length) + (list.length === d.alerts.length ? "" : " of " + nf(d.alerts.length)) + " · newest first";
      $(".mr-feed").innerHTML = !list.length
        ? "<div class='mr-empty'>" + (d.alerts.length ? "No alerts match the filters."
          : d.contracts ? "No unusual trading yet today." : "Market open: no trades captured yet for " + esc(d.date) + ".") + "</div>"
        : "<table class='mr-table'><thead><tr><th class='l'>Time</th><th class='l'>Stock</th><th class='l'>Alert</th>" +
          "<th class='l'>What happened</th><th>Price</th><th>Change</th></tr></thead><tbody>" +
          list.slice(0, 400).map(function (a) {
            var fresh = isNew(a);
            return "<tr class='" + (fresh ? "mr-fresh" : "") + "'><td class='l mr-dim'>" + esc(a.time) + "</td>" +
              "<td class='l'><a href='#' data-sym='" + esc(a.symbol) + "' class='mr-s' title='" + esc(a.name) + "'>" + esc(a.symbol) + "</a>" +
              (a.held ? " <span class='mr-held'>held</span>" : "") + (fresh ? " <span class='mr-new'>new</span>" : "") + "</td>" +
              "<td class='l'>" + chip(a.type, a.dir) + "</td><td class='l'>" + esc(a.text) + "</td>" +
              "<td>" + px(a.price) + "</td><td class='" + tone(a.change) + "'>" + pct(a.change) + "</td></tr>";
          }).join("") + "</tbody></table>";

      var hot = d.hot.filter(function (h) {
        return (!st.mine || h.held) && (!st.sym || h.symbol.indexOf(st.sym) === 0) &&
          (!st.type || h.types.indexOf(st.type) >= 0);
      });
      $(".mr-hot").innerHTML = !hot.length ? "<div class='mr-empty'>Nothing yet.</div>"
        : "<table class='mr-table'><thead><tr><th class='l'>Stock</th><th class='l'>Alerts</th><th>Price</th><th>Change</th>" +
          "<th title='Volume so far vs its normal volume by this time of day'>Vol ×</th></tr></thead><tbody>" +
          hot.slice(0, 60).map(function (h) {
            return "<tr><td class='l'><a href='#' data-sym='" + esc(h.symbol) + "' class='mr-s' title='" + esc(h.name) + "'>" +
              esc(h.symbol) + "</a>" + (h.held ? " <span class='mr-held'>held</span>" : "") +
              (h.adjusted ? " <span class='mr-dim' title='Bonus/right adjustment: previous close not known live'>adj.</span>" : "") +
              "<div class='mr-name'>" + esc(h.name) + "</div></td>" +
              "<td class='l'>" + h.types.map(function (t) { return "<span class='mr-dotc mr-" + t + "' title='" + esc(LABEL[t]) + "'></span>"; }).join("") +
              " <span class='mr-dim'>" + h.alerts + "</span></td>" +
              "<td>" + px(h.price) + "</td><td class='" + tone(h.change) + "'>" + pct(h.change) + "</td>" +
              "<td>" + (h.vol_x == null ? "-" : h.vol_x.toFixed(1) + "×") + "</td></tr>";
          }).join("") + "</tbody></table>";
    }

    document.addEventListener("visibilitychange", function () { if (!document.hidden && st.data && st.data.live) load(); });
    $(".mr-feed").innerHTML = "<div class='mr-empty'>Loading…</div>";
    load();
    return { reload: load };
  }

  window.MarketRadar = { panel: panel };
})();
