/* Bulk kitta — the day's big orders (services/bulk_orders.py, /floorsheet/api/bulk-kitta/).
 *
 *   BulkKitta.panel(el)   full view: Recent orders / By company, filters, order details
 *   BulkKitta.bar(el, o)  scrolling ticker strip with the panel below it; {fixed: true} keeps the
 *                         panel always open (Floorsheet tab), otherwise "Open" drops it down
 *
 * Both refresh every minute while the market is live. "New" = an order you have not
 * seen yet on this device (kept per trading day in localStorage).
 */
(function () {
  "use strict";
  var API = "/floorsheet/api/bulk-kitta/";
  var REFRESH_MS = 60000;
  var uid = 0;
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
    var st = { view: "company", sym: "", min: 5000, sharesOnly: false, date: null,
               sort: null, dir: -1, open: {}, data: null, seen: 0, timer: null };
    root.classList.add("bk-root");
    root.innerHTML =
      "<div class='bk-toolbar'>" +
        "<div class='bk-seg' data-k='view'><button data-v='recent'>Recent orders</button><button data-v='company' class='on'>By company</button></div>" +
        "<label class='bk-lbl'>At least <select class='bk-min'>" + MIN_CHOICES.map(function (m) {
          return "<option value='" + m + "'" + (m === 5000 ? " selected" : "") + ">" + nf(m) + " kitta</option>";
        }).join("") + "</select></label>" +
        "<span class='bk-pick'><input type='search' class='bk-sym' list='bk-syms-" + (++uid) + "' placeholder='Company…' " +
          "autocomplete='off' spellcheck='false' aria-label='Company'><datalist id='bk-syms-" + uid + "'></datalist></span>" +
        "<label class='bk-lbl'><input type='checkbox' class='bk-shares'> Shares only</label>" +
        (opts.onClose ? "<button class='bk-btn bk-close'>Close</button>" : "") +
      "</div>" +
      "<div class='bk-summary'></div>" +
      "<div class='bk-meta'><span class='bk-status'></span><span class='bk-hint'></span></div>" +
      "<div class='bk-body'><div class='bk-empty'>Loading…</div></div>" +
      "<div class='bk-note'>One order = the company's contracts with consecutive numbers stamped the same second, " +
      "kitta added up, or one large contract. Buying lifts the price as the order fills, selling lowers it; " +
      "<b>by broker</b> = the side is confirmed by the broker numbers (one broker on that side, several on the other). " +
      "<b>likely</b> = only one broker each side or one contract, so the side is read from the price. " +
      "<b>Of the day</b> = these orders' kitta as a share of all kitta the stock traded today. " +
      "NEPSE's floorsheet runs about a minute behind the trading.</div>";

    var body = root.querySelector(".bk-body"), status = root.querySelector(".bk-status"),
        summaryEl = root.querySelector(".bk-summary"), hint = root.querySelector(".bk-hint");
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
    var symInput = root.querySelector(".bk-sym"), symList = root.querySelector("datalist");
    symInput.addEventListener("input", function () {
      // Accept "NABIL" or a picked "NABIL · Nabil Bank Limited"; empty = every company.
      var v = this.value.split("·")[0].trim().toUpperCase();
      if (v === st.sym) return;
      if (v && st.data && !st.data.companies.some(function (c) { return c.symbol === v; })) return;
      st.sym = v;
      if (v) { this.value = v; st.open[v] = true; }
      render();
    });
    function pick(list) { return st.sym ? list.filter(function (x) { return x.symbol === st.sym; }) : list; }
    function fillPicker(d) {
      symList.innerHTML = d.companies.slice().sort(function (a, b) { return a.symbol.localeCompare(b.symbol); })
        .map(function (c) { return "<option value='" + esc(c.symbol + " · " + c.name) + "'></option>"; }).join("");
    }
    if (opts.onClose) root.querySelector(".bk-close").addEventListener("click", opts.onClose);


    function load() {
      return fetchData(st).then(function (d) {
        if (!d.ok) { body.innerHTML = "<div class='bk-empty'>" + esc(d.reason || d.error || "No data") + "</div>"; return d; }
        if (!st.data || st.data.date !== d.date) st.seen = seenId(d.date);
        st.data = d;
        fillPicker(d);
        status.innerHTML = "<span class='bk-dot" + (d.live ? " live" : "") + "'></span>" +
          (d.live ? "Live" : "Closed") + " · " + esc(d.date) + " · " + nf(d.contracts) + " contracts to " +
          esc(d.last_time || "-") + " · " + (d.source === "live" ? "live capture" : "official floorsheet");
        hint.innerHTML = d.has_brokers ? "" :
          "<span class='bk-pill' title='NEPSE hides the buyer and seller broker numbers during trading. " +
          "Until the close every side is read from the price, so it is marked “likely”.'>ⓘ Sides are “likely” until the close</span>";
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
    function emptyText(d) {
      var msg = !d.contracts
        ? "Market open: no trades captured yet for " + esc(d.date) + ". The 10:45 pre-open trades show up within a minute or two."
        : "No orders of " + nf(d.min_kitta) + "+ kitta" + (st.sym ? " for " + esc(st.sym) : "") + (d.live ? " yet today." : ".");
      return "<div class='bk-empty'>" + msg + "</div>";
    }
    function isNew(o) { return o.id > st.seen; }
    function newTag(o) { return isNew(o) ? " <span class='bk-new'>New</span>" : ""; }

    function head(cols) {
      return "<thead><tr>" + cols.map(function (c) {
        var on = !!c[1] && st.sort === c[1];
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
      renderSummary(d);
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

    function renderSummary(d) {
      var rows = pick(d.companies);
      var t = { bk: 0, sk: 0, ba: 0, sa: 0, bo: 0, so: 0 };
      rows.forEach(function (c) {
        t.bk += c.buy_kitta; t.sk += c.sell_kitta; t.ba += c.buy_amount; t.sa += c.sell_amount;
        t.bo += c.buy_orders; t.so += c.sell_orders;
      });
      var money = t.ba + t.sa, bp = money ? Math.round(100 * t.ba / money) : 50;
      function top(sign) {
        var r = rows.filter(function (c) { return sign * c.net_amount > 0; })
                    .sort(function (a, b) { return sign * (b.net_amount - a.net_amount); })[0];
        return r ? card(sign > 0 ? "Most bought" : "Most sold", esc(r.symbol),
                        "<span class='" + tone(r.net_amount) + "'>" + rs(r.net_amount) + "</span> · " + signed(r.net_kitta) + " kitta")
                 : card(sign > 0 ? "Most bought" : "Most sold", "<span class='bk-dim'>none</span>", "");
      }
      var net = t.ba - t.sa;
      summaryEl.innerHTML =
        card("Big orders", nf(t.bo + t.so) + " <small>in " + rows.length + " cos</small>", t.bo + " buy · " + t.so + " sell") +
        card("Bought", "<span class='bk-up'>" + nf(t.bk) + "</span> <small>kitta</small>", rs(t.ba)) +
        card("Sold", "<span class='bk-down'>" + nf(t.sk) + "</span> <small>kitta</small>", rs(t.sa)) +
        "<div class='bk-card bk-card-wide'><div class='bk-card-k'>Money split</div>" +
          "<div class='bk-split'><i class='b' style='width:" + bp + "%'></i><i class='s' style='width:" + (100 - bp) + "%'></i></div>" +
          "<div class='bk-card-sub'><span class='bk-up'>" + bp + "% buy</span> · <span class='bk-down'>" + (100 - bp) + "% sell</span>" +
          " · net <b class='" + tone(net) + "'>" + rs(net) + "</b></div></div>" +
        top(1) + top(-1);
    }
    function card(k, v, sub) {
      return "<div class='bk-card'><div class='bk-card-k'>" + k + "</div><div class='bk-card-v'>" + v + "</div>" +
        (sub ? "<div class='bk-card-sub'>" + sub + "</div>" : "") + "</div>";
    }

    function kittaCell(k, n) {
      return k ? "<b>" + nf(k) + "</b><small class='bk-dim'>" + n + (n === 1 ? " order" : " orders") + "</small>" : "<span class='bk-dim'>-</span>";
    }
    function pressure(c, max) {
      var s = max ? 100 * c.sell_kitta / max : 0, b = max ? 100 * c.buy_kitta / max : 0;
      return "<div class='bk-press' title='Sold " + nf(c.sell_kitta) + " · Bought " + nf(c.buy_kitta) + " kitta'>" +
        "<span class='bk-half l'><i style='width:" + s + "%'></i></span><span class='bk-half r'><i style='width:" + b + "%'></i></span></div>";
    }

    function renderCompanies(d) {
      var rows = sorted(pick(d.companies));
      if (!rows.length) { body.innerHTML = emptyText(d); return; }
      var max = 0;
      rows.forEach(function (c) { max = Math.max(max, c.buy_kitta, c.sell_kitta); });
      var cols = [["Company", "symbol", "l"], ["Signal", "net_kitta", "c"], ["Sold", "sell_kitta"],
                  ["<span class='bk-down'>Sell</span> · Pressure · <span class='bk-up'>Buy</span>", null, "c"], ["Bought", "buy_kitta", "l"],
                  ["Net kitta", "net_kitta"], ["Net amount", "net_amount"], ["Of the day", "of_day"],
                  ["Price", "price"], ["Change", "change"], ["Last", "last"]];
      var html = "<table class='bk-table bk-companies'>" + head(cols) + "<tbody>";
      rows.forEach(function (c) {
        var anyNew = c.orders.some(isNew), open = !!st.open[c.symbol];
        var sig = c.signal ? "<span class='bk-signal " + (c.signal === "buy" ? "buy" : "sell") + (c.held ? " solid" : "") + "'>" +
          (c.signal === "buy" ? "▲ Buy" : "▼ Sell") + "</span>" : "<span class='bk-dim'>even</span>";
        html += "<tr class='bk-row" + (open ? " open" : "") + "' data-sym='" + esc(c.symbol) + "'>" +
          "<td class='l'><span class='bk-caret'>" + (open ? "▾" : "▸") + "</span><b class='bk-sym'>" + esc(c.symbol) + "</b>" +
            (c.held ? "<span class='bk-held'>Held</span>" : "") + (anyNew ? "<span class='bk-new'>New</span>" : "") +
            "<small class='bk-name' title='" + esc(c.name) + "'>" + esc(c.name) + "</small></td>" +
          "<td class='c'>" + sig + "</td>" +
          "<td class='bk-k'>" + kittaCell(c.sell_kitta, c.sell_orders) + "</td>" +
          "<td class='c'>" + pressure(c, max) + "</td>" +
          "<td class='l bk-k'>" + kittaCell(c.buy_kitta, c.buy_orders) + "</td>" +
          "<td class='" + tone(c.net_kitta) + "'><b>" + signed(c.net_kitta) + "</b></td>" +
          "<td class='" + tone(c.net_amount) + "'>" + rs(c.net_amount) + "</td>" +
          "<td>" + (c.of_day == null ? "-" : "<span class='bk-ofday'><i style='width:" + Math.min(100, c.of_day) + "%'></i></span>" + Math.round(c.of_day) + "%") + "</td>" +
          "<td>" + px(c.price) + "</td><td class='" + tone(c.change) + "'>" + pct(c.change) + "</td>" +
          "<td class='bk-dim'>" + hm(c.last) + "</td></tr>";
        if (open) html += "<tr class='bk-detail'><td colspan='11'>" + orderTable(c.orders, false) + "</td></tr>";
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
          return "<tr class='bk-o " + (o.side === "buy" ? "buy" : "sell") + "'><td class='l'>" + esc(o.time || "-") + newTag(o) + "</td>" +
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
      var rows = pick(d.recent);
      if (!rows.length) { body.innerHTML = emptyText(d); return; }
      body.innerHTML = orderTable(rows, true);
    }

    function seeAll() { if (st.data && st.data.recent.length) markSeen(st.data.date, st.data.recent[0].id); }
    window.addEventListener("pagehide", seeAll);
    return { load: load, seeAll: seeAll, state: st };
  }

  // ── ticker strip + panel (Floorsheet → Bulk Kitta tab) ─────────────────
  function bar(root, opts) {
    opts = opts || {};
    root.classList.add("bk-bar-wrap");
    root.innerHTML =
      "<div class='bk-bar'>" +
        "<b class='bk-title'>Bulk kitta</b><span class='bk-bar-status'>Loading…</span>" +
        "<div class='bk-ticker'><div class='bk-track'></div></div>" +
        "<button class='bk-btn bk-pause' title='Pause the ticker'>⏸</button>" +
        (opts.fixed ? "" : "<button class='bk-btn bk-toggle'>Open</button>") +
      "</div><div class='bk-drop' hidden></div>";
    if (opts.fixed) root.classList.add("bk-fixed");
    var drop = root.querySelector(".bk-drop"), track = root.querySelector(".bk-track"),
        toggle = root.querySelector(".bk-toggle"), pause = root.querySelector(".bk-pause"),
        statusEl = root.querySelector(".bk-bar-status"), p = null, timer = null;

    function setOpen(open) {
      drop.hidden = !open;
      if (toggle) toggle.textContent = open ? "Close" : "Open";
      if (open && !p) {
        p = panel(drop, { onClose: opts.fixed ? null : function () { setOpen(false); }, onData: fillTicker });
        p.load();
      } else if (!open && p) {
        p.seeAll();
      }
    }
    if (toggle) toggle.addEventListener("click", function () { setOpen(drop.hidden); });
    pause.addEventListener("click", function () {
      var paused = track.classList.toggle("paused");
      pause.textContent = paused ? "▶" : "⏸";
    });

    function fillTicker(d) {
      if (!d || !d.ok) { statusEl.textContent = "No data"; return; }
      statusEl.innerHTML = "<span class='bk-dot" + (d.live ? " live" : "") + "'></span>" + (d.live ? "Live " : "Closed ") + esc(hm(d.last_time));
      var items = d.recent.slice(0, 30).map(function (o) {
        var up = o.side === "buy";
        return "<span class='bk-chip " + (up ? "buy" : "sell") + "'><span class='bk-dim'>" + hm(o.time) + "</span> <b>" + esc(o.symbol) + "</b> " +
          (up ? "▲ " : "▼ ") + "<b>" + nf(o.kitta) + "</b></span>";
      }).join("");
      // Live: doubled for a seamless scrolling loop. After the close (15:00) nothing new
      // arrives, so the strip stops: each order once, scrollable by hand.
      root.classList.toggle("bk-still", !d.live);
      track.innerHTML = !items ? "<span class='bk-dim'>No big orders yet</span>" : d.live ? items + items : items;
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
    if (opts.fixed) setOpen(true); else poll();
    return { open: function () { setOpen(true); } };
  }

  window.BulkKitta = { panel: panel, bar: bar };
})();
