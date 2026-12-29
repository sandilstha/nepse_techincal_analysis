/* Order Flow board (/order-flow/). Data: services/order_flow.py via data-api. */
(function () {
  "use strict";
  var root = document.getElementById("orderFlow");
  if (!root) return;
  var $ = function (id) { return document.getElementById(id); };
  var state = { data: null, tf: 15, sector: "", pinned: null, hover: null, details: {}, timer: null, bySym: {} };
  var C = {};          // colours read from the stylesheet

  // ── helpers ───────────────────────────────────────────────────────────
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; }); }
  function pct(v, d) { return v == null ? "–" : (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(d == null ? 2 : d) + "%"; }
  function sgn(v, d) { return v == null ? "–" : (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(d == null ? 2 : d); }
  function num(v, d) { return v == null ? "–" : Number(v).toLocaleString("en-US", { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 }); }
  function rs(v) { return v == null ? "–" : num(v, 2); }
  function kfmt(v) {
    if (v == null) return "–";
    var a = Math.abs(v), s = v < 0 ? "−" : "+";
    if (a >= 1e6) return s + (a / 1e6).toFixed(1) + "M";
    if (a >= 1e3) return s + (a / 1e3).toFixed(1) + "K";
    return s + Math.round(a);
  }
  var LABEL = { long: "Long build-up", short: "Short build-up", rise: "Low-vol rise", fall: "Low-vol fall", flat: "Unchanged" };
  function kind(s) { return s.label === "long" || s.label === "short" ? "" : "weak"; }
  function readColours() {
    var cs = getComputedStyle(document.documentElement);
    ["--up", "--down", "--ink", "--ink-2", "--ink-3", "--line", "--amber"].forEach(function (k) { C[k] = cs.getPropertyValue(k).trim(); });
  }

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
    readColours();
    renderBar();
    renderSectors();
    renderRace();
    renderLists();
    renderCards();
  }

  function visible() {
    return state.data.stocks.filter(function (s) { return !state.sector || s.sector === state.sector; });
  }

  // ── top bar ───────────────────────────────────────────────────────────
  function renderBar() {
    var d = state.data, st = $("ofStatus"), ix = d.index, t = d.totals;
    st.classList.toggle("live", !!d.live);
    st.innerHTML = d.live ? "<b>LIVE</b> · trades to " + esc(d.last_time) : "<b>CLOSED</b> · session " + esc(d.date);
    $("ofStats").innerHTML =
      "<div><dt>NEPSE</dt><dd>" + (ix ? num(ix.value, 2) + ' <span class="' + (ix.chg >= 0 ? "up-t" : "down-t") + '">' + sgn(ix.chg) + " (" + pct(ix.pct) + ")</span>" : "–") + "</dd></div>" +
      "<div><dt>Total turnover Rs</dt><dd>" + num(t.turnover, 2) + "</dd></div>" +
      "<div><dt>Traded shares</dt><dd>" + num(t.shares) + "</dd></div>" +
      "<div><dt>Transactions</dt><dd>" + num(t.trades) + "</dd></div>" +
      "<div><dt>Scrips traded</dt><dd>" + num(t.scrips) + "</dd></div>";
    $("ofLast").textContent = (d.live ? "Live · " : "Last session ") + d.date + " · " + d.last_time;
    var sel = $("ofSector");
    if (sel.options.length <= 1) {
      d.sectors.map(function (s) { return s.sector; }).sort().forEach(function (s) {
        var o = document.createElement("option"); o.value = s; o.textContent = s; sel.appendChild(o);
      });
    }
    sel.value = state.sector;
    var dl = $("ofSyms");
    if (!dl.options.length) {
      d.stocks.slice().sort(function (a, b) { return a.symbol < b.symbol ? -1 : 1; }).forEach(function (s) {
        var o = document.createElement("option"); o.value = s.symbol; o.label = s.name; dl.appendChild(o);
      });
    }
    $("ofFind").placeholder = "Search " + d.stocks.length;
    $("ofFoot").textContent = "From " + (d.source === "live" ? "the live floorsheet" : "the official floorsheet") + " of " + d.date +
      ". Change against the previous close; volume against each stock's normal volume by this time of day; setups on " + d.tf +
      "-minute bars of the previous session and today. A reading of the tape, not advice.";
  }

  // ── sectors: strip on top + list over the chart ───────────────────────
  function renderSectors() {
    var rows = state.data.sectors;
    if (!rows.length) return;
    var lo = rows[rows.length - 1], hi = rows[0], span = (hi.chg - lo.chg) || 1;
    var strip = '<span class="lbl" style="left:4px;color:' + (lo.chg >= 0 ? "var(--up)" : "var(--down)") + '">' + esc(lo.sector.toUpperCase()) + " " + pct(lo.chg) + "</span>" +
      '<span class="lbl" style="right:4px;color:' + (hi.chg >= 0 ? "var(--up)" : "var(--down)") + '">' + esc(hi.sector.toUpperCase()) + " " + pct(hi.chg) + "</span>" +
      '<span class="axis"></span>';
    rows.forEach(function (r) {
      strip += '<i class="' + (r.chg >= 0 ? "u" : "") + '" style="left:calc(22px + (100% - 44px) * ' + ((r.chg - lo.chg) / span).toFixed(3) + ')" title="' + esc(r.sector) + " " + pct(r.chg) + '"></i>';
    });
    strip += '<span class="end" style="left:22px"></span><span class="end" style="left:calc(100% - 22px)"></span>';
    $("ofSecStrip").innerHTML = strip;
    $("ofSectors").innerHTML = rows.map(function (r) {
      return '<button type="button" class="of-sec' + (r.chg >= 0 ? " u" : "") + (state.sector === r.sector ? " on" : "") + '" data-sec="' + esc(r.sector) +
        '" title="' + r.up + " up, " + r.down + " down of " + r.n + '"><span>' + esc(r.sector) + '</span><span class="' + (r.chg >= 0 ? "up-t" : "down-t") + '">' + pct(r.chg) + "</span></button>";
    }).join("");
  }

  // ── session paths (canvas) ────────────────────────────────────────────
  var race = { geo: null };
  var SYM_C = 0.25;                                  // symlog knee: below 0.25% the scale is near linear
  function renderRace() {
    var cv = $("ofRace"), wrap = $("ofRaceWrap"), d = state.data, list = visible();
    var up = list.filter(function (s) { return s.dir > 0; }), down = list.filter(function (s) { return s.dir < 0; });
    $("ofUp").textContent = up.length; $("ofDown").textContent = down.length;
    var dpr = window.devicePixelRatio || 1, W = wrap.clientWidth, H = wrap.clientHeight;
    if (!W || !H) return;
    // Everything still is drawn once onto `base`; the moving dots go on top of it each frame.
    var base = document.createElement("canvas");
    base.width = cv.width = W * dpr; base.height = cv.height = H * dpr;
    var g = base.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    var flows = [];
    g.fillStyle = "#000"; g.fillRect(0, 0, W, H);
    var n = 49, last = 0;                            // 11:00 .. 15:00 every 5 minutes
    var maxAbs = 0.5;
    list.forEach(function (s) {
      (d.paths[s.symbol] || []).forEach(function (v, i) { if (v != null) { maxAbs = Math.max(maxAbs, Math.abs(v)); last = Math.max(last, i); } });
    });
    var lim = Math.min(10, maxAbs);
    var T = 16, B = 22, L = 40, chartR = Math.round(W * 0.66), ladR = Math.round(W * 0.83), nodeX = Math.round(W * 0.9);
    var ph = H - T - B, mid = T + ph / 2;
    var f = function (v) { var a = Math.log(1 + Math.min(Math.abs(v), lim) / SYM_C) / Math.log(1 + lim / SYM_C); return v < 0 ? -a : a; };
    var X = function (i) { return L + i / (n - 1) * (chartR - L); };
    var Y = function (v) { return mid - f(v) * (ph / 2); };
    race.geo = { X: X, Y: Y, L: L, R: chartR, n: n, list: list };

    // tinted halves
    var gu = g.createLinearGradient(0, T, 0, mid); gu.addColorStop(0, "rgba(31,214,143,0.10)"); gu.addColorStop(1, "rgba(31,214,143,0.0)");
    g.fillStyle = gu; g.fillRect(L, T, chartR - L, mid - T);
    var gd = g.createLinearGradient(0, mid, 0, T + ph); gd.addColorStop(0, "rgba(255,84,104,0.0)"); gd.addColorStop(1, "rgba(255,84,104,0.12)");
    g.fillStyle = gd; g.fillRect(L, mid, chartR - L, T + ph - mid);
    // grid on the stretched scale
    var ticks = [0.25, 0.5, 1, 2, 3, 5, 7.5, 10].filter(function (t) { return t <= lim + 1e-9; });
    g.font = "600 10px 'JetBrains Mono', monospace"; g.textAlign = "right"; g.textBaseline = "middle";
    ticks.forEach(function (t) {
      [t, -t].forEach(function (v) {
        g.strokeStyle = "rgba(110,120,255,0.16)"; g.lineWidth = 1;
        g.beginPath(); g.moveTo(L, Y(v)); g.lineTo(chartR, Y(v)); g.stroke();
        g.fillStyle = C["--ink-2"]; g.fillText((v < 0 ? "−" : "") + t, L - 6, Y(v));
      });
    });
    g.fillText("0", L - 6, mid);
    g.textAlign = "center"; g.textBaseline = "top"; g.fillStyle = C["--ink-3"];
    ["11:00", "12:00", "13:00", "14:00", "15:00"].forEach(function (t, k) { if (k * 12 <= last + 6) g.fillText(t, X(k * 12), T + ph + 6); });
    // left gauge: share of stocks up / down
    var tot = Math.max(1, up.length + down.length);
    g.globalAlpha = 0.85;
    g.fillStyle = C["--up"]; g.fillRect(6, mid - (mid - T) * up.length / tot, 3, (mid - T) * up.length / tot);
    g.fillStyle = C["--down"]; g.fillRect(6, mid, 3, (T + ph - mid) * down.length / tot);
    g.globalAlpha = 1;

    // one smooth path per stock, all leaving the origin
    function curve(p, endI) {
      var pts = [[X(0), Y(0)]];
      // every 15 minutes plus the last point: smooth curves instead of 5-minute noise
      for (var i = 1; i <= endI; i++) if (p[i] != null && (i % 3 === 0 || i === endI)) pts.push([X(i), Y(p[i])]);
      g.beginPath(); g.moveTo(pts[0][0], pts[0][1]);
      for (var k = 1; k < pts.length - 1; k++) {
        var mx = (pts[k][0] + pts[k + 1][0]) / 2, my = (pts[k][1] + pts[k + 1][1]) / 2;
        g.quadraticCurveTo(pts[k][0], pts[k][1], mx, my);
      }
      if (pts.length > 1) g.lineTo(pts[pts.length - 1][0], pts[pts.length - 1][1]);
      curve.pts = pts;
      return pts[pts.length - 1];
    }
    g.lineWidth = 1;
    list.forEach(function (s) {
      var p = d.paths[s.symbol]; if (!p) return;
      g.strokeStyle = s.chg >= 0 ? C["--up"] : C["--down"];
      g.globalAlpha = list.length > 120 ? 0.28 : 0.5;
      var end = curve(p, last); g.stroke();
      flows.push({ pts: dense(curve.pts), up: s.chg >= 0, ph: phaseOf(s.symbol) });
      g.globalAlpha = 0.9; g.fillStyle = g.strokeStyle;
      g.fillRect(end[0] - 1.5, end[1] - 1.5, 3, 3);
    });
    g.globalAlpha = 1;
    // median path in white
    var med = [];
    for (var i = 0; i <= last; i++) {
      var col = [];
      list.forEach(function (s) { var p = d.paths[s.symbol]; if (p && p[i] != null) col.push(p[i]); });
      col.sort(function (a, b) { return a - b; });
      med.push(col.length ? col[Math.floor(col.length / 2)] : null);
    }
    g.strokeStyle = "#fff"; g.lineWidth = 2; g.shadowColor = "rgba(255,255,255,.6)"; g.shadowBlur = 6;
    var mEnd = curve(med, last); g.stroke(); g.shadowBlur = 0;
    var streak = dense(curve.pts);
    // origin glow
    var og = g.createRadialGradient(X(0), mid, 0, X(0), mid, 26);
    og.addColorStop(0, "rgba(255,255,255,.95)"); og.addColorStop(0.25, "rgba(255,255,255,.35)"); og.addColorStop(1, "rgba(255,255,255,0)");
    g.fillStyle = og; g.beginPath(); g.arc(X(0), mid, 26, 0, Math.PI * 2); g.fill();

    // ladder: every stock as one bar, gainers above, losers below, sorted
    var lx = chartR + 10, lw = ladR - lx;
    var ups = up.slice().sort(function (a, b) { return b.chg - a.chg; }), dns = down.slice().sort(function (a, b) { return b.chg - a.chg; });
    var maxC = Math.max.apply(null, list.map(function (s) { return Math.abs(s.chg); }).concat([0.5]));
    function ladder(arr, y0, y1, colr) {
      if (!arr.length) return;
      var step = (y1 - y0) / arr.length;
      g.strokeStyle = colr; g.lineWidth = Math.max(0.6, Math.min(2, step * 0.7)); g.globalAlpha = 0.85;
      arr.forEach(function (s, k) {
        var y = y0 + step * (k + 0.5), w = 6 + Math.abs(s.chg) / maxC * (lw - 6);
        g.beginPath(); g.moveTo(lx, y); g.lineTo(lx + w, y); g.stroke();
      });
      g.globalAlpha = 1; g.lineWidth = 1.5;
      g.beginPath(); g.moveTo(lx + lw, y0); g.lineTo(lx, y0); g.lineTo(lx, y1); g.lineTo(lx + lw, y1); g.stroke();
    }
    ladder(ups, T + 4, mid - 3, C["--up"]);
    ladder(dns, mid + 3, T + ph - 4, C["--down"]);
    // median carries on to a node with the count
    g.strokeStyle = "#fff"; g.lineWidth = 2;
    g.beginPath(); g.moveTo(mEnd[0], mEnd[1]); g.bezierCurveTo(lx, mEnd[1], lx, mid, ladR, mid); g.lineTo(nodeX, mid); g.stroke();
    g.beginPath(); g.moveTo(nodeX, mid); g.bezierCurveTo(nodeX + 25, mid, W - 30, mid - ph * 0.08, W - 2, mid - ph * 0.12); g.stroke();
    g.fillStyle = "#000"; g.beginPath(); g.arc(nodeX, mid, 4, 0, Math.PI * 2); g.fill(); g.stroke();
    g.fillStyle = C["--ink-2"]; g.font = "700 9px 'JetBrains Mono', monospace"; g.textAlign = "left"; g.textBaseline = "bottom";
    g.fillText(String(list.length), nodeX + 6, mid - 4);
    g.fillText("median " + pct(med[med.length - 1]), lx + 4, mid - 4);

    // highlighted stock
    var hl = state.hover || state.pinned;
    if (hl && d.paths[hl] && list.indexOf(state.bySym[hl]) !== -1) {
      g.strokeStyle = C["--amber"]; g.lineWidth = 2.5;
      var e = curve(d.paths[hl], last); g.stroke();
      g.fillStyle = C["--amber"]; g.font = "800 11px 'JetBrains Mono', monospace"; g.textAlign = "left"; g.textBaseline = "middle";
      g.fillText(hl + " " + pct(state.bySym[hl].chg), Math.min(e[0] + 6, chartR - 90), e[1] - 10);
    }
    streak.push([lx, mid], [nodeX, mid]);
    race.base = base; race.dpr = dpr; race.flows = flows; race.streak = streak;
    startFlow();
  }

  // ── motion: a dot runs along every stock's line, a streak along the median ──
  var still = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var phases = {};
  function phaseOf(sym) { return phases[sym] == null ? (phases[sym] = Math.random()) : phases[sym]; }

  // The same quadratic curves the lines are drawn with, as a list of points.
  function dense(pts) {
    var out = [pts[0]], cur = pts[0];
    for (var k = 1; k < pts.length - 1; k++) {
      var c = pts[k], m = [(c[0] + pts[k + 1][0]) / 2, (c[1] + pts[k + 1][1]) / 2];
      for (var j = 1; j <= 6; j++) {
        var t = j / 6, a = (1 - t) * (1 - t), b = 2 * (1 - t) * t, e = t * t;
        out.push([a * cur[0] + b * c[0] + e * m[0], a * cur[1] + b * c[1] + e * m[1]]);
      }
      cur = m;
    }
    if (pts.length > 1) out.push(pts[pts.length - 1]);
    return out;
  }

  function at(pts, u) {
    var k = u * (pts.length - 1), i = Math.floor(k), r = k - i, a = pts[i], b = pts[Math.min(i + 1, pts.length - 1)];
    return [a[0] + (b[0] - a[0]) * r, a[1] + (b[1] - a[1]) * r];
  }

  function startFlow() {
    if (!race.raf) race.raf = requestAnimationFrame(flowFrame);
  }

  function flowFrame(now) {
    race.raf = 0;
    if (!race.base) return;
    var g = $("ofRace").getContext("2d"), t = now / 1000;
    g.setTransform(1, 0, 0, 1, 0, 0);
    g.drawImage(race.base, 0, 0);
    if (still) return;
    g.setTransform(race.dpr, 0, 0, race.dpr, 0, 0);
    race.flows.forEach(function (fl) {
      if (fl.pts.length < 2) return;
      var u = (t / 6 + fl.ph) % 1, p = at(fl.pts, u);
      g.globalAlpha = 0.25 + 0.7 * Math.sin(Math.PI * u);           // fade in at 11:00, out at the end
      g.fillStyle = fl.up ? "#a6f7d4" : "#ffb8c1";
      g.beginPath(); g.arc(p[0], p[1], 1.5, 0, Math.PI * 2); g.fill();
    });
    // streak along the median, running on to the count node
    var st = race.streak, head = (t / 3.2) % 1.15;               // the extra 0.15 is a short pause between runs
    if (st.length > 1 && head <= 1) {
      g.lineCap = "round"; g.shadowColor = "#fff"; g.shadowBlur = 10;
      for (var k = 0; k < 10; k++) {
        var u0 = Math.max(0, head - 0.07 * (k + 1) / 10), u1 = Math.max(0, head - 0.07 * k / 10);
        var a = at(st, u0), b = at(st, u1);
        g.globalAlpha = 1 - k / 10; g.strokeStyle = "#fff"; g.lineWidth = 3 - k * 0.2;
        g.beginPath(); g.moveTo(a[0], a[1]); g.lineTo(b[0], b[1]); g.stroke();
      }
      g.shadowBlur = 0;
    }
    g.globalAlpha = 1;
    if (!document.hidden) race.raf = requestAnimationFrame(flowFrame);
  }
  document.addEventListener("visibilitychange", function () { if (!document.hidden && race.base) startFlow(); });

  function raceHover(e) {
    var geo = race.geo; if (!geo) return;
    var r = $("ofRace").getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
    var i = Math.round((x - geo.L) / (geo.R - geo.L) * (geo.n - 1));
    var tip = $("ofRaceTip");
    var off = function () { tip.hidden = true; if (state.hover) { state.hover = null; renderRace(); } };
    if (i < 0 || x > geo.R) { off(); return; }
    var best = null, bd = 12;
    geo.list.forEach(function (s) {
      var p = state.data.paths[s.symbol]; if (!p || p[i] == null) return;
      var dd = Math.abs(geo.Y(p[i]) - y); if (dd < bd) { bd = dd; best = s; }
    });
    if (!best) { off(); return; }
    var m = 11 * 60 + i * 5, v = state.data.paths[best.symbol][i];
    tip.innerHTML = "<b>" + esc(best.symbol) + '</b> <span class="' + (v >= 0 ? "up-t" : "down-t") + '">' + pct(v) + "</span> at " +
      String(Math.floor(m / 60)).padStart(2, "0") + ":" + String(m % 60).padStart(2, "0") + "<br>now " + pct(best.chg) + " · " + esc(best.sector);
    tip.hidden = false;
    tip.style.left = Math.min(x + 12, r.width - tip.offsetWidth - 4) + "px";
    tip.style.top = Math.max(0, y - 44) + "px";
    if (state.hover !== best.symbol) { state.hover = best.symbol; renderRace(); }
  }

  // ── ranked tiles ──────────────────────────────────────────────────────
  function ranked(dir) {
    return visible().filter(function (s) { return s.tradable && s.dir === dir; })
      .sort(function (a, b) { return b.score - a.score || Math.abs(b.chg) - Math.abs(a.chg); }).slice(0, 20);
  }

  function sparkSvg(vals, color) {
    if (!vals || vals.length < 2) return "<svg></svg>";
    var h = 40, mn = Math.min.apply(null, vals), mx = Math.max.apply(null, vals), r = mx - mn || 1;
    var pts = vals.map(function (v, i) { return (i / (vals.length - 1) * 100).toFixed(1) + "," + (h - 4 - (v - mn) / r * (h - 8)).toFixed(1); });
    var lp = pts[pts.length - 1].split(",");
    return '<svg viewBox="0 0 104 ' + h + '" preserveAspectRatio="none" aria-hidden="true"><polyline points="' + pts.join(" ") +
      '" fill="none" stroke="' + color + '" stroke-width="1.4" vector-effect="non-scaling-stroke"/>' +
      '<circle cx="' + lp[0] + '" cy="' + lp[1] + '" r="3.5" fill="' + color + '" opacity=".35"/><circle cx="' + lp[0] + '" cy="' + lp[1] + '" r="1.8" fill="#fff"/></svg>';
  }

  function volSvg(vols, color) {
    if (!vols || !vols.length) return "<svg></svg>";
    var h = 20, mx = Math.max.apply(null, vols) || 1, w = 100 / vols.length;
    return '<svg viewBox="0 0 100 ' + h + '" preserveAspectRatio="none" aria-hidden="true">' + vols.map(function (v, i) {
      var bh = Math.max(1, v / mx * h);
      return '<rect x="' + (i * w + w * 0.1).toFixed(2) + '" y="' + (h - bh).toFixed(2) + '" width="' + (w * 0.8).toFixed(2) + '" height="' + bh.toFixed(2) + '" fill="' + color + '" opacity="' + (0.4 + 0.6 * v / mx).toFixed(2) + '"/>';
    }).join("") + "</svg>";
  }

  // Shares traded at each price of the day, high price at the top.
  function profileSvg(s, color) {
    var p = s.profile || [], n = p.length; if (!n) return "<svg></svg>";
    var mx = Math.max.apply(null, p) || 1, bh = 100 / n;
    var lastK = s.high > s.low ? Math.min(n - 1, Math.floor((s.price - s.low) / (s.high - s.low) * n)) : Math.floor(n / 2);
    var out = '<svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">';
    p.forEach(function (q, k) {
      var y = 100 - (k + 1) * bh, w = Math.max(1, q / mx * 92);
      out += '<rect x="0" y="' + (y + bh * 0.12).toFixed(2) + '" width="' + w.toFixed(2) + '" height="' + (bh * 0.76).toFixed(2) + '" fill="' + color + '" opacity="' + (k === lastK ? 1 : 0.35 + 0.5 * q / mx).toFixed(2) + '"/>';
    });
    return out + "</svg>";
  }

  function dots(s) {
    return '<span class="of-dots" title="' + ["VWAP side", "day range", "volume 1.5x", "20-day level", "structure break"].map(function (t, k) { return (s.checks[k] ? "✓ " : "· ") + t; }).join("\n") + '">' +
      s.checks.map(function (c) { return '<i class="' + (c ? "on" : "") + '"></i>'; }).join("") + "</span>";
  }

  function tile(s, rank, size) {
    var col = s.chg >= 0 ? C["--up"] : C["--down"], cls = kind(s);
    var body = size === "s" ? volSvg(s.vols, col) : size === "m" ? sparkSvg(s.spark, col) : profileSvg(s, col);
    return '<button type="button" class="of-tile ' + size + " " + cls + (state.pinned === s.symbol ? " sel" : "") + '" data-sym="' + esc(s.symbol) + '" title="' +
      esc(s.name) + " · score " + s.score + " · volume " + (s.vol_x == null ? "–" : s.vol_x + "×") + ' normal">' +
      '<span class="of-t-sym">' + esc(s.symbol) + '</span><span class="of-t-rank">' + String(rank).padStart(2, "0") + "</span>" +
      '<span class="of-t-chg ' + (s.chg >= 0 ? "up-t" : "down-t") + '">' + pct(s.chg) + "</span>" +
      '<span class="of-t-lab">' + LABEL[s.label] + (size !== "s" ? dots(s) : "") + "</span>" + body +
      (size === "l" ? '<span class="of-t-px">' + rs(s.price) + "</span>" : "") + "</button>";
  }

  // Put each large tile's price tag beside the bar of the price it last traded at.
  function placePriceTags(box) {
    [].forEach.call(box.querySelectorAll(".of-tile.l"), function (el) {
      var s = state.bySym[el.dataset.sym], svg = el.querySelector("svg"), tag = el.querySelector(".of-t-px");
      if (!s || !svg || !tag) return;
      var tr = el.getBoundingClientRect(), sr = svg.getBoundingClientRect();   // SVG has no offsetTop
      var y0 = sr.top - tr.top - el.clientTop, hgt = sr.height, th = tag.offsetHeight;
      var pos = s.high > s.low ? (s.high - s.price) / (s.high - s.low) : 0.5;
      tag.style.top = Math.max(y0, Math.min(y0 + hgt - th, y0 + pos * hgt - th / 2)) + "px";
    });
  }

  function renderList(el, dir) {
    var rows = ranked(dir), box = el.querySelector(".of-tiles");
    if (!rows.length) { box.innerHTML = '<p class="of-empty">No ' + (dir > 0 ? "rising" : "falling") + " stock with Rs 10 lakh traded" + (state.sector ? " in " + esc(state.sector) : "") + ".</p>"; return; }
    var total = visible().filter(function (s) { return s.dir === dir; }).length, more = total - rows.length;
    var col = function (arr, start, size, extra) {
      return '<div class="of-col ' + size + '">' + arr.map(function (s, k) { return tile(s, start + k, size); }).join("") + (extra || "") + "</div>";
    };
    box.innerHTML = col(rows.slice(7, 14), 8, "s") +
      col(rows.slice(14, 20), 15, "s", more > 0 ? '<div class="of-more">+' + more + "<span>Search Ctrl K</span></div>" : "") +
      col(rows.slice(3, 7), 4, "m") + col(rows.slice(0, 3), 1, "l");
    placePriceTags(box);
  }

  function renderLists() { renderList($("ofLongs"), 1); renderList($("ofShorts"), -1); }

  // ── setup cards ───────────────────────────────────────────────────────
  function detailKey(sym) { return sym + "|" + state.data.tf + "|" + state.data.date; }
  function getDetail(sym) {
    var d = state.data, key = detailKey(sym);
    if (state.details[key]) return Promise.resolve(state.details[key]);
    return fetch(root.dataset.stockApi + "?symbol=" + encodeURIComponent(sym) + "&tf=" + d.tf + "&date=" + d.date)
      .then(function (r) { return r.json(); })
      .then(function (x) { if (x.ok) { state.details[key] = x; return x; } return null; })
      .catch(function () { return null; });
  }

  function ring(score, dir) {
    var c = 2 * Math.PI * 10, col = dir > 0 ? "var(--up)" : dir < 0 ? "var(--down)" : "var(--ink-3)";
    return '<svg class="of-ring" viewBox="0 0 24 24" role="img" aria-label="Score ' + score + '"><circle cx="12" cy="12" r="10" fill="none" stroke="rgba(255,255,255,.12)" stroke-width="2"/>' +
      '<circle cx="12" cy="12" r="10" fill="none" stroke="' + col + '" stroke-width="2" stroke-dasharray="' + (c * score / 100).toFixed(1) + " " + c.toFixed(1) +
      '" transform="rotate(-90 12 12)"/><text x="12" y="15.5" text-anchor="middle" style="font:800 8.5px JetBrains Mono,monospace;fill:' + col + '">' + score + "</text></svg>";
  }

  function chartSvg(dt, W, H) {
    var bars = dt.bars; if (!bars.length || W < 40 || H < 20) return "";
    var padR = 66, cw = (W - padR) / bars.length;
    var lo = Infinity, hi = -Infinity;
    bars.forEach(function (b) { lo = Math.min(lo, b[3]); hi = Math.max(hi, b[2]); });
    var span = hi - lo || hi * 0.01 || 1, tags = [];
    if (dt.levels) [["R2", "dn"], ["R1", "dn"], ["S1", "up"], ["S2", "up"]].forEach(function (k) {
      var v = dt.levels[k[0]], far = span * (k[0][1] === "1" ? 1 : 0.5);      // never squeeze the candles flat for a far level
      if (v != null && v > lo - far && v < hi + far) tags.push([k[0], v, k[1]]);
    });
    if (dt.zone) tags.push(["Z", (dt.zone[0] + dt.zone[1]) / 2, "z"]);
    tags.forEach(function (t) { lo = Math.min(lo, t[1]); hi = Math.max(hi, t[1]); });
    span = hi - lo || 1; lo -= span * 0.08; hi += span * 0.08;
    var Y = function (v) { return (hi - v) / (hi - lo) * (H - 2) + 1; };
    var out = '<svg class="of-chart" viewBox="0 0 ' + W + " " + H + '" width="' + W + '" height="' + H + '" role="img" aria-label="' + esc(dt.symbol) + " " + dt.tf + '-minute candles">';
    if (dt.split) out += '<rect class="prevbg" x="0" y="0" width="' + (dt.split * cw).toFixed(1) + '" height="' + H + '"/>';
    if (dt.ob) {
      var x0 = dt.ob.i * cw;
      out += '<rect class="ob ' + (dt.ob.dir > 0 ? "up" : "dn") + '" x="' + x0.toFixed(1) + '" y="' + Y(dt.ob.hi).toFixed(1) + '" width="' + (W - padR - x0).toFixed(1) + '" height="' + Math.max(1.5, Y(dt.ob.lo) - Y(dt.ob.hi)).toFixed(1) + '"/>' +
        '<text x="' + (x0 + 2).toFixed(1) + '" y="' + Math.min(H - 2, Y(dt.ob.lo) + 9).toFixed(1) + '">OB</text>';
    }
    tags.forEach(function (t) {
      var y = Y(t[1]).toFixed(1), col = t[2] === "z" ? "var(--amber)" : t[2] === "up" ? "var(--up)" : "var(--down)";
      out += '<line class="lvl" x1="0" x2="' + (W - padR) + '" y1="' + y + '" y2="' + y + '" stroke="' + col + '" stroke-dasharray="2 3"/>';
    });
    bars.forEach(function (b, i) {
      var cls = b[4] >= b[1] ? "up" : "dn", x = i * cw + cw / 2, bw = Math.max(1.2, cw * 0.6);
      var y1 = Y(Math.max(b[1], b[4])), y2 = Y(Math.min(b[1], b[4]));
      out += '<line class="wick ' + cls + '" x1="' + x.toFixed(1) + '" x2="' + x.toFixed(1) + '" y1="' + Y(b[2]).toFixed(1) + '" y2="' + Y(b[3]).toFixed(1) + '"/>' +
        '<rect class="' + cls + '" x="' + (x - bw / 2).toFixed(1) + '" y="' + y1.toFixed(1) + '" width="' + bw.toFixed(1) + '" height="' + Math.max(1, y2 - y1).toFixed(1) + '"/>';
    });
    if (dt.vwap) out += '<line class="vwap" x1="' + (dt.split * cw).toFixed(1) + '" x2="' + (W - padR) + '" y1="' + Y(dt.vwap).toFixed(1) + '" y2="' + Y(dt.vwap).toFixed(1) + '"/>';
    var boxes = [];                                   // labels already drawn: move a new one off any it would cover
    (dt.events || []).forEach(function (e) {
      if (e.i >= bars.length) return;
      var x = e.i * cw + cw / 2, b = bars[e.i], w = e.kind.length * 4.6, step = e.dir > 0 ? 8 : -8;
      var y = e.dir > 0 ? Y(b[3]) + 8 : Y(b[2]) - 2;
      for (var tries = 0; tries < 6; tries++) {
        var hit = boxes.some(function (q) { return Math.abs(q.x - x) < (q.w + w) / 2 && Math.abs(q.y - y) < 8; });
        if (!hit) break;
        y += step;
        if (y > H - 1 || y < 7) step = -step, y += 2 * step;
      }
      y = Math.min(H - 1, Math.max(7, y));
      boxes.push({ x: x, y: y, w: w });
      out += '<text class="evt" x="' + x.toFixed(1) + '" y="' + y.toFixed(1) + '" text-anchor="middle">' + e.kind + "</text>";
    });
    // right-hand price tags, spread so they never overlap
    var placed = [];
    tags.sort(function (a, b) { return b[1] - a[1]; });
    if (tags.length * 11 > H) tags = tags.filter(function (t) { return t[0] !== "R2" && t[0] !== "S2"; });   // short chart: keep the near levels
    tags.forEach(function (t) {
      var y = Y(t[1]); if (placed.length && y < placed[placed.length - 1] + 10) y = placed[placed.length - 1] + 10; placed.push(y);
    });
    var over = placed.length ? placed[placed.length - 1] - (H - 6) : 0;   // pushed past the bottom: lift all
    if (over > 0) placed = placed.map(function (y) { return y - over; });
    for (var k = placed.length - 2; k >= 0; k--) if (placed[k] > placed[k + 1] - 10) placed[k] = placed[k + 1] - 10;
    tags.forEach(function (t, j) {
      var y = placed[j];
      var col = t[2] === "z" ? "var(--amber)" : t[2] === "up" ? "var(--up)" : "var(--down)";
      out += '<rect x="' + (W - padR + 3) + '" y="' + (y - 6).toFixed(1) + '" width="' + (padR - 4) + '" height="11" rx="1.5" fill="' + col + '" opacity=".16"/>' +
        '<text class="tag" x="' + (W - padR + 6) + '" y="' + (y + 3).toFixed(1) + '" style="fill:' + col + '">' + t[0] + " " + t[1].toFixed(2) + "</text>";
    });
    return out + "</svg>";
  }

  function card(s, dt, opts) {
    var side = s.dir > 0 ? "long" : "short", weak = kind(s);
    var badge = weak ? "Weak" : (s.dir > 0 ? "Bullish" : "Bearish");
    var chips = [["S", "SWEEP", "Sweep"], ["C", "CHoCH", "Change of character"], ["O", "OB", "Order block"], ["R", "RETEST", "Retest of the order block"], ["B", "BOS", "Break of structure"]]
      .map(function (k) { return '<span class="of-chip' + (dt && dt.flags[k[1]] ? " on" : "") + '" title="' + k[2] + '">' + k[0] + "</span>"; }).join("");
    var volPct = s.vol_x == null ? "–" : sgn((s.vol_x - 1) * 100, 1) + "%";
    var h = '<article class="of-card ' + side + " " + weak + (opts.top ? " top" : "") + (opts.pinned ? " pinned" : "") + '" data-sym="' + esc(s.symbol) + '">' +
      (opts.pinned ? '<button type="button" class="of-c-close" data-unpin aria-label="Close">×</button>' : "") +
      '<div class="of-c-left"><div class="of-c-id"><span class="of-av">' + esc(s.symbol.slice(0, 2)) + "</span>" +
      '<a class="of-c-sym" href="' + root.dataset.stockPage.replace(/\/$/, "") + "/" + encodeURIComponent(s.symbol) + '/">' + esc(s.symbol) + "</a>" +
      (opts.top ? '<span class="of-c-name">' + esc(s.name) + "</span>" : '<span class="of-c-px0">Rs ' + rs(s.price) + "</span>") + "</div>" +
      '<div class="of-c-mid"><span class="of-badge">' + badge + "</span>" + ring(s.score, s.dir) +
      '<span class="of-c-chg ' + (s.chg >= 0 ? "up-t" : "down-t") + '">' + pct(s.chg) + "</span>" +
      '<span class="of-c-px">' + (opts.top ? "Rs <b>" + rs(s.price) + "</b><br>" : "") + sgn(s.chg_rs) + "</span></div></div>" +
      '<div class="of-c-right"><div class="of-c-meta"><span class="of-lchip">' + LABEL[s.label] + "</span><span>VOL " + volPct + "</span><span>Δ " + kfmt(s.bar_dq) + "</span></div>" +
      '<div class="of-c-chart" data-sym="' + esc(s.symbol) + '"></div>' +
      '<div class="of-setup">Setup ' + chips + " " + (dt ? dt.flag_count + "/5" : "") + " · " + state.data.tf + "M</div></div>";
    if (dt) {
      var tg = dt.targets || [], pv = dt.levels || {}, est = pv.est || [];
      var lv = function (k) { return est.indexOf(k) < 0 ? rs(pv[k]) : '<span title="No earlier turning point this side: estimated from the stock\'s normal daily range">~' + rs(pv[k]) + "</span>"; };
      h += '<dl class="of-levels"><div class="s"><dt>S1</dt><dd>' + (pv.S1 == null ? "–" : lv("S1")) + "</dd></div>" +
        "<div><dt>Zone</dt><dd>" + (dt.zone ? rs(dt.zone[0]) + "–" + rs(dt.zone[1]) : "–") + "</dd></div>" +
        '<div class="r"><dt>R1</dt><dd>' + (pv.R1 == null ? "–" : lv("R1")) + "</dd></div>" +
        "<div><dt>Stop</dt><dd>" + rs(dt.stop) + "</dd></div>" +
        "<div><dt>Target</dt><dd>" + (tg.length ? tg.map(rs).join(" · ") : "–") + "</dd></div>" +
        "<div><dt>Risk</dt><dd>" + (dt.risk_pct == null ? "–" : dt.risk_pct.toFixed(2) + "%") + "</dd></div>" +
        '<div class="rr"><dt>R:R</dt><dd>' + (dt.rr == null ? "–" : "1:" + dt.rr.toFixed(1)) + "</dd></div></dl>" +
        (opts.top ? track(dt, s) : "");
    }
    return h + "</article>";
  }

  function track(dt, s) {
    var pv = dt.levels; if (!pv || pv.S2 == null || pv.R2 == null) return "";
    var a = Math.min(pv.S2, s.price), b = Math.max(pv.R2, s.price), r = b - a || 1;
    var P = function (v) { return ((v - a) / r * 100).toFixed(1) + "%"; };
    return '<div class="of-track" title="S2 ' + rs(pv.S2) + " · S1 · R1 · R2 " + rs(pv.R2) + '">' +
      ["S1", "R1"].map(function (k) { return '<i style="left:' + P(pv[k]) + '"></i>'; }).join("") +
      '<b style="left:' + P(s.price) + '"></b></div>';
  }

  function drawCharts(box) {
    [].forEach.call(box.querySelectorAll(".of-c-chart"), function (el) {
      var dt = state.details[detailKey(el.dataset.sym)];
      if (dt) el.innerHTML = chartSvg(dt, Math.floor(el.clientWidth), Math.floor(el.clientHeight));
    });
  }

  function fillCards(box, rows) {
    box.innerHTML = rows.map(function (s, k) { return card(s, state.details[detailKey(s.symbol)], { top: k === 0 }); }).join("");
    drawCharts(box);
    rows.forEach(function (s, k) {
      if (state.details[detailKey(s.symbol)]) return;
      getDetail(s.symbol).then(function (dt) {
        var el = box.querySelector('.of-card[data-sym="' + s.symbol + '"]');
        if (el && dt) { el.outerHTML = card(s, dt, { top: k === 0 }); drawCharts(box); }
      });
    });
  }

  function renderCards() {
    fillCards($("ofLongCards"), ranked(1).slice(0, 3));
    fillCards($("ofShortCards"), ranked(-1).slice(0, 3));
    renderPinned();
  }

  function renderPinned() {
    var box = $("ofPinned"), sym = state.pinned;
    root.classList.toggle("has-pin", !!(sym && state.bySym[sym]));
    if (!sym || !state.bySym[sym]) { box.innerHTML = ""; return; }
    var s = state.bySym[sym];
    box.innerHTML = card(s, state.details[detailKey(sym)], { top: true, pinned: true });
    drawCharts(box);
    getDetail(sym).then(function (dt) {
      if (state.pinned === sym && dt) { box.innerHTML = card(s, dt, { top: true, pinned: true }); drawCharts(box); }
    });
  }

  function pin(sym) {
    sym = (sym || "").trim().toUpperCase();
    if (!state.bySym[sym]) { $("ofFind").setCustomValidity("No trades for " + sym + " in this session"); $("ofFind").reportValidity(); return; }
    $("ofFind").setCustomValidity("");
    state.pinned = sym;
    renderPinned(); renderLists(); renderRace();
    if (window.innerWidth < 1400) $("ofPinned").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  // ── events ────────────────────────────────────────────────────────────
  $("ofTf").addEventListener("click", function (e) {
    var b = e.target.closest("button"); if (!b) return;
    state.tf = Number(b.dataset.tf);
    [].forEach.call(this.children, function (x) { x.classList.toggle("on", x === b); });
    load();
  });
  function setSector(sec) { state.sector = sec; $("ofSector").value = sec; renderSectors(); renderRace(); renderLists(); renderCards(); }
  $("ofSector").addEventListener("change", function () { setSector(this.value); });
  $("ofSectors").addEventListener("click", function (e) {
    var b = e.target.closest(".of-sec"); if (b) setSector(state.sector === b.dataset.sec ? "" : b.dataset.sec);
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
  function toggleInfo(open) { $("ofInfo").hidden = !open; $("ofInfoBtn").setAttribute("aria-expanded", String(open)); if (state.data) setTimeout(renderAll, 0); }
  $("ofInfoBtn").addEventListener("click", function () { toggleInfo($("ofInfo").hidden); });
  $("ofInfoX").addEventListener("click", function () { toggleInfo(false); });
  var resizeT;
  window.addEventListener("resize", function () {
    clearTimeout(resizeT);
    resizeT = setTimeout(function () {
      if (!state.data) return;
      renderRace(); drawCharts(document); placePriceTags(document);
    }, 150);
  });
  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); $("ofFind").focus(); }
    if (e.key === "Escape" && !$("ofInfo").hidden) toggleInfo(false);
  });
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { if (state.data) renderAll(); });

  load();
})();
