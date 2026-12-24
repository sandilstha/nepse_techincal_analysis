/* Forecast tab of the Statistics desk: seven simulated models for one stock.
 * Figures come from services/forecast_desk.py; quant-desk.js passes in its helpers (kit). */
window.quantForecast = function (kit) {
  "use strict";
  var $ = kit.$, esc = kit.esc, num = kit.num, pct = kit.pct, chg = kit.chg, css = kit.css, st = kit.st, q = kit.q;
  var NAMES = { 21: "1 month", 63: "3 months", 126: "6 months", 252: "12 months" };
  var data = null, asked = "", charts = [], h = 63, model = null, sample = "all";
  var name = function (d) { return NAMES[d] || d + " sessions"; };
  var share = function (v, d) { return v == null ? "–" : pct(100 * v, d == null ? 0 : d); };
  var move = function (v) { return chg(v == null ? null : Math.round(100 * v) || 0, 0); };

  ["start", "target", "floor", "days"].forEach(function (k) { if (+q.get(k) > 0) $("qf" + k.charAt(0).toUpperCase() + k.slice(1)).value = +q.get(k); });
  if (/^(zero|shrunk|hist)$/.test(q.get("drift") || "")) $("qfDrift").value = q.get("drift");
  if (q.get("paths") === "20000") $("qfPaths").value = "20000";
  if (q.get("cap") === "0") $("qfCap").checked = false;

  function query() {
    var p = new URLSearchParams({ symbol: st.symbol });
    ["Start", "Target", "Floor", "Days"].forEach(function (k) { var v = $("qf" + k).value; if (+v > 0) p.set(k.toLowerCase(), v); });
    if ($("qfDrift").value !== "zero") p.set("drift", $("qfDrift").value);
    if ($("qfPaths").value !== "10000") p.set("paths", $("qfPaths").value);
    if (!$("qfCap").checked) p.set("cap", "0");
    return p;
  }
  function show() {
    $("qfSym").value = st.symbol;
    var p = query(), key = String(p);
    history.replaceState(null, "", "?view=forecast&" + p);
    if (data && asked === key) return draw();
    clear(); data = null; asked = key;
    $("qfExcel").hidden = true;
    $("qfOut").innerHTML = kit.msg("Running seven models…");
    kit.load("forecast", kit.root.dataset.forecast + "?" + p, function (d) {
      if (d.short) {
        $("qfOut").innerHTML = kit.msg(d.symbol + " has only " + d.short + " sessions of price history. At least 250 are needed for a forecast.");
        return;
      }
      data = d;
      $("qfExcel").href = kit.root.dataset.excel + "?" + p; $("qfExcel").hidden = false;
      if (d.horizons.indexOf(h) < 0 || (+$("qfDays").value && !NAMES[$("qfDays").value])) h = +$("qfDays").value || 63;
      if (d.horizons.indexOf(h) < 0) h = 63;
      if (!d.models[model]) model = d.best;
      if (st.view === "forecast") draw();
    }, function (e) { $("qfOut").innerHTML = kit.msg(e); });
  }
  function run(sym) {
    sym = (sym || "").trim().toUpperCase();
    if (!sym) return;
    if (sym !== st.symbol) ["Start", "Target", "Floor"].forEach(function (k) { if ($("qf" + k).value && data && data.symbol !== sym) $("qf" + k).value = ""; });
    st.symbol = sym; show();
  }
  kit.suggest($("qfSym"), $("qfSymList"), run);

  function clear() { charts.forEach(function (c) { c.destroy(); }); charts = []; }
  function seg(attr, items, on) {
    return "<div class='qd-seg' role='group'>" + items.map(function (x) {
      return "<button type='button' " + attr + "='" + x[0] + "' aria-pressed='" + (x[0] === on) + "'" + (x[0] === on ? " class='on'" : "") + ">" + esc(x[1]) + "</button>";
    }).join("") + "</div>";
  }
  function table(head, rows, cls) {
    return "<div class='qd-scroll'><table class='qd-table " + (cls || "") + "'><thead><tr>" + head.map(function (x) { return "<th scope='col'>" + x + "</th>"; }).join("") + "</tr></thead><tbody>" + rows.join("") + "</tbody></table></div>";
  }
  function row(cells, on) { return "<tr" + (on ? " class='on'" : "") + ">" + cells.map(function (c) { return "<td>" + c + "</td>"; }).join("") + "</tr>"; }

  function compare(d, keys) {
    var all = [];
    keys.forEach(function (k) { var p = d.models[k].h[h].pct; all.push(p[0], p[6]); });
    var lo = Math.min.apply(null, all.concat(d.start)), hi = Math.max.apply(null, all.concat(d.start)), pad = (hi - lo) * 0.04;
    lo -= pad; hi += pad;
    var at = function (v) { return (100 * (v - lo) / (hi - lo)).toFixed(1); };
    var head = ["Model", "Range of simulated prices"].concat(d.pcts.map(function (p) { return "P" + p; }), ["Expected", "Chance up"], d.target ? ["Reaches " + num(d.target, 0)] : [], d.floor ? ["Falls below " + num(d.floor, 0)] : []);
    return table(head, keys.map(function (k) {
      var m = d.models[k], x = m.h[h], p = x.pct;
      var bar = "<div class='qf-range'><i class='s' style='left:" + at(d.start) + "%'></i><i class='o' style='left:" + at(p[0]) + "%;width:" + (at(p[6]) - at(p[0])) + "%'></i><i class='n' style='left:" + at(p[2]) + "%;width:" + (at(p[4]) - at(p[2])) + "%'></i><i class='m' style='left:" + at(p[3]) + "%'></i></div>";
      return row(["<button type='button' class='qd-sym' data-qfm='" + k + "'>" + esc(m.name) + "</button>" + (k === d.best ? "<span class='qd-tag'>best score</span>" : ""), bar].concat(
        p.map(function (v) { return num(v, 1); }), [num(x.mean, 1), share(x.up)], d.target ? [share(x.target.touch)] : [], d.floor ? [share(x.floor.touch)] : []), k === model);
    }));
  }
  function proof(d, keys) {
    var v = d.validation;
    if (!v) return "";
    var near = [21, 63, 126, 252].reduce(function (a, b) { return Math.abs(b - h) < Math.abs(a - h) ? b : a; });
    var own = sample === "own" && v.own, t = own ? v.own : v.pooled;
    var n = t.gbm && t.gbm[near] ? t.gbm[near][6] : 0;
    var head = ["Model", "Score against GBM", "Average miss (MAE)", "RMSE", "Direction right", "Inside P5–P95 (ideal 90%)", "Inside P25–P75 (ideal 50%)"];
    var order = keys.slice().sort(function (a, b) { var x = t[a] && t[a][near], y = t[b] && t[b][near]; return x && y ? x[5] - y[5] : 0; });
    var rows = !n ? ["<tr><td colspan='7'>" + kit.msg("Too little history to test this stock over " + name(near) + ".") + "</td></tr>"] : order.map(function (k) {
      var x = t[k][near], rel = 100 * (x[5] / t.gbm[near][5] - 1);
      return row([esc(d.models[k].name), k === "gbm" ? "baseline" : Math.abs(rel) < 0.05 ? "same" : num(Math.abs(rel), 1) + "% " + (rel < 0 ? "better" : "worse"), pct(x[0], 1), pct(x[1], 1), pct(x[2], 0), pct(x[3], 0), pct(x[4], 0)], k === model);
    });
    if (n && !own) rows.push(row(["No change (benchmark)", "–", pct(v.naive[near][0], 1), "–", "–", "–", "–"]));
    var text = own ? "This stock alone: " + n + " overlapping test windows, too few to rank the models. Use the all-stocks result for that."
      : num(n, 0) + " forecasts on " + v.stocks + " stocks, from " + v.dates[near] + " test dates between " + v.first + " and " + v.made + ". Prices rose in only " + pct(v.naive[near][1], 0) + " of these cases, so always saying “down” would have been right " + pct(100 - v.naive[near][1], 0) + " of the time.";
    return kit.block("Were the models right in the past? (" + name(near) + ")", "Each forecast used only the data available on its date. Misses are in % of the price on that date.",
      "<div class='qf-pick'>" + seg("data-qfs", [["all", "All stocks"], ["own", d.symbol + " only"]].slice(0, v.own ? 2 : 1), own ? "own" : "all") + "</div>" + table(head, rows) + "<p class='qd-note'>" + esc(text) + "</p>");
  }
  function trading(d) {
    var t = d.trading, hs = d.history, out = [];
    var cap = d.models[model].hit;
    out.push(["Next session can trade between", num(t.low, 1) + " and " + num(t.high, 1) + " (" + num(d.limit, 0) + "% daily limit)"]);
    if (t.to_target != null) out.push(["Fewest sessions to reach " + num(d.target, 1), num(t.to_target, 0) + " (limit move every session)"]);
    if (t.to_floor != null) out.push(["Fewest sessions to reach " + num(d.floor, 1), num(t.to_floor, 0) + " (limit move every session)"]);
    out.push(["Sessions with a trade", pct(hs.traded, 0) + " of " + num(hs.sessions, 0)]);
    if (t.value60 != null) out.push(["Typical value traded a day, last 60 sessions", "Rs " + num(t.value60, 0)]);
    out.push(["Simulated days beyond the limit", pct(cap, 2) + (d.cap ? ", cut back to the limit" : ", left as they are")]);
    return table(["Exchange rule or market fact", "Value"], out.map(function (r) { return row(r.map(esc)); }));
  }
  function history_(d) {
    var x = d.history, t = x.tests, p = function (v) { return v < 0.001 ? "below 0.001" : num(v, 3); };
    var rows = [["Mean daily log return", chg(100 * x.mean, 3), "Average of ln(today ÷ yesterday)"],
      ["Annualised return", chg(100 * x.ann_ret, 1), "Uncertain by about ±" + num(200 * x.drift_se, 0) + " points, so it is not used as a forecast"],
      ["Annualised volatility", pct(100 * x.ann_vol, 1), "Daily standard deviation × √" + num(d.year, 0)],
      ["Skewness", num(x.skew, 2), x.skew > 0 ? "Biggest moves were mostly up" : "Biggest moves were mostly down"],
      ["Excess kurtosis", num(x.kurt, 2), x.kurt > 1 ? "More extreme days than a normal curve" : "Close to a normal curve"],
      ["Maximum drawdown", chg(100 * x.mdd, 1), "Deepest fall from a peak"],
      ["Zero-return sessions", share(x.zero, 1), "No trade or no price change"],
      ["Normal returns? (Jarque-Bera)", "p " + p(t.jb), t.jb < 0.05 ? "No: plain GBM understates extreme days" : "Not rejected"],
      ["Autocorrelation? (Ljung-Box)", "p " + p(t.lb), t.lb < 0.05 ? "Yes: ARIMA has something to use" : "None found: past returns do not predict the next"],
      ["Volatility clustering? (Ljung-Box on squares)", "p " + p(t.lb2), t.lb2 < 0.05 ? "Yes: supports GARCH and Heston" : "None found"],
      ["Changing volatility? (ARCH-LM)", "p " + p(t.arch), t.arch < 0.05 ? "Yes: supports GARCH" : "None found"],
      ["Price returns to a level? (ADF on log price)", "p " + p(t.adf_price), t.adf_price < 0.05 ? "Yes: supports mean reversion" : "No evidence, so mean reversion is doubtful"],
      ["Returns stationary? (ADF, KPSS)", "p " + p(t.adf_ret) + ", " + p(t.kpss_ret), t.adf_ret < 0.05 && t.kpss_ret >= 0.05 ? "Yes, as every model here requires" : "Mixed result: treat all models with care"]];
    return table(["Statistic", "Value", "Meaning"], rows.map(function (r) { return row([esc(r[0]), r[1], esc(r[2])]); }), "qf-hist");
  }

  function draw() {
    var d = data;
    if (!d) return;
    var keys = Object.keys(d.models), m = d.models[model], x = m.h[h];
    var tile = function (l, v, s) { return "<div class='qd-tile'><span>" + esc(l) + "</span><b>" + v + "</b><small>" + s + "</small></div>"; };
    var html = "<div class='qd-head'><h2>" + esc(d.symbol) + "</h2>" + (d.kind === "index" ? "" : "<span>" + esc(d.name) + (d.sector ? " · " + esc(d.sector) : "") + "</span>") + "<b>" + num(d.last, 2) + "</b><span class='qd-note'>" + esc(d.date) + "</span></div>" +
      "<p class='qd-note'>These are simulated ranges, not price targets or advice. Adjusted closes, " + num(d.n, 0) + " paths per model, growth assumed: " + (d.drift === "zero" ? "none" : pct(d.drift_year, 1) + " a year") + ". The expected price is above the median because a price can rise without limit but cannot fall below zero, so a few very high paths lift the average.</p>" +
      "<div class='qf-pick'>" + seg("data-qfh", d.horizons.map(function (v) { return [v, name(v)]; }), h) +
      "<select class='qd-in' id='qfModel' aria-label='Model'>" + keys.map(function (k) { return "<option value='" + k + "'" + (k === model ? " selected" : "") + ">" + esc(d.models[k].name) + (k === d.best ? " (best score)" : "") + "</option>"; }).join("") + "</select></div>" +
      "<div class='qd-tiles qf-tiles'>" + tile("Median price", num(x.median, 1), move(x.median / d.start - 1)) + tile("Expected price", num(x.mean, 1), move(x.mean / d.start - 1)) +
      tile("90% range", num(x.pct[0], 0) + "–" + num(x.pct[6], 0), move(x.downside) + " to " + move(x.upside)) + tile("Chance of a rise", share(x.up), "fall: " + share(x.down)) +
      (x.target ? tile("Reaches " + num(d.target, 1), share(x.target.touch), "ends there or " + (d.target >= d.start ? "above" : "higher") + ": " + share(x.target.end)) : "") +
      (x.floor ? tile("Falls below " + num(d.floor, 1), share(x.floor.touch), "ends below: " + share(x.floor.end)) : "") +
      tile("Typical drawdown", move(x.mdd[2]), "1 path in 20: " + move(x.mdd[0])) + "</div>";
    html += kit.block("Where the price could go", esc(m.name) + ", next " + name(h) + ". Green is above the starting price, red is below. Only 1 path in 20 ends above High and 1 in 20 below Low. Move over the chart to see any day.",
      "<div class='qf-fan' id='qfcFan'></div><div class='qd-legend'><span><i class='f2'></i>Dark: half of all paths</span><span><i class='f1'></i>Light: 90% of all paths</span><span><i class='dash'></i>Middle price</span></div>");
    html += kit.block("Seven models compared (" + name(h) + ")", "Thick bar: middle half of prices (P25–P75). Thin bar: P5–P95. Dark mark: median. Vertical line: starting price. Click a model to see it in the charts.", compare(d, keys));
    html += "<div class='qd-cols'>" + kit.block("Where the price may end", "Share of paths ending in each price band after " + name(h) + ". Lines mark the start and your prices.", "<div id='qfcEnd'></div>") +
      kit.block("Simulated paths", "25 of the " + num(d.n, 0) + " paths. Any one of them could happen.", "<div id='qfcPaths'></div>") + "</div>";
    html += "<div class='qd-cols'>" + kit.block("Drawdown on the way", "Deepest fall from a peak within " + name(h) + ", share of paths.", "<div id='qfcDd'></div>") +
      kit.block("Exchange limits and trading", "Facts about trading, not part of the statistics. A simulated price assumes you can trade at it.", trading(d)) + "</div>";
    html += proof(d, keys);
    html += kit.block("What the results mean", "Written from the figures above.", "<dl class='qf-read'>" + d.reading[h].map(function (r) { return "<dt>" + esc(r[0]) + "</dt><dd>" + esc(r[1]) + "</dd>"; }).join("") + "</dl>");
    html += kit.block("What the history shows", esc(d.history.from) + " to " + esc(d.date) + ". A p-value below 0.05 is taken as evidence.", history_(d));
    html += kit.block("Is today's volatility linked to past volatility?", "Autocorrelation of returns and of squared returns. High bars for squared returns mean large moves come in groups.", "<div class='qd-legend'><span><i></i>Squared returns</span><span><i class='b'></i>Returns</span></div><div id='qfcAcf'></div>");
    html += "<p class='qd-note'>The price chart, daily-return distribution and rolling volatility for this stock are under <button type='button' class='qd-sym' data-sym='" + esc(d.symbol) + "'>Stock / index detail</button>. Section 9 of the SOP explains each model.</p>";
    $("qfOut").innerHTML = html;
    redraw();
  }

  // Price history and forecast range, drawn as SVG: price axis on the right, end prices labelled.
  function drawFan() {
    var d = data, box = $("qfcFan");
    if (!d || !box) return;
    var m = d.models[model], W = Math.max(300, box.clientWidth), small = W < 620, H = small ? 300 : 400;
    var R = small ? 82 : 128, T = 18, B = 34, L = 6, pw = W - L - R, ph = H - T - B;
    var steps = [0].concat(d.steps).filter(function (t) { return t <= h; });
    var q = m.fan.map(function (f) { return [d.start].concat(f).slice(0, steps.length); });
    var tail = d.history.tail, back = Math.min(h, tail.length - 1), past = tail.slice(-back - 1);
    var all = past.concat(q[0], q[6], d.target || [], d.floor || []);
    var lo = Math.min.apply(null, all), hi = Math.max.apply(null, all), room = (hi - lo) * 0.07;
    lo = Math.max(0, lo - room); hi += room;
    var x = function (t) { return L + pw * (t + back) / (back + h); }, y = function (v) { return T + ph * (hi - v) / (hi - lo); };
    var line = function (pts) { return "M" + pts.map(function (p) { return p[0].toFixed(1) + "," + p[1].toFixed(1); }).join("L"); };
    var ahead = function (i) { return steps.map(function (t, j) { return [x(t), y(q[i][j])]; }); };
    var band = function (a, b) { return line(ahead(b).concat(ahead(a).reverse())) + "Z"; };
    var hist = past.map(function (v, i) { return [x(i - back), y(v)]; });
    var y0 = y(d.start), x0 = x(0), digits = hi < 100 ? 1 : 0;
    // round price steps
    var raw = (hi - lo) / (small ? 6 : 10), mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10)), step = [1, 2, 2.5, 5, 10].filter(function (k) { return k * mag >= raw; })[0] * mag;
    var svg = "", v, t;
    for (v = Math.ceil(lo / step) * step; v <= hi; v += step) {
      svg += "<line class='g' x1='" + L + "' x2='" + (L + pw) + "' y1='" + y(v) + "' y2='" + y(v) + "'/><text class='ax' data-y='" + y(v) + "' x='" + (L + pw + 8) + "' y='" + (y(v) + 4) + "'>" + num(v, step < 1 ? 1 : 0) + "</text>";
    }
    var gap = h % 21 ? Math.max(1, Math.round(h / 3)) : h === 21 ? 7 : h === 63 ? 21 : h === 126 ? 42 : 63;
    if (small && h / gap > 2) gap *= h / gap === 3 ? 3 : 2;
    for (t = -Math.floor(back / gap) * gap; t <= h; t += gap) if (t) {
      var n = Math.abs(t), txt = n % 21 ? n + " days" : n / 21 + " mo";
      svg += "<text class='ax' text-anchor='" + (t === h ? "end" : t === -back ? "start" : "middle") + "' x='" + x(t) + "' y='" + (H - 10) + "'>" + (t > 0 ? "+" : "−") + txt + "</text>";
    }
    svg = "<defs><clipPath id='qfUp'><rect x='0' y='0' width='" + W + "' height='" + y0 + "'/></clipPath><clipPath id='qfDn'><rect x='0' y='" + y0 + "' width='" + W + "' height='" + H + "'/></clipPath>" +
      "<linearGradient id='qfPast' x1='0' y1='0' x2='0' y2='1'><stop offset='0' class='p1'/><stop offset='1' class='p2'/></linearGradient></defs>" + svg +
      "<path fill='url(#qfPast)' d='" + line(hist.concat([[x0, T + ph], [x(-back), T + ph]])) + "Z'/>" +
      [["qfUp", "up"], ["qfDn", "dn"]].map(function (c) { return "<g clip-path='url(#" + c[0] + ")' class='b " + c[1] + "'><path class='o' d='" + band(0, 6) + "'/><path class='n' d='" + band(2, 4) + "'/></g>"; }).join("");
    [["Target", d.target], ["Lower", d.floor]].forEach(function (k) {
      if (k[1]) svg += "<line class='lv' x1='" + L + "' x2='" + (L + pw) + "' y1='" + y(k[1]) + "' y2='" + y(k[1]) + "'/><text class='lt' x='" + (L + 6) + "' y='" + (y(k[1]) - 6) + "'>" + k[0] + " " + num(k[1], digits) + "</text>";
    });
    svg += "<line class='now' x1='" + x0 + "' x2='" + x0 + "' y1='" + T + "' y2='" + (T + ph) + "'/><path class='past' d='" + line(hist) + "'/><path class='mid' d='" + line(ahead(3)) + "'/>" +
      "<circle class='dot' cx='" + x0 + "' cy='" + y0 + "' r='5'/><text class='nt' text-anchor='middle' x='" + x0 + "' y='" + (H - 10) + "'>Today</text>" +
      "<text class='np' text-anchor='end' x='" + (x0 - 10) + "' y='" + (y0 + (past[Math.max(0, past.length - 4)] > d.start ? 20 : -12)) + "'>" + num(d.start, digits) + "</text>";
    // end prices: keep the labels from covering each other
    var tall = small ? 34 : 38, ends = [["High", 6, "up"], ["Middle", 3, "md"], ["Low", 0, "dn"]].map(function (e) { var p = q[e[1]][steps.length - 1]; return { t: e[0], c: e[2], v: p, at: y(p), y: y(p) }; });
    ends[0].y = Math.min(ends[0].y, ends[1].y - tall - 4); ends[2].y = Math.max(ends[2].y, ends[1].y + tall + 4);
    var over = T + tall / 2 - ends[0].y, under = ends[2].y - (T + ph - tall / 2);
    if (over > 0) { ends[0].y += over; ends[1].y = Math.max(ends[1].y, ends[0].y + tall + 4); ends[2].y = Math.max(ends[2].y, ends[1].y + tall + 4); }
    else if (under > 0) { ends[2].y -= under; ends[1].y = Math.min(ends[1].y, ends[2].y - tall - 4); ends[0].y = Math.min(ends[0].y, ends[1].y - tall - 4); }
    ends.forEach(function (e) {
      var c = Math.round(100 * (e.v / d.start - 1)) || 0;
      svg += "<circle class='e " + e.c + "' cx='" + x(h) + "' cy='" + e.at + "' r='4'/><g class='tag " + e.c + "' data-y='" + e.y + "'><rect x='" + (L + pw + 6) + "' y='" + (e.y - tall / 2) + "' width='" + (R - 8) + "' height='" + tall + "' rx='6'/>" +
        "<text class='tp' x='" + (L + pw + 14) + "' y='" + (e.y - 2) + "'>" + num(e.v, digits) + "</text><text class='tl' x='" + (L + pw + 14) + "' y='" + (e.y + 12) + "'>" + e.t + " " + (c > 0 ? "+" : c < 0 ? "−" : "") + Math.abs(c) + "%</text></g>";
    });
    svg += "<g class='cur' visibility='hidden'><line y1='" + T + "' y2='" + (T + ph) + "'/></g><rect class='hit' x='" + L + "' y='" + T + "' width='" + pw + "' height='" + ph + "'/>";
    box.innerHTML = "<svg width='" + W + "' height='" + H + "' role='img' aria-label='" + esc(d.symbol + ": starts at " + num(d.start, digits) + "; after " + name(h) + " 90% of paths end between " + num(ends[2].v, digits) + " and " + num(ends[0].v, digits) + ", middle " + num(ends[1].v, digits)) + "'>" + svg + "</svg><div class='qf-tip' hidden></div>";
    box.querySelectorAll(".ax[data-y]").forEach(function (a) {       // no axis price under a label
      if (ends.some(function (e) { return Math.abs(e.y - a.dataset.y) < tall / 2 + 5; })) a.remove();
    });
    var tip = box.querySelector(".qf-tip"), cur = box.querySelector(".cur"), hit = box.querySelector(".hit");
    hit.addEventListener("pointermove", function (e) {
      var px = e.clientX - box.getBoundingClientRect().left, day = (px - L) / pw * (back + h) - back, html, at;
      if (day <= 0) { at = Math.max(-back, Math.round(day)); html = "<b>" + (at ? -at + " sessions ago" : "Today") + "</b><span>Price <em>" + num(past[at + back], digits) + "</em></span>"; }
      else {
        var j = 0; steps.forEach(function (s, i) { if (Math.abs(s - day) < Math.abs(steps[j] - day)) j = i; });
        at = steps[j];
        html = "<b>" + (at ? "In " + at + " sessions" : "Today") + "</b><span>High <em>" + num(q[6][j], digits) + "</em></span><span>Middle <em>" + num(q[3][j], digits) + "</em></span><span>Low <em>" + num(q[0][j], digits) + "</em></span><span>Half of paths <em>" + num(q[2][j], digits) + "–" + num(q[4][j], digits) + "</em></span>";
      }
      cur.setAttribute("visibility", "visible"); cur.firstChild.setAttribute("x1", x(at)); cur.firstChild.setAttribute("x2", x(at));
      tip.innerHTML = html; tip.hidden = false;
      var w = tip.offsetWidth; tip.style.left = Math.max(0, x(at) + (x(at) + w + 14 > L + pw ? -w - 12 : 12)) + "px"; tip.style.top = T + 6 + "px";
    });
    hit.addEventListener("pointerleave", function () { tip.hidden = true; cur.setAttribute("visibility", "hidden"); });
  }
  var sizing;
  window.addEventListener("resize", function () { clearTimeout(sizing); sizing = setTimeout(function () { if (st.view === "forecast") drawFan(); }, 150); });

  function redraw() {
    clear();
    var d = data;
    if (!d || !$("qfcFan")) return;
    var m = d.models[model], S = css("--q-s"), B = css("--q-b"), K = css("--ink-2"), line = css("--line");
    var steps = [0].concat(d.steps).filter(function (s) { return s <= h; });
    var fmt = function (n, s) { return { formatter: function (v) { return v == null ? "" : num(v, n) + (s || ""); } }; };
    var axis = function (title) { return { type: "numeric", tickAmount: 8, decimalsInFloat: 0, axisBorder: { show: false }, axisTicks: { show: false }, title: { text: title, style: { fontWeight: 500 } }, tooltip: { enabled: false }, labels: fmt(0) }; };
    drawFan();
    var bins = d.bins[h], w = bins[1] - bins[0];
    kit.chart("qfcEnd", {
      chart: { type: "area", height: 260 }, colors: [S], stroke: { width: 2, curve: "smooth" }, fill: { type: "solid", opacity: 0.18 },
      series: [{ name: "Share of paths", data: m.hist[h].map(function (v, i) { return { x: +(bins[i] + w / 2).toFixed(1), y: v }; }) }],
      xaxis: axis("Price"), yaxis: { min: 0, labels: fmt(0, "%") }, tooltip: { x: { formatter: function (v) { return "About " + num(v, 0); } }, y: fmt(1, "%") },
      annotations: { xaxis: [{ x: d.start, borderColor: K, strokeDashArray: 0, label: { text: "Start", orientation: "horizontal", borderColor: "transparent", style: { background: css("--bg-raised"), color: css("--ink-1") } } }].concat(marks(d, B, "x")) }
    }, charts);
    kit.chart("qfcPaths", {
      chart: { type: "line", height: 260 }, colors: [S], stroke: { width: 1, curve: "straight" }, fill: { type: "solid", opacity: 0.55 },
      series: m.paths.map(function (p, i) { return { name: "Path " + (i + 1), data: [d.start].concat(p).slice(0, steps.length).map(function (v, j) { return { x: steps[j], y: v }; }) }; }),
      xaxis: axis("Sessions from today"), yaxis: { labels: fmt(0) }, tooltip: { enabled: false }, markers: { size: 0, hover: { size: 0 } }
    }, charts);
    var dd = m.dd[h], first = 0;
    while (first < dd.length - 8 && dd[first] < 0.05) first++;
    kit.chart("qfcDd", {
      chart: { type: "bar", height: 260 }, colors: [S], plotOptions: { bar: { columnWidth: "90%", borderRadius: 2 } },
      series: [{ name: "Share of paths", data: dd.slice(first) }],
      xaxis: { categories: dd.slice(first).map(function (v, i) { return -100 + 2.5 * (i + first); }), tickAmount: 8, axisBorder: { show: false }, axisTicks: { show: false }, labels: { rotate: 0, hideOverlappingLabels: true, formatter: function (v) { return num(v, 0) + "%"; } } },
      yaxis: { labels: fmt(0, "%") }, tooltip: { x: { formatter: function (v, o) { var a = -100 + 2.5 * (o.dataPointIndex + first); return "Fall of " + num(-a - 2.5, 1) + "% to " + num(-a, 1) + "%"; } }, y: fmt(1, "%") }
    }, charts);
    kit.chart("qfcAcf", {
      chart: { type: "bar", height: 220 }, colors: [S, B], plotOptions: { bar: { columnWidth: "70%", borderRadius: 1 } }, stroke: { show: true, width: 2, colors: ["transparent"] },
      series: [{ name: "Squared returns", data: d.history.acf2 }, { name: "Returns", data: d.history.acf }],
      xaxis: { categories: d.history.acf.map(function (v, i) { return i + 1; }), axisBorder: { show: false }, axisTicks: { show: false }, title: { text: "Sessions apart", style: { fontWeight: 500 } } },
      yaxis: { labels: fmt(2) }, tooltip: { x: { formatter: function (v) { return v + " sessions apart"; } }, y: fmt(2) },
      annotations: { yaxis: [1, -1].map(function (s) { return { y: s * 1.96 / Math.sqrt(d.history.sessions), borderColor: K, strokeDashArray: 4 }; }) }
    }, charts);
    function marks(d, colour, axisName) {
      return [["Target", d.target], ["Lower price", d.floor]].filter(function (x) { return x[1]; }).map(function (x) {
        var a = { borderColor: colour, strokeDashArray: 4, label: { text: x[0], orientation: "horizontal", borderColor: "transparent", style: { background: css("--bg-raised"), color: css("--ink-1") } } };
        a[axisName] = x[1];
        return a;
      });
    }
  }

  $("qfOut").addEventListener("click", function (e) {
    var b = e.target.closest("button");
    if (!b) return;
    var y = window.scrollY;
    if (b.dataset.qfh) h = +b.dataset.qfh;
    else if (b.dataset.qfm) model = b.dataset.qfm;
    else if (b.dataset.qfs) sample = b.dataset.qfs;
    else return;
    draw(); window.scrollTo(0, y);
  });
  $("qfOut").addEventListener("change", function (e) { if (e.target.id === "qfModel") { model = e.target.value; draw(); } });
  return { show: show, redraw: redraw };
};
