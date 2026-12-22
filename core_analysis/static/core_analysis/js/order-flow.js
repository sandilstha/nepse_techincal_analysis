/* Order Flow board (/order-flow/). Data: services/order_flow.py via data-api. */
(function () {
  "use strict";
  var root = document.getElementById("orderFlow");
  if (!root) return;
  var $ = function (id) { return document.getElementById(id); };
  var state = { data: null, tf: 15, sector: "", pinned: null, hover: null, details: {}, timer: null, bySym: {} };

  // ── helpers ───────────────────────────────────────────────────────────
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; }); }
  function css(name) { return getComputedStyle(root).getPropertyValue(name).trim(); }
  function pct(v, d) { return v == null ? "–" : (v > 0 ? "+" : "") + v.toFixed(d == null ? 2 : d) + "%"; }
  function num(v, d) { return v == null ? "–" : Number(v).toLocaleString("en-IN", { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 }); }
  function rs(v) { return v == null ? "–" : Number(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function compact(v) {
    if (v == null) return "–";
    var a = Math.abs(v);
    if (a >= 1e9) return (v / 1e9).toFixed(2) + " Ar";
    if (a >= 1e7) return (v / 1e7).toFixed(2) + " Cr";
    if (a >= 1e5) return (v / 1e5).toFixed(2) + " L";
    if (a >= 1e3) return (v / 1e3).toFixed(1) + "K";
    return String(Math.round(v));
  }
  var LABEL = { long: "Long build-up", short: "Short build-up", rise: "Low-volume rise", fall: "Low-volume fall", flat: "Unchanged" };
  function sideClass(s) { return s.label === "long" ? "long" : s.label === "short" ? "short" : "weak"; }

  // ── load ──────────────────────────────────────────────────────────────
  function load(quiet) {
    clearTimeout(state.timer);
    if (!quiet) $("ofStatus").textContent = "Loading…";
    fetch(root.dataset.api + "?tf=" + state.tf, { headers: { "X-Requested-With": "XMLHttpRequest" } })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) { $("ofStatus").textContent = d.reason || "No data"; return; }
        state.data = d;
        state.bySym = {};
        d.stocks.forEach(function (s) { state.bySym[s.symbol] = s; });
        Object.keys(d.details || {}).forEach(function (k) { state.details[k + "|" + d.tf + "|" + d.date] = d.details[k]; });
        renderAll();
        if (d.live) state.timer = setTimeout(function () { load(true); }, 30000);
      })
      .catch(function () { $("ofStatus").textContent = "Could not load the board"; });
  }

  function renderAll() {
    renderBar();
    renderSectors();
    renderRace();
    renderLists();
    renderCards();
  }

  // ── top bar ───────────────────────────────────────────────────────────
  function renderBar() {
    var d = state.data, st = $("ofStatus");
    st.classList.toggle("live", !!d.live);
    st.textContent = d.live ? "Live · trades to " + d.last_time : "Closed · session " + d.date + " to " + d.last_time;
    var ix = d.index, t = d.totals;
    var cls = ix ? (ix.chg >= 0 ? "of-up-t" : "of-down-t") : "";
    $("ofStats").innerHTML =
      '<div><dt>NEPSE</dt><dd>' + (ix ? num(ix.value, 2) + ' <small class="' + cls + '">' + (ix.chg > 0 ? "+" : "") + ix.chg.toFixed(2) + " (" + pct(ix.pct) + ")</small>" : "–") + "</dd></div>" +
      "<div><dt>Turnover Rs</dt><dd>" + compact(t.turnover) + "</dd></div>" +
      "<div><dt>Shares</dt><dd>" + num(t.shares) + "</dd></div>" +
      "<div><dt>Transactions</dt><dd>" + num(t.trades) + "</dd></div>" +
      "<div><dt>Scrips</dt><dd>" + num(t.scrips) + "</dd></div>";
    var sel = $("ofSector"), keep = state.sector;
    if (sel.options.length <= 1) {
      d.sectors.map(function (s) { return s.sector; }).sort().forEach(function (s) {
        var o = document.createElement("option"); o.value = s; o.textContent = s; sel.appendChild(o);
      });
    }
    sel.value = keep;
    var dl = $("ofSyms");
    if (!dl.options.length) {
      d.stocks.slice().sort(function (a, b) { return a.symbol < b.symbol ? -1 : 1; }).forEach(function (s) {
        var o = document.createElement("option"); o.value = s.symbol; o.label = s.name; dl.appendChild(o);
      });
    }
    $("ofFind").placeholder = "Search " + d.stocks.length + " stocks";
    $("ofFoot").textContent = "From " + (d.source === "live" ? "the live floorsheet" : "the official floorsheet") +
      " of " + d.date + ". Change is against the previous close; volume against each stock's normal volume by this time of day. " +
      "Setups use " + d.tf + "-minute bars of the previous session and today. A reading of the tape, not advice.";
  }

  function visible() {
    return state.data.stocks.filter(function (s) { return !state.sector || s.sector === state.sector; });
  }

  // ── sectors ───────────────────────────────────────────────────────────
  function renderSectors() {
    var rows = state.data.sectors, max = Math.max.apply(null, rows.map(function (r) { return Math.abs(r.chg); }).concat([0.25]));
    $("ofSectors").innerHTML = rows.map(function (r) {
      var w = Math.abs(r.chg) / max * 50, pos = r.chg >= 0;
      var bar = '<i style="' + (pos ? "left:50%" : "right:50%") + ";width:" + w.toFixed(1) + "%;background:var(" + (pos ? "--up" : "--down") + ')"></i>';
      return '<button type="button" class="of-sec' + (state.sector === r.sector ? " on" : "") + '" data-sec="' + esc(r.sector) + '" title="' +
        r.up + " up, " + r.down + " down of " + r.n + '"><span>' + esc(r.sector) + '</span><span class="of-sec-bar">' + bar +
        '</span><span class="of-sec-v ' + (pos ? "of-up-t" : "of-down-t") + '">' + pct(r.chg) + "</span></button>";
    }).join("");
  }

  // ── session paths (canvas) ────────────────────────────────────────────
  var race = { geo: null };
  function renderRace() {
    var cv = $("ofRace"), d = state.data, list = visible();
    var up = list.filter(function (s) { return s.dir > 0; }).length, down = list.filter(function (s) { return s.dir < 0; }).length;
    $("ofUp").textContent = up; $("ofDown").textContent = down;
    $("ofSessTitle").textContent = (state.sector || "Every stock") + ": change from previous close, 11:00–15:00";
    var dpr = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight;
    cv.width = W * dpr; cv.height = H * dpr;
    var g = cv.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, W, H);
    var n = 49;                                   // 11:00 .. 15:00 every 5 minutes
    var vals = [];
    list.forEach(function (s) { (d.paths[s.symbol] || []).forEach(function (v) { if (v != null) vals.push(Math.abs(v)); }); });
    vals.sort(function (a, b) { return a - b; });
    var lim = Math.min(10, Math.max(1, vals.length ? vals[Math.floor(vals.length * 0.985)] : 1));
    lim = Math.ceil(lim * 2) / 2;
    var L = 34, R = Math.round(W * 0.2) + 14, T = 8, B = 20;
    var pw = W - L - R, ph = H - T - B;
    var X = function (i) { return L + i / (n - 1) * pw; };
    var Y = function (v) { return T + (lim - Math.max(-lim, Math.min(lim, v))) / (2 * lim) * ph; };
    race.geo = { X: X, Y: Y, L: L, pw: pw, n: n, list: list, lim: lim, T: T, ph: ph };
    var ink2 = css("--ink-3") || "#6f88ad", line = css("--line") || "#17345c", upC = css("--up") || "#14e7a0", dnC = css("--down") || "#ff6e72";
    // grid
    g.font = "600 10px Manrope, sans-serif"; g.fillStyle = ink2; g.strokeStyle = line; g.lineWidth = 1;
    var step = lim > 4 ? 2 : lim > 2 ? 1 : 0.5;
    g.textAlign = "right"; g.textBaseline = "middle";
    for (var v = -Math.floor(lim / step) * step; v <= lim + 1e-9; v += step) {
      g.globalAlpha = v === 0 ? 0.9 : 0.35;
      g.beginPath(); g.moveTo(L, Y(v)); g.lineTo(L + pw, Y(v)); g.stroke();
      g.globalAlpha = 1; g.fillText((v > 0 ? "+" : "") + v + "%", L - 4, Y(v));
    }
    g.textAlign = "center"; g.textBaseline = "top";
    ["11:00", "12:00", "13:00", "14:00", "15:00"].forEach(function (t, k) { g.fillText(t, X(k * 12), T + ph + 5); });
    // paths
    g.lineWidth = 1; g.globalAlpha = list.length > 120 ? 0.22 : 0.4;
    list.forEach(function (s) {
      var p = d.paths[s.symbol]; if (!p) return;
      g.strokeStyle = s.chg >= 0 ? upC : dnC;
      g.beginPath(); var on = false;
      p.forEach(function (v, i) { if (v == null) return; if (!on) { g.moveTo(X(i), Y(v)); on = true; } else g.lineTo(X(i), Y(v)); });
      g.stroke();
    });
    g.globalAlpha = 1;
    // median path
    var med = [];
    for (var i = 0; i < n; i++) {
      var col = [];
      list.forEach(function (s) { var p = d.paths[s.symbol]; if (p && p[i] != null) col.push(p[i]); });
      if (!col.length) break;
      col.sort(function (a, b) { return a - b; });
      med.push(col[Math.floor(col.length / 2)]);
    }
    g.strokeStyle = css("--ink-1") || "#edf4ff"; g.lineWidth = 2;
    g.beginPath(); med.forEach(function (v, i) { if (i) g.lineTo(X(i), Y(v)); else g.moveTo(X(i), Y(v)); }); g.stroke();
    if (med.length) {
      g.fillStyle = g.strokeStyle; g.textAlign = "left"; g.textBaseline = "bottom";
      g.fillText("median " + pct(med[med.length - 1]), X(med.length - 1) + 4 > L + pw - 60 ? L + pw - 70 : X(med.length - 1) + 4, Y(med[med.length - 1]) - 3);
    }
    // highlighted stock
    var hl = state.hover || state.pinned;
    if (hl && d.paths[hl]) {
      var s0 = state.bySym[hl];
      g.strokeStyle = css("--accent") || "#12d39a"; g.lineWidth = 2.5;
      g.beginPath(); var on2 = false;
      d.paths[hl].forEach(function (v, i) { if (v == null) return; if (!on2) { g.moveTo(X(i), Y(v)); on2 = true; } else g.lineTo(X(i), Y(v)); });
      g.stroke();
      if (s0) { g.fillStyle = g.strokeStyle; g.textAlign = "left"; g.textBaseline = "middle"; g.font = "800 11px Manrope, sans-serif";
        var lp = d.paths[hl], li = lp.length - 1; g.fillText(hl, Math.min(X(li) + 5, L + pw - 40), Y(lp[li]) - 9); }
    }
    // distribution of the current change (right)
    var hx = L + pw + 14, hw = W - hx - 4, bin = lim > 4 ? 1 : 0.5, bins = {};
    list.forEach(function (s) { var k = Math.max(-lim, Math.min(lim - 1e-9, s.chg)); k = Math.floor(k / bin) * bin; bins[k] = (bins[k] || 0) + 1; });
    var mx = Math.max.apply(null, Object.keys(bins).map(function (k) { return bins[k]; }).concat([1]));
    g.textAlign = "left"; g.textBaseline = "middle"; g.font = "600 9px Manrope, sans-serif";
    Object.keys(bins).forEach(function (k) {
      var lo = Number(k), y0 = Y(lo + bin), y1 = Y(lo), h = Math.max(1, y1 - y0 - 2), w = bins[k] / mx * (hw - 22);
      g.fillStyle = lo >= 0 ? upC : dnC; g.globalAlpha = 0.75;
      g.fillRect(hx, y0 + 1, Math.max(1, w), h);
      g.globalAlpha = 1; g.fillStyle = ink2; if (h > 7) g.fillText(bins[k], hx + w + 3, y0 + 1 + h / 2);
    });
    g.strokeStyle = line; g.beginPath(); g.moveTo(hx, T); g.lineTo(hx, T + ph); g.stroke();
  }

  function raceHover(e) {
    var geo = race.geo; if (!geo) return;
    var r = $("ofRace").getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
    var i = Math.round((x - geo.L) / geo.pw * (geo.n - 1));
    var tip = $("ofRaceTip");
    if (i < 0 || i >= geo.n) { tip.hidden = true; if (state.hover) { state.hover = null; renderRace(); } return; }
    var best = null, bd = 14;
    geo.list.forEach(function (s) {
      var p = state.data.paths[s.symbol]; if (!p || p[i] == null) return;
      var dd = Math.abs(geo.Y(p[i]) - y); if (dd < bd) { bd = dd; best = s; }
    });
    if (!best) { tip.hidden = true; if (state.hover) { state.hover = null; renderRace(); } return; }
    var m = 11 * 60 + i * 5, v = state.data.paths[best.symbol][i];
    tip.innerHTML = "<b>" + esc(best.symbol) + '</b> <span class="' + (v >= 0 ? "of-up-t" : "of-down-t") + '">' + pct(v) + "</span> at " +
      String(Math.floor(m / 60)).padStart(2, "0") + ":" + String(m % 60).padStart(2, "0") + "<br>now " + pct(best.chg) + " · " + esc(best.sector);
    tip.hidden = false;
    tip.style.left = Math.min(x + 12, r.width - tip.offsetWidth - 4) + "px";
    tip.style.top = Math.max(0, y - 40) + "px";
    if (state.hover !== best.symbol) { state.hover = best.symbol; renderRace(); }
  }

  // ── ranked tiles ──────────────────────────────────────────────────────
  function ranked(dir) {
    return visible().filter(function (s) { return s.tradable && s.dir === dir; })
      .sort(function (a, b) { return b.score - a.score || Math.abs(b.chg) - Math.abs(a.chg); }).slice(0, 20);
  }

  function sparkSvg(vals, h, color) {
    if (!vals || vals.length < 2) return '<svg viewBox="0 0 100 ' + h + '" preserveAspectRatio="none"></svg>';
    var mn = Math.min.apply(null, vals), mx = Math.max.apply(null, vals), r = mx - mn || 1;
    var pts = vals.map(function (v, i) { return (i / (vals.length - 1) * 100).toFixed(1) + "," + (h - 2 - (v - mn) / r * (h - 4)).toFixed(1); });
    var last = pts[pts.length - 1].split(",");
    return '<svg viewBox="0 0 100 ' + h + '" preserveAspectRatio="none" aria-hidden="true"><polyline points="' + pts.join(" ") +
      '" fill="none" stroke="' + color + '" stroke-width="1.6" vector-effect="non-scaling-stroke"/><circle cx="' + last[0] + '" cy="' + last[1] + '" r="2" fill="' + color + '"/></svg>';
  }

  function volSvg(vols, h, color) {
    if (!vols || !vols.length) return '<svg viewBox="0 0 100 ' + h + '"></svg>';
    var mx = Math.max.apply(null, vols) || 1, w = 100 / vols.length;
    return '<svg viewBox="0 0 100 ' + h + '" preserveAspectRatio="none" aria-hidden="true">' + vols.map(function (v, i) {
      var bh = Math.max(1, v / mx * h); return '<rect x="' + (i * w + w * 0.12).toFixed(2) + '" y="' + (h - bh).toFixed(2) + '" width="' + (w * 0.76).toFixed(2) + '" height="' + bh.toFixed(2) + '" fill="' + color + '" opacity="' + (0.45 + 0.55 * v / mx).toFixed(2) + '"/>';
    }).join("") + "</svg>";
  }

  function dots(s) {
    return '<span class="of-dots" title="' + ["VWAP side", "day range", "volume 1.5x", "20-day level", "structure break"].map(function (t, k) { return (s.checks[k] ? "✓ " : "· ") + t; }).join("\n") + '">' +
      s.checks.map(function (c) { return '<i class="' + (c ? "on" : "") + '"></i>'; }).join("") + "</span>";
  }

  function tile(s, rank, size) {
    var col = s.chg >= 0 ? "var(--up)" : "var(--down)", cls = sideClass(s);
    var body = size === "s" ? volSvg(s.vols, 16, col)
      : size === "m" ? sparkSvg(s.spark, 44, col)
      : volSvg(s.vols, 96, col);
    return '<button type="button" class="of-tile ' + size + " " + cls + (state.pinned === s.symbol ? " sel" : "") + '" data-sym="' + esc(s.symbol) + '" title="' +
      esc(s.name) + " · score " + s.score + " · vol " + (s.vol_x == null ? "–" : s.vol_x + "x") + ' normal">' +
      '<span class="of-t-top"><span class="of-t-sym">' + esc(s.symbol) + '</span><span class="of-t-rank">' + String(rank).padStart(2, "0") + "</span></span>" +
      '<span class="of-t-top"><span class="of-t-chg ' + (s.chg >= 0 ? "of-up-t" : "of-down-t") + '">' + pct(s.chg) + "</span>" +
      (size === "l" ? '<span class="of-t-rank" style="border:0">' + rs(s.price) + "</span>" : "") + "</span>" +
      '<span class="of-t-lab ' + s.label + '">' + LABEL[s.label] + (size !== "s" ? dots(s) : "") + "</span>" + body + "</button>";
  }

  function renderList(el, dir) {
    var rows = ranked(dir), box = el.querySelector(".of-tiles");
    if (!rows.length) { box.innerHTML = '<p class="of-empty">No ' + (dir > 0 ? "rising" : "falling") + " stocks with Rs 10 lakh traded" + (state.sector ? " in " + esc(state.sector) : "") + ".</p>"; return; }
    var total = visible().filter(function (s) { return s.dir === dir; }).length;
    var small1 = rows.slice(7, 14), small2 = rows.slice(14, 20), med = rows.slice(3, 7), big = rows.slice(0, 3);
    var colHtml = function (arr, start, size) { return '<div class="of-col">' + arr.map(function (s, k) { return tile(s, start + k, size); }).join("") + "</div>"; };
    var more = total - rows.length;
    box.innerHTML = colHtml(small1, 8, "s") +
      '<div class="of-col">' + small2.map(function (s, k) { return tile(s, 15 + k, "s"); }).join("") +
      (more > 0 ? '<div class="of-more">+' + more + " more " + (dir > 0 ? "up" : "down") + "<br>search to open</div>" : "") + "</div>" +
      colHtml(med, 4, "m") + colHtml(big, 1, "l");
  }

  function renderLists() {
    renderList($("ofLongs"), 1);
    renderList($("ofShorts"), -1);
  }

  // ── setup cards ───────────────────────────────────────────────────────
  function getDetail(sym) {
    var d = state.data, key = sym + "|" + d.tf + "|" + d.date;
    if (state.details[key]) return Promise.resolve(state.details[key]);
    return fetch(root.dataset.stockApi + "?symbol=" + encodeURIComponent(sym) + "&tf=" + d.tf + "&date=" + d.date)
      .then(function (r) { return r.json(); })
      .then(function (x) { if (x.ok) { state.details[key] = x; return x; } return null; })
      .catch(function () { return null; });
  }

  function ring(score, dir) {
    var c = 2 * Math.PI * 14, col = dir > 0 ? "var(--up)" : dir < 0 ? "var(--down)" : "var(--ink-3)";
    return '<svg class="of-ring" viewBox="0 0 34 34" role="img" aria-label="Score ' + score + '"><circle cx="17" cy="17" r="14" fill="none" stroke="var(--line)" stroke-width="3"/>' +
      '<circle cx="17" cy="17" r="14" fill="none" stroke="' + col + '" stroke-width="3" stroke-linecap="round" stroke-dasharray="' + (c * score / 100).toFixed(1) + " " + c.toFixed(1) +
      '" transform="rotate(-90 17 17)"/><text x="17" y="21" text-anchor="middle" style="font:800 10px Manrope,sans-serif;fill:var(--ink-1)">' + score + "</text></svg>";
  }

  function chartSvg(dt, s, W) {
    var bars = dt.bars; if (!bars.length) return "";
    W = Math.max(260, Math.round(W || 420));
    var H = 124, padR = 64, cw = (W - padR) / bars.length;
    var lo = Infinity, hi = -Infinity;
    bars.forEach(function (b) { lo = Math.min(lo, b[3]); hi = Math.max(hi, b[2]); });
    var span = hi - lo || hi * 0.01 || 1;
    var levels = [];
    if (dt.pivots) ["R1", "R2", "S1", "S2"].forEach(function (k) { var v = dt.pivots[k]; if (v > lo - span * 0.6 && v < hi + span * 0.6) levels.push([k, v]); });
    levels.forEach(function (l) { lo = Math.min(lo, l[1]); hi = Math.max(hi, l[1]); });
    span = hi - lo || 1; lo -= span * 0.06; hi += span * 0.06;
    var Y = function (v) { return ((hi - v) / (hi - lo) * (H - 4) + 2).toFixed(1); };
    var out = '<svg class="of-chart" viewBox="0 0 ' + W + " " + H + '" width="' + W + '" height="' + H + '" role="img" aria-label="' + esc(dt.symbol) + " " + dt.tf + '-minute candles">';
    if (dt.split) out += '<rect class="prevbg" x="0" y="0" width="' + (dt.split * cw).toFixed(1) + '" height="' + H + '"/><text x="3" y="10">prev</text>';
    if (dt.ob) {
      var x0 = (dt.ob.i * cw).toFixed(1);
      out += '<rect class="ob ' + (dt.ob.dir > 0 ? "up" : "dn") + '" x="' + x0 + '" y="' + Y(dt.ob.hi) + '" width="' + (W - padR - x0).toFixed(1) + '" height="' + Math.max(1.5, Y(dt.ob.lo) - Y(dt.ob.hi)).toFixed(1) + '"/>' +
        '<text x="' + (Number(x0) + 2) + '" y="' + (Number(Y(dt.ob.hi)) - 2) + '">OB</text>';
    }
    levels.forEach(function (l) {
      var cls = l[0][0] === "R" ? "dn" : "up";
      out += '<line class="lvl ' + cls + '" x1="0" x2="' + (W - padR) + '" y1="' + Y(l[1]) + '" y2="' + Y(l[1]) + '" stroke-dasharray="2 3"/><text x="' + (W - padR + 3) + '" y="' + (Number(Y(l[1])) + 3) + '">' + l[0] + " " + l[1].toFixed(1) + "</text>";
    });
    bars.forEach(function (b, i) {
      var up = b[4] >= b[1], cls = up ? "up" : "dn", x = i * cw + cw / 2, bw = Math.max(1.2, cw * 0.62);
      var y1 = Y(Math.max(b[1], b[4])), y2 = Y(Math.min(b[1], b[4]));
      out += '<line class="wick ' + cls + '" x1="' + x.toFixed(1) + '" x2="' + x.toFixed(1) + '" y1="' + Y(b[2]) + '" y2="' + Y(b[3]) + '"/>' +
        '<rect class="' + cls + '" x="' + (x - bw / 2).toFixed(1) + '" y="' + y1 + '" width="' + bw.toFixed(1) + '" height="' + Math.max(1, y2 - y1).toFixed(1) + '"/>';
    });
    if (dt.vwap) out += '<line class="vwap" x1="' + (dt.split * cw).toFixed(1) + '" x2="' + (W - padR) + '" y1="' + Y(dt.vwap) + '" y2="' + Y(dt.vwap) + '"/>';
    var stack = {};
    (dt.events || []).forEach(function (e) {
      if (e.i >= bars.length) return;
      var k = e.i + (e.dir > 0 ? "b" : "t"), n = stack[k] = (stack[k] || 0) + 1;
      var x = e.i * cw + cw / 2, b = bars[e.i], y = e.dir > 0 ? Number(Y(b[3])) + 9 * n : Number(Y(b[2])) - 3 - 9 * (n - 1);
      out += '<text class="evt" x="' + x.toFixed(1) + '" y="' + Math.min(H - 1, Math.max(8, y)) + '" text-anchor="middle">' + e.kind + "</text>";
    });
    var last = bars[bars.length - 1][4];
    out += '<text x="' + (W - padR + 3) + '" y="' + (Number(Y(last)) + 3) + '" style="fill:var(--ink-1);font-weight:800">' + last.toFixed(1) + "</text></svg>";
    return out;
  }

  function card(s, dt, pinned, width) {
    var cls = s.dir > 0 ? "long" : s.dir < 0 ? "short" : "";
    var chips = ["SWEEP", "CHoCH", "OB", "RETEST", "BOS"].map(function (k) { return '<span class="of-chip' + (dt && dt.flags[k] ? " on" : "") + '">' + k + "</span>"; }).join("");
    var h = '<article class="of-card ' + cls + (pinned ? " pinned" : "") + '" data-sym="' + esc(s.symbol) + '">' +
      (pinned ? '<button type="button" class="of-c-close" data-unpin aria-label="Close">×</button>' : "") +
      '<div class="of-c-row"><div>' +
      '<div class="of-c-id"><a class="of-c-sym" href="' + root.dataset.stockPage.replace(/\/$/, "") + "/" + encodeURIComponent(s.symbol) + '/">' + esc(s.symbol) + '</a><span class="of-c-name">' + esc(s.name) + "</span></div>" +
      '<div class="of-c-mid"><span class="of-badge ' + s.label + '">' + LABEL[s.label] + "</span>" + ring(s.score, s.dir) +
      '<span class="of-c-chg ' + (s.chg >= 0 ? "of-up-t" : "of-down-t") + '">' + pct(s.chg) + "</span>" +
      '<span class="of-c-px">Rs <b>' + rs(s.price) + "</b><br>" + (s.chg_rs > 0 ? "+" : "") + rs(s.chg_rs) + "</span></div></div>" +
      '<div class="of-c-meta"><span>Vol ' + (s.vol_x == null ? "–" : s.vol_x.toFixed(1) + "× normal") + "</span><span>" + compact(s.qty) + " shares</span>" + dots(s) + "</div></div>" +
      (dt ? chartSvg(dt, s, width) : '<div class="of-c-note">Loading chart…</div>');
    if (dt) {
      var tg = dt.targets || [];
      h += '<div class="of-c-meta" style="justify-content:flex-start;margin-top:6px">Setup ' + dt.flag_count + "/5 " + chips + "</div>" +
        '<dl class="of-levels"><div><dt>Zone</dt><dd>' + rs(dt.zone[0]) + "–" + rs(dt.zone[1]) + "</dd></div>" +
        "<div><dt>Stop</dt><dd>" + rs(dt.stop) + "</dd></div>" +
        "<div><dt>Target" + (tg.length > 1 ? "s" : "") + "</dt><dd>" + (tg.length ? tg.map(rs).join(" · ") : "beyond pivots") + "</dd></div>" +
        "<div><dt>Risk</dt><dd>" + (dt.risk_pct == null ? "–" : dt.risk_pct.toFixed(2) + "%") + "</dd></div>" +
        '<div class="rr"><dt>Reward : risk</dt><dd>' + (dt.rr == null ? "–" : "1 : " + dt.rr.toFixed(1)) + "</dd></div></dl>" + track(dt, s);
    }
    return h + "</article>";
  }

  function track(dt, s) {
    var tg = dt.targets || []; if (dt.stop == null || !tg.length) return "";
    var a = Math.min(dt.stop, tg[tg.length - 1], s.price), b = Math.max(dt.stop, tg[tg.length - 1], s.price), r = b - a || 1;
    var P = function (v) { return ((v - a) / r * 100).toFixed(1) + "%"; };
    var z0 = Math.max(a, Math.min(dt.zone[0], b)), z1 = Math.max(a, Math.min(dt.zone[1], b));
    var col = s.dir > 0 ? "var(--up)" : "var(--down)";
    return '<div class="of-track" title="Stop ' + rs(dt.stop) + " → target " + rs(tg[tg.length - 1]) + '"><i style="left:' + P(z0) + ";width:calc(" + P(z1) + " - " + P(z0) + ");background:" + col + ';opacity:.5"></i>' +
      '<b style="left:' + P(s.price) + ";background:" + col + '"></b></div>';
  }

  function renderCards() {
    var longs = ranked(1).slice(0, 3), shorts = ranked(-1).slice(0, 3);
    fillCards($("ofLongCards"), longs);
    fillCards($("ofShortCards"), shorts);
    renderPinned();
  }

  function fillCards(box, rows) {
    var w = box.clientWidth - 26;
    box.innerHTML = rows.map(function (s) { var dt = state.details[s.symbol + "|" + state.data.tf + "|" + state.data.date]; return card(s, dt, false, w); }).join("");
    rows.forEach(function (s) {
      var key = s.symbol + "|" + state.data.tf + "|" + state.data.date;
      if (!state.details[key]) getDetail(s.symbol).then(function (dt) {
        var el = box.querySelector('.of-card[data-sym="' + s.symbol + '"]');
        if (el && dt) el.outerHTML = card(s, dt, false, w);
      });
    });
  }

  function renderPinned() {
    var box = $("ofPinned"), sym = state.pinned;
    if (!sym || !state.bySym[sym]) { box.innerHTML = ""; return; }
    var s = state.bySym[sym];
    var w = (box.clientWidth || $("ofLongCards").clientWidth) - 26;
    box.innerHTML = card(s, null, true, w);
    getDetail(sym).then(function (dt) { if (state.pinned === sym) box.innerHTML = card(s, dt, true, w); });
  }

  function pin(sym) {
    sym = (sym || "").trim().toUpperCase();
    if (!state.bySym[sym]) { $("ofFind").setCustomValidity("No trades for " + sym + " in this session"); $("ofFind").reportValidity(); return; }
    $("ofFind").setCustomValidity("");
    state.pinned = sym;
    renderPinned(); renderLists(); renderRace();
    if (window.innerWidth < 1500) $("ofPinned").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  // ── events ────────────────────────────────────────────────────────────
  $("ofTf").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    state.tf = Number(b.dataset.tf);
    [].forEach.call(this.children, function (x) { x.classList.toggle("on", x === b); });
    load();
  });
  $("ofSector").addEventListener("change", function () { state.sector = this.value; renderSectors(); renderRace(); renderLists(); renderCards(); });
  $("ofSectors").addEventListener("click", function (e) {
    var b = e.target.closest(".of-sec"); if (!b) return;
    state.sector = state.sector === b.dataset.sec ? "" : b.dataset.sec;
    $("ofSector").value = state.sector;
    renderSectors(); renderRace(); renderLists(); renderCards();
  });
  root.addEventListener("click", function (e) {
    var t = e.target.closest(".of-tile"); if (t) { pin(t.dataset.sym); return; }
    if (e.target.closest("[data-unpin]")) { state.pinned = null; renderPinned(); renderLists(); renderRace(); }
  });
  $("ofFind").addEventListener("change", function () { if (this.value) pin(this.value); });
  $("ofFind").addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); if (this.value) pin(this.value); } });
  $("ofRace").addEventListener("mousemove", raceHover);
  $("ofRace").addEventListener("mouseleave", function () { $("ofRaceTip").hidden = true; state.hover = null; if (state.data) renderRace(); });
  $("ofRace").addEventListener("click", function () { if (state.hover) pin(state.hover); });
  $("ofInfoBtn").addEventListener("click", function () {
    var box = $("ofInfo"), open = box.hidden; box.hidden = !open; this.setAttribute("aria-expanded", String(open));
  });
  var resizeT;
  window.addEventListener("resize", function () {
    clearTimeout(resizeT);
    resizeT = setTimeout(function () { if (state.data) { renderRace(); renderCards(); } }, 200);
  });
  new MutationObserver(function () { if (state.data) renderRace(); }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); $("ofFind").focus(); }
  });

  load();
})();
