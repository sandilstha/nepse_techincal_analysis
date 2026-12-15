/* Bulk kitta — the day's big orders (services/bulk_orders.py, /floorsheet/api/bulk-kitta/).
 *
 *   BulkKitta.panel(el)   full view: Recent orders / By company, filters, order details
 *   BulkKitta.bar(el)     slim bar with a scrolling ticker; "Open" drops the panel below it
 *
 * Both refresh every minute while the market is live. "New" = an order you have not
 * seen yet on this device (kept per trading day in localStorage).
 */
(function () {
  "use strict";
  var API = "/floorsheet/api/bulk-kitta/";
  var REFRESH_MS = 60000;
  var MIN_CHOICES = [1000, 2000, 5000, 10000, 25000, 50000, 100000];

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function nf(n) { return n == null ? "-" : Math.round(n).toLocaleString("en-IN"); }
  function signed(n) { return (n > 0 ? "+" : n < 0 ? "-" : "") + nf(Math.abs(n)); }
  function rs(n) {
    if (n == null) return "-";
    var a = Math.abs(n), s = n < 0 ? "-" : "";
    if (a >= 1e7) return s + "Rs " + (a / 1e7).toFixed(2) + " crore";
    if (a >= 1e5) return s + "Rs " + (a / 1e5).toFixed(2) + " lakh";
    return s + "Rs " + nf(a);
  }
  function px(n) { return n == null ? "-" : Number(n).toFixed(2); }
  function pct(n) { return n == null ? "-" : (n > 0 ? "+" : "") + n.toFixed(2) + "%"; }
  function tone(n) { return n > 0 ? "bk-up" : n < 0 ? "bk-down" : ""; }
  function hm(t) { return t ? t.slice(0, 5) : "-"; }

  // ── "New" bookkeeping (per day, per device) ─────────────────────────────
  function seenKey(day) { return "bk_seen_" + day; }
  function seenId(day) { return Number(localStorage.getItem(seenKey(day)) || 0); }
  function markSeen(day, id) {
    try {
      if (id > seenId(day)) localStorage.setItem(seenKey(day), String(id));
    } catch (e) { /* private mode */ }
  }

  function fetchData(st) {
    var q = new URLSearchParams({ min: st.min, shares: st.sharesOnly ? "1" : "0" });
    if (st.date) q.set("date", st.date);
    return fetch(API + "?" + q.toString(), { credentials: "same-origin" }).then(function (r) { return r.json(); });
  }

  function sideTag(o) {
    var up = o.side === "buy";
    return "<span class='bk-side " + (up ? "bk-up" : "bk-down") + "'>" + (up ? "▲ Buy" : "▼ Sell") + "</span>" +
      (o.likely ? " <span class='bk-dim' title='Only one broker on each side (or one contract): the side is read from the price'>likely</span>"
                : " <span class='bk-dim' title='One broker on this side, several on the other: confirmed by the broker numbers'>by broker</span>");
  }
  function brokerCell(o) {
    if (o.broker == null) return "<span class='bk-dim'>-</span>";
    return "<b>" + esc(o.broker) + "</b> " + esc(o.broker_name || "");
  }
  function contractRange(o) {
    var a = String(o.contract_from), b = String(o.contract_to);
    return o.contracts > 1 ? esc(a) + " – " + esc(b.slice(-6)) : esc(a);
  }

  // ── full panel ──────────────────────────────────────────────────────────
  function panel(root, opts) {
    opts = opts || {};
    var st = { view: "company", scope: "all", min: 5000, sharesOnly: false, date: null,
               sort: null, dir: -1, open: {}, data: null, seen: 0, timer: null };
    root.classList.add("bk-root");
    root.innerHTML =
      "<div class='bk-toolbar'>" +
        "<div class='bk-seg' data-k='view'><button data-v='recent'>Recent orders</button><button data-v='company' class='on'>By company</button></div>" +
        "<div class='bk-seg' data-k='scope'><button data-v='all' class='on'>All</button><button data-v='held'>In portfolio</button><button data-v='others'>Others</button></div>" +
        "<label class='bk-lbl'>At least <select class='bk-min'>" + MIN_CHOICES.map(function (m) {
          return "<option value='" + m + "'" + (m === 5000 ? " selected" : "") + ">" + nf(m) + " kitta</option>";
        }).join("") + "</select></label>" +
        "<label class='bk-lbl'><input type='checkbox' class='bk-shares'> Shares only</label>" +
        "<span class='bk-status'></span>" +
        (opts.onClose ? "<button class='bk-btn bk-close'>Close</button>" : "") +
      "</div>" +
      "<div class='bk-body'><div class='bk-empty'>Loading…</div></div>" +
      "<div class='bk-note'>One order = the company's contracts with consecutive numbers stamped the same second, " +
      "kitta added up, or one large contract. Buying lifts the price as the order fills, selling lowers it; " +
      "<b>by broker</b> = the side is confirmed by the broker numbers (one broker on that side, several on the other). " +
      "<b>likely</b> = only one broker each side or one contract, so the side is read from the price. " +
      "<b>Of the day</b> = these orders' kitta as a share of all kitta the stock traded today. " +
      "NEPSE's floorsheet runs about a minute behind the trading.</div>";

    var body = root.querySelector(".bk-body"), status = root.querySelector(".bk-status");
    root.querySelectorAll(".bk-seg").forEach(function (seg) {
      seg.addEventListener("click", function (e) {
        var b = e.target.closest("button");
        if (!b) return;
        seg.querySelectorAll("button").forEach(function (x) { x.classList.toggle("on", x === b); });
        st[seg.dataset.k] = b.dataset.v;
        render();
      });
    });
    root.querySelector(".bk-min").addEventListener("change", function () { st.min = Number(this.value); load(); });
    root.querySelector(".bk-shares").addEventListener("change", function () { st.sharesOnly = this.checked; load(); });
    if (opts.onClose) root.querySelector(".bk-close").addEventListener("click", opts.onClose);

    function inScope(held) { return st.scope === "all" || (st.scope === "held") === !!held; }

    function load() {
      return fetchData(st).then(function (d) {
        if (!d.ok) { body.innerHTML = "<div class='bk-empty'>" + esc(d.reason || d.error || "No data") + "</div>"; return d; }
        if (!st.data || st.data.date !== d.date) st.seen = seenId(d.date);
        st.data = d;
        status.textContent = (d.live ? "Live · " : "Closed · ") + d.date + " · " + nf(d.contracts) + " contracts to " +
          (d.last_time || "-") + (d.source === "live" ? " · live capture" : " · official floorsheet") +
          (d.has_brokers ? "" : " · NEPSE hides broker numbers until the close: every side is “likely” for now");
        render();
        schedule(d.live);
        if (opts.onData) opts.onData(d);
        return d;
      }).catch(function () {
        body.innerHTML = "<div class='bk-empty'>Could not load bulk kitta.</div>";
        schedule(true);
      });
    }
    function schedule(live) {
      clearTimeout(st.timer);
      if (live) st.timer = setTimeout(function () { if (!document.hidden) load(); else schedule(true); }, REFRESH_MS);
    }
    function isNew(o) { return o.id > st.seen; }
    function newTag(o) { return isNew(o) ? " <span class='bk-new'>New</span>" : ""; }

    function head(cols) {
      return "<thead><tr>" + cols.map(function (c) {
        var on = st.sort === c[1];
        return "<th class='" + (c[2] || "") + (c[1] ? " bk-sortable" : "") + (on ? " bk-sorted" : "") + "'" +
          (c[1] ? " data-sort='" + c[1] + "'" : "") + ">" + c[0] + (on ? (st.dir < 0 ? " ▾" : " ▴") : "") + "</th>";
      }).join("") + "</tr></thead>";
    }
    function sorted(rows) {
      if (!st.sort) return rows;
      var k = st.sort;
      return rows.slice().sort(function (a, b) {
        var x = a[k], y = b[k];
        if (typeof x === "string" || typeof y === "string") return st.dir * String(x || "").localeCompare(String(y || ""));
        x = x == null ? -Infinity : x; y = y == null ? -Infinity : y;
        return st.dir * (x === y ? 0 : x < y ? -1 : 1);
      });
    }

    function render() {
      var d = st.data;
      if (!d) return;
      if (st.view === "recent") renderRecent(d); else renderCompanies(d);
      body.querySelectorAll("th.bk-sortable").forEach(function (th) {
        th.addEventListener("click", function () {
          var k = th.dataset.sort;
          st.dir = st.sort === k ? -st.dir : (k === "symbol" ? 1 : -1);
          st.sort = k;
          render();
        });
      });
    }

    function renderCompanies(d) {
      var rows = sorted(d.companies.filter(function (c) { return inScope(c.held); }));
      if (!rows.length) { body.innerHTML = "<div class='bk-empty'>No orders of " + nf(d.min_kitta) + "+ kitta" + (st.scope !== "all" ? " in this group" : "") + ".</div>"; return; }
      var cols = [["Company", "symbol", "l"], ["Signal", "net_kitta"], ["Buy kitta", "buy_kitta"], ["Orders", "buy_orders"],
                  ["Sale kitta", "sell_kitta"], ["Orders", "sell_orders"], ["Net kitta", "net_kitta"], ["Net amount", "net_amount"],
                  ["Of the day", "of_day"], ["Price", "price"], ["Change", "change"], ["Last", "last"]];
      var html = "<table class='bk-table'>" + head(cols) + "<tbody>";
      rows.forEach(function (c) {
        var anyNew = c.orders.some(isNew), open = !!st.open[c.symbol];
        var sig = c.signal ? "<span class='bk-signal " + (c.signal === "buy" ? "buy" : "sell") + (c.held ? " solid" : "") + "'>" +
          (c.signal === "buy" ? "▲ Buy" : "▼ Sell") + "</span>" : "<span class='bk-dim'>even</span>";
        html += "<tr class='bk-row" + (open ? " open" : "") + "' data-sym='" + esc(c.symbol) + "'>" +
          "<td class='l'><b>" + esc(c.symbol) + "</b>" + (c.held ? " <span class='bk-held'>Held</span>" : "") +
            (anyNew ? " <span class='bk-new'>New</span>" : "") + " <span class='bk-name' title='" + esc(c.name) + "'>" + esc(c.name) + "</span></td>" +
          "<td>" + sig + "</td>" +
          "<td>" + (c.buy_kitta ? nf(c.buy_kitta) : "-") + "</td><td>" + (c.buy_orders || "-") + "</td>" +
          "<td>" + (c.sell_kitta ? nf(c.sell_kitta) : "-") + "</td><td>" + (c.sell_orders || "-") + "</td>" +
          "<td class='" + tone(c.net_kitta) + "'><b>" + signed(c.net_kitta) + "</b></td>" +
          "<td>" + rs(c.net_amount) + "</td>" +
          "<td>" + (c.of_day == null ? "-" : Math.round(c.of_day) + "%") + "</td>" +
          "<td>" + px(c.price) + "</td><td class='" + tone(c.change) + "'>" + pct(c.change) + "</td>" +
          "<td>" + hm(c.last) + "</td></tr>";
        if (open) html += "<tr class='bk-detail'><td colspan='12'>" + orderTable(c.orders, false) + "</td></tr>";
      });
      body.innerHTML = html + "</tbody></table>";
      body.querySelectorAll("tr.bk-row").forEach(function (tr) {
        tr.addEventListener("click", function () { st.open[tr.dataset.sym] = !st.open[tr.dataset.sym]; render(); });
      });
    }

    function orderTable(orders, withCompany) {
      return "<table class='bk-table bk-orders'><thead><tr><th class='l'>Time</th>" +
        (withCompany ? "<th class='l'>Company</th>" : "") +
        "<th class='l'>Side</th><th>Kitta</th>" + (withCompany ? "" : "<th>Running net</th>") +
        "<th>Price from – to</th><th>Average</th><th>Amount</th><th>Contracts</th><th class='l'>Contract numbers</th><th class='l'>Broker</th></tr></thead><tbody>" +
        orders.map(function (o) {
          return "<tr><td class='l'>" + esc(o.time || "-") + newTag(o) + "</td>" +
            (withCompany ? "<td class='l'><b>" + esc(o.symbol) + "</b>" + (o.held ? " <span class='bk-held'>Held</span>" : "") +
              " <span class='bk-name'>" + esc(o.name) + "</span></td>" : "") +
            "<td class='l'>" + sideTag(o) + "</td><td><b>" + nf(o.kitta) + "</b></td>" +
            (withCompany ? "" : "<td class='" + tone(o.running_net) + "'>" + signed(o.running_net) + "</td>") +
            "<td>" + px(o.rate_from) + (o.rate_to !== o.rate_from ? " – " + px(o.rate_to) : "") + "</td>" +
            "<td>" + px(o.avg) + "</td><td>" + rs(o.amount) + "</td><td>" + o.contracts + "</td>" +
            "<td class='l bk-dim'>" + contractRange(o) + "</td><td class='l'>" + brokerCell(o) + "</td></tr>";
        }).join("") + "</tbody></table>";
    }

    function renderRecent(d) {
      var rows = d.recent.filter(function (o) { return inScope(o.held); });
      if (!rows.length) { body.innerHTML = "<div class='bk-empty'>No orders of " + nf(d.min_kitta) + "+ kitta" + (st.scope !== "all" ? " in this group" : "") + ".</div>"; return; }
      body.innerHTML = orderTable(rows, true);
    }

    function seeAll() { if (st.data && st.data.recent.length) markSeen(st.data.date, st.data.recent[0].id); }
    window.addEventListener("pagehide", seeAll);
    return { load: load, seeAll: seeAll, state: st };
  }

  // ── slim bar with ticker (My Portfolio) ─────────────────────────────────
  function bar(root) {
    root.classList.add("bk-bar-wrap");
    root.innerHTML =
      "<div class='bk-bar'>" +
        "<span class='bk-bell'>🔔</span><b class='bk-title'>Bulk kitta</b><span class='bk-bar-status'>Loading…</span>" +
        "<div class='bk-ticker'><div class='bk-track'></div></div>" +
        "<button class='bk-btn bk-pause' title='Pause the ticker'>⏸</button>" +
        "<button class='bk-btn bk-toggle'>Open</button>" +
      "</div><div class='bk-drop' hidden></div>";
    var drop = root.querySelector(".bk-drop"), track = root.querySelector(".bk-track"),
        toggle = root.querySelector(".bk-toggle"), pause = root.querySelector(".bk-pause"),
        statusEl = root.querySelector(".bk-bar-status"), p = null, timer = null;

    function setOpen(open) {
      drop.hidden = !open;
      toggle.textContent = open ? "Close" : "Open";
      if (open && !p) {
        p = panel(drop, { onClose: function () { setOpen(false); }, onData: fillTicker });
        p.load();
      } else if (!open && p) {
        p.seeAll();
      }
    }
    toggle.addEventListener("click", function () { setOpen(drop.hidden); });
    pause.addEventListener("click", function () {
      var paused = track.classList.toggle("paused");
      pause.textContent = paused ? "▶" : "⏸";
    });

    function fillTicker(d) {
      if (!d || !d.ok) { statusEl.textContent = "No data"; return; }
      statusEl.textContent = (d.live ? "Live, " : "Closed, ") + d.date + " " + hm(d.last_time);
      var items = d.recent.slice(0, 30).map(function (o) {
        var up = o.side === "buy";
        return "<span class='bk-chip " + (up ? "buy" : "sell") + "'>" + hm(o.time) + " <b>" + esc(o.symbol) + "</b> " +
          (up ? "▲ Buy " : "▼ Sell ") + "<b>" + nf(o.kitta) + "</b> kitta</span>";
      }).join("");
      track.innerHTML = items ? items + items : "<span class='bk-dim'>No big orders yet</span>";   // doubled for a seamless loop
      track.style.animationDuration = Math.max(30, d.recent.slice(0, 30).length * 4) + "s";
    }
    // While the panel is open it refreshes itself and feeds the ticker (onData),
    // so the bar only fetches when the panel is closed and the tab is visible.
    function tick() {
      clearTimeout(timer);
      timer = setTimeout(function () {
        if (drop.hidden && !document.hidden) poll(); else tick();
      }, REFRESH_MS);
    }
    function poll() {
      fetchData({ min: 5000, sharesOnly: false }).then(function (d) {
        fillTicker(d);
        if (d.live) tick();
      }).catch(function () { statusEl.textContent = "Unavailable"; tick(); });
    }
    poll();
    return { open: function () { setOpen(true); } };
  }

  window.BulkKitta = { panel: panel, bar: bar };
})();
