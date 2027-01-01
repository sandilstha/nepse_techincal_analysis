/* Fundamentals -> Company fundamentals, Sector comparison and Intrinsic value.
 * Ids and classes are cf-*. All three tabs read the same sector table, so a company's
 * figure and the sector median beside it always agree. */
(function () {
  "use strict";

  var CFG = window.CF_CONFIG;
  var BASIS = { eps: 1, pe: 1, roe: 1, roa: 1 };           // figures that depend on the profit basis
  var sectors = {}, companies = null, basis = "ttm";
  var co = { sym: "", data: null, fs: "KS", view: "q", n: "8", alone: false, asked: 0 };
  var se = { name: "Commercial Banks", group: "key", sort: "mcap", dir: -1, rank: "roe", data: null };

  var iv = { sym: "", list: null, one: null, sort: "up", dir: -1, loading: false, asked: 0 };

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function commas(v, d) { return v.toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d }); }
  function fmt(v, f) {
    if (v === null || v === undefined) return "–";
    if (f === "pct") return Math.abs(v) >= 10 ? (v > 0 ? "over " : "below −") + "1,000%" : minus(commas(v * 100, 2)) + "%";
    if (f === "x") return minus(commas(v, 2)) + "×";
    if (f === "cr") return minus(commas(v, Math.abs(v) >= 1000 ? 0 : 2));
    return minus(commas(v, 2));
  }
  function day(iso) {
    return iso ? new Date(iso + "T00:00").toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" }) : "–";
  }
  function minus(s) { return s.replace(/^-/, "−"); }
  function val(row, key) { return BASIS[key] ? row[basis][key] : row[key]; }
  function get(url) {
    return fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } }).then(function (r) { return r.json(); });
  }
  function sectorData(name) {
    if (!sectors[name]) {
      sectors[name] = get(CFG.sector + "?sector=" + encodeURIComponent(name)).catch(function (e) {
        delete sectors[name];
        throw e;
      });
    }
    return sectors[name];
  }
  function quantile(sorted, p) {
    var i = (sorted.length - 1) * p, lo = Math.floor(i), hi = Math.ceil(i);
    return sorted[lo] + (sorted[hi] - sorted[lo]) * (i - lo);
  }
  function spread(rows, key) {
    var v = rows.map(function (r) { return val(r, key); }).filter(function (x) { return x !== null && x !== undefined; })
      .sort(function (a, b) { return a - b; });
    if (!v.length) return null;
    return { n: v.length, all: v, q1: quantile(v, 0.25), med: quantile(v, 0.5), q3: quantile(v, 0.75),
             lo: quantile(v, 0.04), hi: quantile(v, 0.96) };
  }
  function ordinal(n) {
    var t = n % 100, s = t > 10 && t < 14 ? "th" : ["th", "st", "nd", "rd"][n % 10] || "th";
    return n + s;
  }
  function place(s, v, better) {                            // 1 = best
    return 1 + s.all.filter(function (x) { return better < 0 ? x < v : x > v; }).length;
  }
  function pick(group, attr, value) {
    [].forEach.call(document.querySelectorAll("[data-cf='" + group + "'] button"), function (b) {
      var on = b.getAttribute(attr) === value;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", on);
    });
  }
  function onPick(group, fn) {
    [].forEach.call(document.querySelectorAll("[data-cf='" + group + "']"), function (seg) {
      seg.addEventListener("click", function (e) {
        var b = e.target.closest("button");
        if (b) fn(b.getAttribute("data-val"));
      });
    });
  }
  function download(name, rows) {
    var text = rows.map(function (r) {
      return r.map(function (c) {
        var s = c === null || c === undefined ? "" : String(c);
        return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
      }).join(",");
    }).join("\r\n");
    var url = URL.createObjectURL(new Blob(["\ufeff" + text], { type: "text/csv;charset=utf-8" }));
    var a = document.createElement("a");
    a.href = url; a.download = name.replace(/[^A-Za-z0-9.]+/g, "_");
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  /* ---- one tooltip for every mark with data-tip ---- */
  function initTip() {
    var tip = document.createElement("div");
    tip.className = "cf-tip"; tip.hidden = true;
    document.body.appendChild(tip);
    function show(e) {
      var t = e.target.closest && e.target.closest("[data-tip]");
      if (!t) { tip.hidden = true; return; }
      tip.textContent = t.getAttribute("data-tip"); tip.hidden = false;
      var r = t.getBoundingClientRect(), w = tip.offsetWidth, left = r.left + r.width / 2 - w / 2;
      tip.style.left = Math.max(8, Math.min(left, document.documentElement.clientWidth - w - 8)) + "px";
      tip.style.top = (r.top > tip.offsetHeight + 12 ? r.top - tip.offsetHeight - 8 : r.bottom + 8) + "px";
    }
    ["panel-company", "panel-compare", "panel-value"].forEach(function (id) {
      el(id).addEventListener("mouseover", show);
      el(id).addEventListener("focusin", show);
      el(id).addEventListener("mouseleave", function () { tip.hidden = true; });
    });
    window.addEventListener("scroll", function () { tip.hidden = true; }, true);
  }

  /* ================= Sector comparison ================= */
  function loadSector() {
    var want = se.name;
    el("cf-se-body").setAttribute("aria-busy", "true");
    sectorData(want).then(function (d) {
      if (want !== se.name) return;
      el("cf-se-body").removeAttribute("aria-busy");
      if (!d.ok) { el("cf-se-body").innerHTML = "<p class='cf-empty'>" + esc(d.error) + "</p>"; return; }
      se.data = d;
      if (!d.metrics.some(function (m) { return m.key === se.sort; })) { se.sort = "mcap"; se.dir = -1; }
      if (!d.metrics.some(function (m) { return m.key === se.rank; })) se.rank = "roe";
      drawSector();
    }).catch(function () {
      el("cf-se-body").removeAttribute("aria-busy");
      el("cf-se-body").innerHTML = "<p class='cf-empty'>Could not load this sector. Check the connection and pick it again.</p>";
    });
  }

  function basisWords() {
    return basis === "ttm" ? "profit of the last 12 months" : "this year's profit so far, scaled to a full year";
  }

  function drawSector() {
    var d = se.data, rows = d.rows;
    el("cf-se-csv").disabled = false;
    var own = document.querySelector("[data-cf='group'] [data-val='own']");
    if (own) own.textContent = d.groups[1].label;
    var top = { bank: ["roe", "pe", "pb", "npl", "car"], insurer: ["roe", "pe", "pb", "claims_ratio", "premium_growth"],
                company: ["roe", "pe", "pb", "net_margin", "revenue_growth"] }[d.family];
    var meta = {}; d.metrics.forEach(function (m) { meta[m.key] = m; });
    var facts = top.map(function (k) {
      var s = spread(rows, k), m = meta[k];
      return "<div><dt>Median " + esc(m.label === m.label.toUpperCase() || /^[A-Z]\/|^[A-Z]{2}/.test(m.label) ? m.label : m.label.toLowerCase()) +
        "</dt><dd>" + (s ? fmt(s.med, m.fmt) : "–") + "</dd><p>" +
        (s && s.n > 3 ? "middle half " + fmt(s.q1, m.fmt) + " to " + fmt(s.q3, m.fmt) : "") + "</p></div>";
    }).join("");
    el("cf-se-body").innerHTML =
      "<div class='cf-headline'><h3>" + esc(d.sector) + ": " + rows.length + (rows.length === 1 ? " company" : " companies") + "</h3>" +
      "<p>Reports of " + esc(d.period) + ", growth against the same months last year. EPS, P/E, ROE and ROA use " + basisWords() +
      ". Prices of " + day(d.price_date) + ".</p></div>" +
      "<dl class='cf-meds'>" + facts + "</dl>" +
      "<div class='cf-key'><span><i class='good'></i>best quarter of the sector</span><span><i class='weak'></i>weakest quarter</span>" +
      "<span>Click a heading to sort, a company to open it.</span></div>" +
      "<div class='cf-scroll' tabindex='0' role='region' aria-label='Every company against the sector'><table class='cf-table cf-compare' id='cf-se-table'></table></div>" +
      "<div class='cf-two'><section><h3>Return against price</h3><p>Higher is more profit on shareholders' money, further left is a lower price for it. The lines are the sector medians.</p>" +
      "<div id='cf-se-plot'></div></section>" +
      "<section><div class='cf-row'><h3>Ranked on one figure</h3><select id='cf-se-rank' class='dsx-select' aria-label='Figure to rank on'>" +
      d.metrics.map(function (m) { return "<option value='" + m.key + "'" + (m.key === se.rank ? " selected" : "") + ">" + esc(m.label) + "</option>"; }).join("") +
      "</select></div><p id='cf-se-rankhelp'></p><div id='cf-se-bars' class='cf-bars'></div></section></div>" + footnotes(d);
    drawTable(); drawPlot(); drawBars();
    el("cf-se-rank").addEventListener("change", function () { se.rank = this.value; drawBars(); });
  }

  function footnotes(d) {
    var out = [], grown = [];
    d.rows.forEach(function (r) {
      if (r.behind) out.push(r.symbol + " last reported " + r.period);
      if (r.old_price) out.push(r.symbol + " last traded " + r.old_price);
      var more = /(\d+)% more shares listed/.exec(r.share_note);
      if (more && +more[1] >= 5) grown.push(r.symbol + " (" + more[1] + "%)");
    });
    d.left_out.forEach(function (x) { out.push(x.symbol + " left out: " + x.why); });
    if (grown.length) out.push("These listed more shares after the report, which lowers EPS and book value per share here: " + grown.join(", "));
    return "<p class='cf-foot'>" + (out.length ? esc(out.join(". ")) + ". " : "") +
      "A dash means the figure is not reported or has no meaning, such as a P/E on a loss, or growth from a loss.</p>";
  }

  function drawTable() {
    var d = se.data, ms = d.metrics.filter(function (m) { return se.group === "all" || m.group === se.group; });
    if (se.group !== "all" && !ms.some(function (m) { return m.key === "mcap"; })) {
      ms = ms.concat(d.metrics.filter(function (m) { return m.key === "mcap"; }));
    }
    var sp = {}; ms.forEach(function (m) { sp[m.key] = spread(d.rows, m.key); });
    var rows = d.rows.slice().sort(function (a, b) {
      if (se.sort === "symbol") return a.symbol < b.symbol ? -se.dir : se.dir;
      var x = se.sort === "price" ? a.price : val(a, se.sort), y = se.sort === "price" ? b.price : val(b, se.sort);
      if (x === null || x === undefined) return 1;
      if (y === null || y === undefined) return -1;
      return (x - y) * se.dir;
    });
    function th(key, label, help, better) {
      var on = key === se.sort;
      return "<th aria-sort='" + (on ? (se.dir < 0 ? "descending" : "ascending") : "none") + "'><button type='button' data-sort='" + key + "'" +
        (help ? " data-tip='" + esc(help + (better > 0 ? ". Higher is better" : better < 0 ? ". Lower is better" : "")) + "'" : "") + ">" +
        esc(label) + "<i>" + (on ? (se.dir < 0 ? "▾" : "▴") : "") + "</i></button></th>";
    }
    var head = "<thead><tr>" + th("symbol", "Company") + th("price", "Price") +
      ms.map(function (m) { return th(m.key, m.label + (m.fmt === "cr" ? " (cr)" : ""), m.help, m.better); }).join("") + "</tr></thead>";
    var med = "<tr class='med'><td>Sector median</td><td></td>" + ms.map(function (m) {
      return "<td>" + (sp[m.key] ? fmt(sp[m.key].med, m.fmt) : "–") + "</td>"; }).join("") + "</tr>";
    var body = rows.map(function (r) {
      return "<tr><td><button type='button' class='cf-link' data-co='" + esc(r.symbol) + "'>" + esc(r.symbol) + "</button><small>" + esc(r.name) + "</small></td><td>" +
        fmt(r.price, "num") + "</td>" + ms.map(function (m) {
          var v = val(r, m.key), s = sp[m.key], c = "";
          if (m.better && s && s.n >= 8 && v !== null && v !== undefined && v !== s.med) {
            if (m.better > 0 ? v >= s.q3 : v <= s.q1) c = "good";
            else if (m.better > 0 ? v <= s.q1 : v >= s.q3) c = "weak";
          }
          return "<td class='" + c + "'>" + fmt(v, m.fmt) + "</td>";
        }).join("") + "</tr>";
    }).join("");
    el("cf-se-table").innerHTML = head + "<tbody>" + med + body + "</tbody>";
  }

  function ticks(lo, hi, n) {
    var step = Math.pow(10, Math.floor(Math.log10((hi - lo) / n))), k = (hi - lo) / n / step;
    step *= k > 5 ? 10 : k > 2 ? 5 : k > 1 ? 2 : 1;
    var out = [];
    for (var v = Math.ceil(lo / step) * step; v <= hi + step * 1e-6; v += step) out.push(Math.round(v / step) * step);
    return out;
  }

  function drawPlot() {
    var pts = se.data.rows.map(function (r) { return { r: r, x: r.pb, y: val(r, "roe") }; })
      .filter(function (p) { return p.x !== null && p.y !== null && p.x !== undefined && p.y !== undefined; });
    var host = el("cf-se-plot");
    if (pts.length < 3) { host.innerHTML = "<p class='cf-empty'>Too few companies to plot.</p>"; return; }
    var sx = spread(se.data.rows, "pb"), sy = spread(se.data.rows, "roe");
    var W = Math.max(300, Math.min(host.clientWidth || 640, 760)), H = W < 460 ? 320 : 400, L = 48, R = 14, T = 12, B = 40;
    var few = pts.length <= 25;
    var x0 = few ? sx.all[0] : sx.lo, x1 = few ? sx.all[sx.n - 1] : sx.hi, y0 = few ? sy.all[0] : sy.lo, y1 = few ? sy.all[sy.n - 1] : sy.hi;
    var px = (x1 - x0) * 0.07 || 1, py = (y1 - y0) * 0.08 || 0.01;
    x0 = Math.max(0, x0 - px); x1 += px; y0 -= py; y1 += py;
    function X(v) { return L + (Math.max(x0, Math.min(x1, v)) - x0) / (x1 - x0) * (W - L - R); }
    function Y(v) { return H - B - (Math.max(y0, Math.min(y1, v)) - y0) / (y1 - y0) * (H - T - B); }
    var g = ticks(x0, x1, 6).map(function (t) {
      return "<text x='" + X(t) + "' y='" + (H - B + 17) + "' text-anchor='middle'>" + (+t.toFixed(2)) + "×</text>"; }).join("") +
      ticks(y0, y1, 6).map(function (t) {
        return "<line class='grid' x1='" + L + "' x2='" + (W - R) + "' y1='" + Y(t) + "' y2='" + Y(t) + "'/><text x='" + (L - 7) + "' y='" + (Y(t) + 4) + "' text-anchor='end'>" + minus(String(+(t * 100).toFixed(1))) + "%</text>";
      }).join("") +
      "<line class='mid' x1='" + X(sx.med) + "' x2='" + X(sx.med) + "' y1='" + T + "' y2='" + (H - B) + "'/>" +
      "<line class='mid' x1='" + L + "' x2='" + (W - R) + "' y1='" + Y(sy.med) + "' y2='" + Y(sy.med) + "'/>" +
      "<text class='ax' x='" + (L + W - R) / 2 + "' y='" + (H - 5) + "' text-anchor='middle'>Price to book</text>";
    pts.sort(function (a, b) { return (b.r.mcap || 0) - (a.r.mcap || 0); });
    var boxes = [], dots = "", names = "", off = 0;
    pts.forEach(function (p) {
      var cls = p.y > sy.med && p.x <= sx.med ? "good" : p.y <= sy.med && p.x > sx.med ? "weak" : "", cx = X(p.x), cy = Y(p.y);
      if (p.x > x1 || p.y > y1 || p.y < y0) off++;
      dots += "<circle class='" + cls + "' cx='" + cx + "' cy='" + cy + "' r='5.5'/><circle class='hit' tabindex='0' data-co='" + esc(p.r.symbol) +
        "' cx='" + cx + "' cy='" + cy + "' r='12' data-tip='" + esc(p.r.symbol + "\nROE " + fmt(p.y, "pct") + ", P/B " + fmt(p.x, "x") + "\nPrice " + fmt(p.r.price, "num")) + "'/>";
      boxes.push([cx - 6, cy - 6, cx + 6, cy + 6]);
    });
    var labels = 0;
    pts.forEach(function (p) {
      if (labels >= 28) return;
      var w = p.r.symbol.length * 6.9 + 2, cx = X(p.x), cy = Y(p.y);
      [[cx + 8, cy - 5], [cx - 8 - w, cy - 5], [cx - w / 2, cy - 19], [cx - w / 2, cy + 8]].some(function (o) {
        var b = [o[0], o[1], o[0] + w, o[1] + 11];
        if (b[0] < L || b[2] > W - R || b[1] < T || b[3] > H - B) return false;
        if (boxes.some(function (q) { return b[0] < q[2] && b[2] > q[0] && b[1] < q[3] && b[3] > q[1]; })) return false;
        boxes.push(b); labels++;
        names += "<text class='nm' x='" + o[0] + "' y='" + (o[1] + 9.5) + "'>" + esc(p.r.symbol) + "</text>";
        return true;
      });
    });
    host.innerHTML = "<svg class='cf-plot' viewBox='0 0 " + W + " " + H + "' role='img' aria-label='Return on equity against price to book, " + pts.length + " companies'>" + g + names + dots + "</svg>" +
      "<div class='cf-key'><span><i class='dot good'></i>above-median return, lower price</span><span><i class='dot weak'></i>below-median return, higher price</span><span><i class='dot'></i>mixed</span></div>" +
      (off ? "<p class='cf-foot'>" + off + " far-off " + (off === 1 ? "company is" : "companies are") + " drawn at the edge; the table has the real figures.</p>" : "");
  }

  function drawBars() {
    var m = se.data.metrics.filter(function (x) { return x.key === se.rank; })[0], s = spread(se.data.rows, m.key), host = el("cf-se-bars");
    el("cf-se-rankhelp").textContent = m.help + (m.better > 0 ? ". Higher is better." : m.better < 0 ? ". Lower is better." : ".");
    if (!s) { host.innerHTML = "<p class='cf-empty'>No company reports this figure.</p>"; return; }
    var rows = se.data.rows.filter(function (r) { var v = val(r, m.key); return v !== null && v !== undefined; })
      .sort(function (a, b) { return (val(b, m.key) - val(a, m.key)) * (m.better < 0 ? -1 : 1); });
    var lo = Math.min(0, s.n > 25 ? s.lo : s.all[0]), hi = Math.max(0, s.n > 25 ? s.hi : s.all[s.n - 1]), w = hi - lo || 1;
    function at(v) { return (Math.max(lo, Math.min(hi, v)) - lo) / w * 100; }
    host.innerHTML = rows.map(function (r, i) {
      var v = val(r, m.key), a = at(Math.min(0, v)), b = at(Math.max(0, v));
      return "<div><span class='no'>" + (i + 1) + "</span><button type='button' class='cf-link' data-co='" + esc(r.symbol) + "'>" + esc(r.symbol) + "</button>" +
        "<span class='bar'><i class='" + (v < 0 ? "neg" : "") + "' style='left:" + a + "%;width:" + Math.max(0.4, b - a) + "%'></i><u style='left:" + at(s.med) + "%'></u></span>" +
        "<b>" + fmt(v, m.fmt) + "</b></div>";
    }).join("");
    el("cf-se-rankhelp").textContent += " The thin mark is the sector median, " + fmt(s.med, m.fmt) + "." +
      (s.all[0] < lo || s.all[s.n - 1] > hi ? " Extreme bars stop at the edge." : "");
  }

  function sectorCsv() {
    var d = se.data;
    if (!d) return;
    download("Sector_" + d.sector + "_" + d.period + ".csv", [["Sector", d.sector], ["Reports of", d.period], ["Prices of", d.price_date],
      ["Profit basis", basis === "ttm" ? "last 12 months" : "annualised"], ["Percent figures", "12 means 12%"], ["Amounts", "Rs crore"], [],
      ["Symbol", "Company", "Report", "Price"].concat(d.metrics.map(function (m) { return m.label; }))
    ].concat(d.rows.map(function (r) {
      return [r.symbol, r.name, r.period, r.price].concat(d.metrics.map(function (m) {
        var v = val(r, m.key);
        return v === null || v === undefined ? "" : m.fmt === "pct" ? +(v * 100).toFixed(4) : v;
      }));
    })));
  }

  /* ================= Company fundamentals ================= */
  function openCompany(sym) {
    var tab = document.querySelector(".dsx-tab[data-tab='company']");
    if (!tab.classList.contains("active")) tab.click();
    loadCompany(sym);
    el("panel-company").scrollIntoView({ block: "start" });
  }

  function loadCompany(sym) {
    sym = (sym || "").trim().toUpperCase();
    if (!sym) return;
    var ask = ++co.asked, body = el("cf-co-body");
    co.sym = sym;
    el("cf-co-input").value = sym;
    body.setAttribute("aria-busy", "true");
    get(CFG.company + "?symbol=" + encodeURIComponent(sym)).then(function (d) {
      if (!d.ok) return [d, null];
      return sectorData(d.sector).then(function (s) { return [d, s]; }, function () { return [d, null]; });
    }).then(function (r) {
      if (ask !== co.asked) return;
      body.removeAttribute("aria-busy");
      if (!r[0].ok) { co.data = null; el("cf-co-csv").disabled = true; body.innerHTML = "<p class='cf-empty'>" + esc(r[0].error) + " Pick a company from the list.</p>"; return; }
      co.data = r[0]; co.sector = r[1] && r[1].ok ? r[1] : null;
      el("cf-co-csv").disabled = false;
      drawCompany();
    }).catch(function () {
      if (ask !== co.asked) return;
      body.removeAttribute("aria-busy");
      body.innerHTML = "<p class='cf-empty'>Could not load " + esc(sym) + ". Check the connection and try again.</p>";
    });
  }

  function track(s, v) {
    var far = 2 * (s.q3 - s.q1), lo = Math.max(s.all[0], s.q1 - far), hi = Math.min(s.all[s.n - 1], s.q3 + far), w = hi - lo || 1;
    function at(x) { return Math.max(0, Math.min(100, (x - lo) / w * 100)); }
    return "<span class='cf-track' aria-hidden='true'><i class='half' style='left:" + at(s.q1) + "%;width:" + (at(s.q3) - at(s.q1)) + "%'></i>" +
      "<i class='med' style='left:" + at(s.med) + "%'></i><i class='me' style='left:" + at(v) + "%'></i></span>";
  }

  function drawCompany() {
    var d = co.data, S = co.sector, row = S && S.rows.filter(function (r) { return r.symbol === d.symbol; })[0], html = "";
    var last = d.periods[0];
    html += "<div class='cf-headline'><h3>" + esc(d.name) + " <span>" + esc(d.symbol) + "</span></h3><p>" +
      "<button type='button' class='cf-link' data-se='" + esc(d.sector) + "'>" + esc(d.sector) + "</button>. Latest report " + last.fy + " Q" + last.q +
      (row && row.price ? ". Price Rs " + fmt(row.price, "num") + (row.old_price ? ", last traded " + esc(row.old_price) : " on " + day(S.price_date)) : "") +
      ". <a href='/stock/" + encodeURIComponent(d.symbol) + "/'>Open in Stock 360</a></p></div>";
    if (row) {
      html += "<div class='cf-facts'>" + S.metrics.filter(function (m) {
        return m.group !== "size" || m.key === "mcap" || m.key === "profit";
      }).map(function (m) {
        var v = val(row, m.key), s = spread(S.rows, m.key);
        if (v === null || v === undefined) {
          return "<div data-tip='" + esc(m.help) + "'><h4>" + esc(m.label) + "</h4><b class='none'>–</b><span class='cf-track'></span><small>" +
            (m.key === "pe" && row[basis].eps <= 0 ? "loss, so no P/E" : m.key === "profit_growth" ? "loss in the same months last year" : "not available") + "</small></div>";
        }
        return "<div data-tip='" + esc(m.help) + "'><h4>" + esc(m.label) + (m.fmt === "cr" ? " (cr)" : "") + "</h4><b>" + fmt(v, m.fmt) + "</b>" +
          (s && s.n > 3 ? track(s, v) + "<small>median " + fmt(s.med, m.fmt) + (m.better || m.group === "size" ? ", " + ordinal(place(s, v, m.better)) + " of " + s.n : "") + "</small>"
            : "<span class='cf-track'></span><small></small>") + "</div>";
      }).join("") + "</div><div class='cf-key'><span><i class='half'></i>middle half of the sector</span><span><i class='med'></i>median</span><span><i class='me'></i>" +
        esc(d.symbol) + "</span><span>EPS, P/E, ROE and ROA use " + basisWords() + ".</span></div>" +
        (row.share_note ? "<p class='cf-foot'>" + esc(row.share_note) + (/more shares listed/.test(row.share_note) ? ", so EPS and book value per share are spread over more shares than in the report" : "") + ".</p>" : "");
    } else {
      html += "<p class='cf-empty'>The figures against the sector could not be worked out. The statements below are complete.</p>";
    }
    html += "<div class='cf-charts' id='cf-co-charts'></div><div id='cf-co-stmt'></div>";
    el("cf-co-body").innerHTML = html;
    drawCharts(); drawStatement();
  }

  function shown() {                                         // indexes of the periods on screen, newest first
    var idx = [];
    co.data.periods.forEach(function (p, i) { if (co.view === "q" || p.q === 4) idx.push(i); });
    return co.n === "all" ? idx : idx.slice(0, +co.n);
  }

  function drawCharts() {
    var d = co.data, idx = shown().slice(0, 24).reverse(), yearly = co.view === "y";
    function name(i) { return d.periods[i].fy + (yearly ? "" : " Q" + d.periods[i].q); }
    function chart(title, sub, key, f, bars) {
      var pts = idx.map(function (i) { return { i: i, v: d.series[i][key] }; }), have = pts.filter(function (p) { return p.v !== null; });
      var out = "<section><h4>" + title + "</h4><p>" + sub + "</p>";
      if (!have.length) return out + "<p class='cf-empty'>Not enough reports to draw this.</p></section>";
      var W = 420, H = 170, L = 6, R = 6, T = 20, B = 20, vs = have.map(function (p) { return p.v; });
      var lo = Math.min.apply(null, vs), hi = Math.max.apply(null, vs);
      if (bars || lo > 0 && lo < hi * 0.5) lo = Math.min(0, lo);
      if (bars) hi = Math.max(0, hi);
      if (hi === lo) hi = lo + (Math.abs(lo) || 1);
      if (!bars && lo !== 0) lo -= (hi - lo) * 0.15;
      var step = (W - L - R) / pts.length;
      function X(k) { return L + step * (k + 0.5); }
      function Y(v) { return H - B - (v - lo) / (hi - lo) * (H - T - B); }
      var svg = lo <= 0 && hi >= 0 ? "<line class='zero' x1='0' x2='" + W + "' y1='" + Y(0) + "' y2='" + Y(0) + "'/>" : "", path = "", pen = false, marks = "";
      pts.forEach(function (p, k) {
        if (p.v === null) { pen = false; return; }
        if (bars) {
          var bw = Math.min(26, step * 0.62), y = Math.min(Y(p.v), Y(0));
          marks += "<rect class='" + (p.v < 0 ? "neg" : "") + "' x='" + (X(k) - bw / 2) + "' y='" + y + "' width='" + bw + "' height='" + Math.max(1, Math.abs(Y(p.v) - Y(0))) + "' rx='2'/>";
        } else {
          path += (pen ? "L" : "M") + X(k) + " " + Y(p.v); pen = true;
          marks += "<circle cx='" + X(k) + "' cy='" + Y(p.v) + "' r='3.5'/>";
        }
      });
      var tail = pts[pts.length - 1];
      if (tail.v !== null) marks += "<text class='end' x='" + (W - R) + "' y='" + Math.max(12, Math.min(Y(tail.v), bars ? Y(0) : H) - 8) + "' text-anchor='end'>" + fmt(f === "cr" ? tail.v / 1e4 : tail.v, f) + "</text>";
      pts.forEach(function (p, k) {
        marks += "<rect class='hit' x='" + (X(k) - step / 2) + "' y='0' width='" + step + "' height='" + H + "' data-tip='" + name(p.i) + "\n" + (p.v === null ? "not available" : fmt(f === "cr" ? p.v / 1e4 : p.v, f) + (f === "cr" ? " crore" : "")) + "'/>";
      });
      return out + "<svg viewBox='0 0 " + W + " " + H + "' role='img' aria-label='" + title + "'>" + svg + "<path d='" + path + "'/>" + marks +
        "<text x='" + L + "' y='" + (H - 4) + "'>" + name(idx[0]) + "</text><text x='" + (W - R) + "' y='" + (H - 4) + "' text-anchor='end'>" + name(idx[idx.length - 1]) + "</text></svg></section>";
    }
    el("cf-co-charts").innerHTML =
      chart("Net profit", yearly ? "Full year, Rs crore" : "Each quarter on its own, Rs crore", yearly ? "profit" : "alone", "cr", true) +
      chart("EPS", "Last 12 months, Rs, on today's shares", "eps", "num", false) +
      chart("Return on equity", "Last 12 months", "roe", "pct", false);
  }

  function cell(values, i, fs) {                              // one figure, with "each quarter alone" applied
    var v = values[i], p = co.data.periods[i];
    if (fs !== "IS" || !co.alone || co.view === "y" || v === null || p.q === 1) return v;
    var b = co.data.periods[i + 1];
    return b && b.ad === p.ad && b.q === p.q - 1 && values[i + 1] !== null ? v - values[i + 1] : null;
  }

  function drawStatement() {
    var d = co.data, st = d.statements[co.fs], idx = shown();
    el("cf-co-stmt").innerHTML = "<div class='cf-scroll' tabindex='0' role='region' aria-label='" + esc(st.label) + "'><table class='cf-table'>" +
      "<thead><tr><th>" + esc(st.label) + "</th>" + idx.map(function (i) {
        var p = d.periods[i];
        return "<th>" + p.fy + (co.view === "y" ? "" : " Q" + p.q) + "<small>" + p.ad + "</small></th>"; }).join("") + "</tr></thead><tbody>" +
      (st.rows.map(function (r) {
        if (!idx.some(function (i) { return r.values[i]; })) return "";
        return "<tr class='" + (r.total ? "tot" : "") + "'><td>" + esc(r.name.replace(/\s*\(Rs\.? ?'?000\)/i, "")) + "</td>" + idx.map(function (i) {
          var v = cell(r.values, i, co.fs);
          return "<td class='" + (v < 0 ? "neg" : "") + "'>" + (r.fmt === "rs000" && v !== null ? minus(commas(v / 1e4, 2)) : fmt(v, r.fmt)) + "</td>";
        }).join("") + "</tr>";
      }).join("") || "<tr><td>Nothing reported for these periods.</td></tr>") + "</tbody></table></div>" +
      "<p class='cf-foot'>Amounts in Rs crore, as filed. " + (co.fs === "IS" ? (co.view === "y" ? "Full years." : co.alone ? "Each quarter on its own: the year to date less the quarter before." : "Each column is the year to date, so Q3 covers nine months.") :
        co.fs === "KS" ? "As printed in the reports: EPS is annualised and the market price is the one on the report date." : "") + "</p>";
    var alone = document.querySelector("[data-cf='alone']");
    alone.hidden = co.fs !== "IS" || co.view === "y";
  }

  function companyCsv() {
    var d = co.data, idx = shown();
    if (!d) return;
    var out = [["Company", d.name], ["Symbol", d.symbol], ["Amounts", "Rs '000 as filed"], ["Percent figures", "12 means 12%"], []];
    ["KS", "IS", "BS"].forEach(function (fs) {
      var st = d.statements[fs];
      out.push([st.label].concat(idx.map(function (i) { return d.periods[i].fy + " Q" + d.periods[i].q; })));
      st.rows.forEach(function (r) {
        out.push([r.name].concat(idx.map(function (i) { var v = cell(r.values, i, fs); return v === null ? "" : r.fmt === "pct" ? +(v * 100).toFixed(4) : v; })));
      });
      out.push([]);
    });
    download("Fundamentals_" + d.symbol + ".csv", out);
  }

  /* ================= Intrinsic value =================
   * The server works everything out (services/intrinsic_value.py); this only lays it out. */
  function loadValues() {
    var body = el("cf-iv-body");
    if (iv.list) { drawValues(); return; }
    if (iv.loading) return;
    iv.loading = true;
    body.innerHTML = "<p class='cf-empty'>Loading…</p>";
    get(CFG.value).then(function (d) {
      iv.loading = false;
      if (d.ok) { iv.list = d; drawValues(); } else body.innerHTML = "<p class='cf-empty'>" + esc(d.error) + "</p>";
    }).catch(function () {
      iv.loading = false;
      body.innerHTML = "<p class='cf-empty'>Could not load the values. Check the connection and open the tab again.</p>";
    });
  }
  var COLUMNS = [["symbol", "Company"], ["price", "Price"], ["value", "Value"], ["up", "Upside"], ["verdict", "Verdict"], ["confidence", "Confidence"],
    ["high", "Lowest to highest"], ["driver", "Leans on one method"]];
  var TRUST = { High: 3, Medium: 2, Low: 1 };
  function valueOf(r, k) {
    if (k === "symbol") return r.s;
    if (k === "confidence") return TRUST[r.confidence] || null;
    if (k === "driver") return r.driver ? r.driver.name : null;
    return r[k];
  }
  function valueRows() {
    var sector = el("cf-iv-sector").value, verdict = el("cf-iv-verdict").value, k = iv.sort;
    return iv.list.rows.filter(function (r) { return (!sector || r.sector === sector) && (!verdict || r.verdict === verdict); })
      .sort(function (a, b) {
        var x = valueOf(a, k), y = valueOf(b, k);
        if (x === null || x === undefined) return y === null || y === undefined ? (a.s < b.s ? -1 : 1) : 1;
        if (y === null || y === undefined) return -1;
        return (x < y ? -1 : x > y ? 1 : 0) * iv.dir || (a.s < b.s ? -1 : 1);
      });
  }
  function sign(v) { return v === null ? "–" : (Math.round(v * 1000) > 0 ? "+" : "") + minus(commas(v * 100, 1)).replace(/^−0\.0$/, "0.0") + "%"; }
  function count(n, one, many) { return n + " " + (n === 1 ? one : many || one); }

  function drawValues() {
    var d = iv.list, rows = valueRows(), n = {}, low = rows.filter(function (r) { return r.confidence === "Low"; }).length;
    rows.forEach(function (r) { n[r.verdict] = (n[r.verdict] || 0) + 1; });
    var old = rows.filter(function (r) { return r.old_price; });
    var words = [["Undervalued", "undervalued"], ["Fairly valued", "fairly valued"], ["Overvalued", "overvalued"], ["Loss-making", "loss-making"], ["Not enough data", "without enough data"]]
      .filter(function (w) { return n[w[0]]; }).map(function (w) { return n[w[0]] + " " + w[1]; }).join(", ");
    el("cf-iv-csv").disabled = !rows.length;
    el("cf-iv-body").innerHTML = "<div class='yr calm iv'><div><h3>Intrinsic value of " + count(rows.length, "company", "companies") + "</h3>" +
      "<p>" + (words ? words.charAt(0).toUpperCase() + words.slice(1) + ", at the prices of " + day(d.price_date) + ". " : "") +
      (low ? "Confidence is low for " + (low === rows.length ? "all of them" : low + " of them") + ", because the methods disagree widely. " : "") +
      "Click a company to see how its value is worked out.</p></div>" +
      (!rows.length ? "<p class='cf-empty'>No company has this verdict in this sector. Pick another verdict or sector.</p>" :
        "<div class='yr-scroll iv-scroll' tabindex='0' role='region' aria-label='Intrinsic value of every company'><table class='yr-table iv-list'><thead><tr>" +
        COLUMNS.map(function (c) {
          var on = iv.sort === c[0];
          return "<th" + (/verdict|confidence|driver/.test(c[0]) ? " class='l'" : "") + " aria-sort='" + (on ? (iv.dir < 0 ? "descending" : "ascending") : "none") + "'><button type='button' class='so-sort' data-ivsort='" + c[0] + "'>" +
            c[1] + (on ? (iv.dir < 0 ? "\u00a0▾" : "\u00a0▴") : "") + "</button></th>";
        }).join("") + "</tr></thead><tbody>" + rows.map(function (r) {
          var head = "<td><button type='button' class='nrb-pick' data-iv='" + esc(r.s) + "'>" + esc(r.s) + "</button> <small>" + esc(r.name) + "</small></td><td>" + fmt(r.price) + "</td><td class='v'>" + fmt(r.value) + "</td>";
          return "<tr>" + head + "<td>" + sign(r.up) + "</td><td class='l'>" + esc(r.verdict) + "</td><td class='l'>" + (r.confidence || "–") + "</td><td>" +
            (r.low === null ? "–" : commas(r.low, 0) + " to " + commas(r.high, 0)) + "</td><td class='l'>" + (r.driver ? esc(r.driver.name) : "") + "</td></tr>";
        }).join("") + "</tbody></table></div>") +
      "<p class='yr-foot'>Rs a share. Undervalued: the price is at least 15% below the value. Overvalued: at least 15% above it. Loss-making: a loss over the last 12 months. A method is named in the last column when the value would move by a third or more, or the verdict would change, without it. " +
      "In our three-year test the verdicts did not pick the better shares; a company's page shows the result. " +
      (old.length ? "Old prices, last traded: " + old.map(function (r) { return esc(r.s) + " " + esc(r.old_price); }).join(", ") + ". " : "") +
      (d.left_out.length ? "Not valued, no recent statements: " + d.left_out.map(function (x) { return esc(x.symbol); }).join(", ") + "." : "") + "</p></div>";
  }

  /* One company opens full screen over the list, so the list stays where the reader left it. It gets its
   * own address: the browser's Back button returns to the list. ``quiet``: the address is already right. */
  function loadValue(sym, own, quiet) {
    sym = (sym || "").trim().toUpperCase();
    if (!sym) return;
    var ask = ++iv.asked, box = el("cf-iv-window"), body = el("cf-iv-one"), same = sym === iv.sym && iv.one;
    if (!same) {
      iv.sym = sym; iv.one = null; el("cf-iv-onecsv").disabled = true;
      el("cf-iv-title").textContent = sym; el("cf-iv-sub").textContent = el("cf-iv-group").textContent = "";
      body.innerHTML = "<p class='cf-empty'>Loading…</p>";
    }
    el("cf-iv-input").value = "";
    if (!box.open) {
      box.showModal();
      if (!quiet) history.pushState({ iv: sym }, "", "?tab=value&c=" + encodeURIComponent(sym));
    }
    if (!same) box.scrollTop = 0;
    body.setAttribute("aria-busy", "true");
    var url = CFG.value + "?symbol=" + encodeURIComponent(sym);
    if (own) url += "&r=" + encodeURIComponent(own.r) + "&g=" + encodeURIComponent(own.g);
    get(url).then(function (d) {
      if (ask !== iv.asked) return;
      body.removeAttribute("aria-busy");
      if (!d.ok && same) { el("cf-iv-warn").textContent = d.error; return; }             // keep the figures, say what to enter
      if (!d.ok) { body.innerHTML = "<p class='cf-empty'>" + esc(d.error) + "</p>"; return; }
      iv.one = d; el("cf-iv-onecsv").disabled = false;
      drawValue();
    }).catch(function () {
      if (ask !== iv.asked) return;
      body.removeAttribute("aria-busy");
      if (same) el("cf-iv-warn").textContent = "Could not work it out. Check the connection and try again.";
      else body.innerHTML = "<p class='cf-empty'>Could not load " + esc(sym) + ". Check the connection and try again.</p>";
    });
  }
  function closedValue() {                                 // by the button, Esc or Back
    if (el("cf-iv-window").open) return;                   // another company was opened meanwhile
    iv.asked++; iv.sym = ""; iv.one = null;
    if (history.state && history.state.iv) history.back();
    else if (/[?&]c=/.test(location.search)) history.replaceState(null, "", "?tab=value");      // it was opened by a link
  }
  function pc(v, d) { return minus(commas(v * 100, d === undefined ? 2 : d)) + "%"; }
  function more(title, html) { return "<details class='calm-more'><summary>" + title + "</summary>" + html + "</details>"; }
  function table(cls, head, rows) {
    return "<div class='yr-scroll'><table class='yr-table " + cls + "'>" + (head ? "<thead><tr>" + head.map(function (h) { return "<th>" + h + "</th>"; }).join("") + "</tr></thead>" : "") +
      "<tbody>" + rows.map(function (r) { return typeof r === "string" ? r : "<tr" + (r.cls ? " class='" + r.cls + "'" : "") + ">" + r.map(function (c) { return "<td>" + c + "</td>"; }).join("") + "</tr>"; }).join("") + "</tbody></table></div>";
  }
  function total(cells) { cells.cls = "total"; return cells; }

  function panel(title, side, html) {
    return "<section class='iv-panel'><header><h4>" + title + "</h4><small>" + side + "</small></header>" + html + "</section>";
  }
  function signed(v) { return (v < 0 ? "− " : "+ ") + commas(Math.abs(v), 2); }        // "567.65 − 61.07"

  function drawValue() {
    var d = iv.one, sum = 0, group = "", up = d.up === null ? "" : d.up < 0 ? " class='down'" : " class='up'";
    var share = function (m) { return pc(m.weight / d.weight); };
    d.methods.forEach(function (m) { if (m.used) sum += m.weight * m.value; });
    var when = d.old_price ? "last traded " + esc(d.old_price) : day(d.price_date) + (d.price_bs ? " (" + esc(d.price_bs) + ")" : "");
    el("cf-iv-group").textContent = d.sector;
    el("cf-iv-title").innerHTML = esc(d.s) + " <small>" + esc(d.name) + "</small>";
    el("cf-iv-sub").innerHTML = "Results of " + esc(d.period) + (d.behind ? ", older than most in its sector" : "") + ". " + (d.price ? "Price of " + when + ". " : "") +
      "<button type='button' class='calm-back' data-ivco='" + esc(d.s) + "'>Open its fundamentals</button>";
    var warn = d.driver ? "<p class='iv-warn'><b>" + esc(d.driver.name) + " drives this value.</b> Without that one method it would be Rs " + commas(d.driver.without, 2) + " instead of Rs " + fmt(d.value) +
      (d.driver.verdict !== d.verdict ? ", and the verdict would be " + d.driver.verdict.toLowerCase() : "") + ".</p>" : "";
    var note = d.note ? "<p class='yr-foot'>" + esc(d.note) + "." + (/more shares listed/.test(d.note) ? " If those were paid for, the money is not in the book value yet, so the value reads a little low." : "") + "</p>" : "";
    var cards = [
      ["", "Price", d.price ? "Rs " + fmt(d.price) : "–", d.price ? when : "no recent price"],
      [" class='main'", "Intrinsic value", d.value === null ? "–" : "Rs " + fmt(d.value), d.value === null ? "fewer than three methods can be used" : "the blend of " + count(d.n, "method", "methods")],
      [up, "Upside", d.up === null ? "–" : (d.up > 0 ? "+" : "") + pc(d.up), "intrinsic value ÷ price − 1"],
      ["", "Margin of safety", d.value && d.price ? pc(1 - d.price / d.value) : "–", "1 − price ÷ intrinsic value"],
      ["", "Verdict", esc(d.verdict), d.verdict === "Loss-making" ? "a loss over the last twelve months" : d.under === null ? "" : "under at Rs " + fmt(d.under) + " or less, over at Rs " + fmt(d.over) + " or more"],
      ["", "Confidence", d.confidence || "–", d.low === null ? "" : fmt(d.low) + " to " + fmt(d.high) + ": the highest is " + commas(d.high / d.low, 2) + "× the lowest"]];
    var every = d.methods.map(function (m) {
      var head = m.group === group ? "" : esc(m.group);
      group = m.group;
      return "<tr" + (m.used ? "" : " class='off'") + "><td class='g'>" + head + "</td><td>" + esc(m.name) + "</td><td class='l'>" + (m.why ? "Cannot be used: " + esc(m.why) : esc(m.how)) + "</td><td>" + fmt(m.value) + "</td><td>" +
        (m.used ? share(m) : m.weight ? "left out" : "no weight") + "</td></tr>";
    }).join("");
    var blend = d.methods.filter(function (m) { return m.used; }).map(function (m) { return [esc(m.name), fmt(m.value), m.weight, share(m), commas(m.weight * m.value, 2)]; });
    if (d.value !== null) blend.push(total(["Intrinsic value", fmt(d.value), d.weight, "100%", commas(sum, 2)]));
    el("cf-iv-one").innerHTML = "<dl class='iv-cards'>" + cards.map(function (c) { return "<div" + c[0] + "><dt>" + c[1] + "</dt><dd>" + c[2] + "</dd><dd class='s'>" + c[3] + "</dd></div>"; }).join("") + "</dl>" +
      (warn || note ? "<div>" + warn + note + "</div>" : "") +
      "<div class='iv-two'>" +
        panel("What it is worked from", "our own statements, prices and dividends", "<dl class='iv-from'>" + d.facts.map(function (f) { return "<div><dt>" + esc(f[0]) + " <small>" + esc(f[2]) + "</small></dt><dd>" + esc(f[1]) + "</dd></div>"; }).join("") + "</dl>") +
        panel("The blend", "each method's weight is its sector's; a method with no value, or nil or below, drops out", table("iv-nums", ["Method", "Value (Rs)", "Weight", "Share", "Weight × value"], blend) +
          "<p class='yr-foot'>" + (d.value === null ? "Fewer than three methods can be used, so there is no value for it. " :
            "Intrinsic value = the total of weight × value ÷ the total weight = <b>Rs " + fmt(d.value) + "</b>. With a band of 15%: undervalued at a price of Rs " + fmt(d.under) + " or less, overvalued at Rs " + fmt(d.over) + " or more; " +
            (d.price ? "the price is Rs " + fmt(d.price) : "there is no recent price") + ". ") +
          "A loss over the last twelve months reads “Loss-making” whatever the value. Confidence: high with six or more methods and the highest at most twice the lowest; medium with four or more and at most three times; else low.</p>" +
          "<form class='iv-own' novalidate><h4>Try your own rates</h4><label>Cost of equity, r, % a year <input id='cf-iv-r' class='dsx-select' type='number' min='3' max='40' step='0.1' value='" + +(d.r * 100).toFixed(2) + "'></label>" +
          "<label>Growth limit, g, % a year <input id='cf-iv-g' class='dsx-select' type='number' min='0' max='20' step='0.1' value='" + +(d.g_limit * 100).toFixed(2) + "'></label>" +
          "<button type='submit' class='dsx-csv'>Work out again</button>" + (d.own_rates ? "<button type='button' class='calm-back' data-ivreset>Back to the sector's own</button>" : "") + "<span id='cf-iv-warn' role='status'></span></form>") + "</div>" +
      panel("Every method", "Rs a share, worked out with the company's own figures; grey rows are not part of the value",
        "<div class='yr-scroll'><table class='yr-table iv-every'><thead><tr><th>Group</th><th class='l'>Method</th><th class='l'>Worked out</th><th>Value (Rs)</th><th>In the blend</th></tr></thead><tbody>" + every + "</tbody></table></div>") +
      cashHtml(d) + residualHtml(d) + trustHtml(d) + howHtml();
  }
  function valueBy(d, key) { return d.methods.filter(function (m) { return m.key === key; })[0].value; }
  function today(d, t) { return commas(1 / Math.pow(1 + d.r, t), 4); }                  // what Rs 1 in year t is worth now
  function cashHtml(d) {
    var c = d.cash, value = valueBy(d, "fcfe"), g = pc(d.g_used), cr = function (v) { return minus(commas(v || 0, 2)); };
    if (!c) return panel("Free cash flow to equity", "", "<p>Cannot be worked out: " + esc(d.methods.filter(function (m) { return m.key === "fcfe"; })[0].why) + ".</p>");
    return panel("Free cash flow to equity", "full years from the balance sheets, Rs crore; a share on today's listed shares",
      table("iv-nums", ["Fiscal year", "Net profit", "Depreciation", "Capital spending", "Working capital up", "Net borrowing", "Free cash flow", "A share (Rs)"], c.years.map(function (y) {
        return [y.fy, cr(y.profit), cr(y.depreciation), cr(y.spending), cr(y.working), cr(y.borrowing), cr(y.free), "<b>" + cr(y.share) + "</b>"];
      })) +
      "<p class='yr-foot'>Free cash flow = net profit + depreciation − capital spending − the rise in working capital + net new borrowing; capital spending = the change in net fixed assets + depreciation. " +
      "Cash, fixed deposits and short-term investments are not working capital. " + (c.base === null ? "The newest of these years is too old to use." : "Base: average of " + count(c.years.length, "full year", "full years") + " = <b>" + fmt(c.base) + "</b> a share" +
      (c.base <= 0 ? ", which is below zero, so this method is not used." : ".")) + (c.no_debt ? " No borrowings in its balance sheets." : "") + "</p>" +
      (!c.rows.length ? "" : table("iv-nums", ["Year", "Free cash flow (Rs)", "Discount factor", "Present value (Rs)"], c.rows.map(function (r) { return [r[0], fmt(r[1]), today(d, r[0]), fmt(r[2])]; }).concat([
          ["After year " + c.rows.length, fmt(c.after * Math.pow(1 + d.r, c.rows.length)), today(d, c.rows.length), fmt(c.after)], total(["Value", "", "", fmt(value)])])) +
        "<p class='yr-foot'>Year t = base × (1 + " + pc(c.growth) + ")^t, discounted at r = " + pc(d.r) + "; after year 5 it grows at g = " + g + " for ever: year 5 × (1 + g) ÷ (r − g). " +
        "The first five years grow by what the profit it does not pay out in cash can earn (" + pc(c.payout, 0) + " is paid out), held between g and 10%." +
        (c.hydro ? " A hydro licence runs 30 to 35 years, so a value for ever overstates a hydro company." : "") + "</p>"));
  }
  function residualHtml(d) {
    if (!d.residual) return "";
    var value = valueBy(d, "residual"), book = d.residual[0][2], roe = d.roe;
    return panel("Residual income", "return on equity (ROE) moves in a straight line from " + pc(roe) + " today to r = " + pc(d.r) + " over 10 years",
      table("iv-nums iv-res", ["Year", "ROE", "Book value at the start", "Return above r", "Discount factor", "Present value"], d.residual.map(function (r) { return [r[0], pc(r[1]), fmt(r[2]), fmt(r[3]), today(d, r[0]), fmt(r[4])]; }).concat([
        "<tr class='total'><td colspan='5'>Value = book value " + fmt(book) + " " + signed(value - book) + " present values + 0.00 after year 10</td><td>" + fmt(value) + "</td></tr>"])) +
      "<p class='yr-foot'>Return above r = (ROE − r) × book value at the start; each year book value grows by the lower of g (" + pc(d.g_used) + ") and that year's ROE, so a loss shrinks it. ROE reaches r, so nothing is left above r after the last year.</p>");
  }
  function trustHtml(d) {
    var T = d.test;
    return more("How far to trust this", "<p>We replayed this page at the end of three past Decembers, using only what was known then, and followed every company for 12 months. " +
      "<b>The verdict did not pick the better shares:</b> of " + T.over[0] + " overvalued cases, " + T.over[1] + " beat the market's middle company, which is half.</p>" +
      table("iv-nums", ["Middle change over 12 months"].concat(T.starts.map(function (s) { return "from " + s; })), T.groups.map(function (g) {
        return [g[0]].concat(g[1].map(function (v) { return (v[0] > 0 ? "+" : "") + minus(String(v[0])) + "% <small>" + v[1] + " companies</small>"; }));
      })) +
      "<p>Shares that were cheap by value rose less than the others in the rising year, and rose a little in the two years when most shares fell. Banks were the largest group among them. Starting in September instead was no steadier. " +
      "Three years is a short test, so do not buy or sell on the verdict alone. Bonus and right shares and cash dividends are counted.</p>");
  }
  function howHtml() {
    return more("How it works", "<ol><li>Fifteen methods each give a value a share. Each sector has its own weights: residual income counts most for banks and insurers, free cash flow for hydropower.</li>" +
      "<li>The value is the weighted average of the methods that give a figure above zero. At least three are needed.</li>" +
      "<li>The return an investor asks for is the ten-year average of the 364-day Treasury bill plus the sector's risk premium. Long-run growth is the sector's limit, or the company's return on equity when that is lower.</li>" +
      "<li>The verdict compares the price with the value: 15% or more below is undervalued, 15% or more above is overvalued.</li>" +
      "<li>Confidence is high when six or more methods agree within 2 times, medium when four or more agree within 3 times, otherwise low.</li>" +
      "<li>Moving a fixed deposit or a short-term investment is not cash earned, so it is not counted in free cash flow.</li>" +
      "<li>A year is left out of free cash flow when its working capital moved by more than the company's own equity: that is a change of headings in the report, not cash.</li></ol>" +
      "<p>Everything comes from our own data: filed statements, listed shares, closing prices, declared dividends, our projected profit and dividends, and Nepal Rastra Bank's Treasury bill auctions.</p>");
  }

  function oneCsv() {
    var d = iv.one;
    if (d) {
      download("Intrinsic_value_" + d.s + ".csv", [["Company", d.name], ["Symbol", d.s], ["Sector", d.sector], ["Report", d.period], ["Price", d.price], ["Intrinsic value", d.value], ["Verdict", d.verdict], ["Confidence", d.confidence], [],
        ["Method", "Calculation", "Value, Rs", "Weight", "Part of the value"]].concat(d.methods.map(function (m) { return [m.name, m.why ? "Not used: " + m.why : m.how, m.value, m.weight, m.used ? "yes" : "no"]; }))
        .concat([[], ["Figure", "Value", "Where it comes from"]], d.facts));
    }
  }
  function valueCsv() {
    if (!iv.list) return;
    var L = iv.list;
    download("Intrinsic_value_" + (el("cf-iv-sector").value || "all_companies") + "_" + L.price_date + ".csv", [["Symbol", "Company", "Sector", "Price", "Intrinsic value", "Upside, %", "Verdict", "Confidence", "Methods used", "Lowest", "Highest",
      "Leans on one method", "Value without it", "EPS", "Book value", "Return on equity, %", "Return asked for, %", "Growth, %"].concat(L.methods.map(function (m) { return m.name; }))]
      .concat(valueRows().map(function (r) {
        var p = function (v) { return v === null ? null : +(v * 100).toFixed(2); };
        return [r.s, r.name, r.sector, r.price, r.value, p(r.up), r.verdict, r.confidence, r.n, r.low, r.high, r.driver && r.driver.name, r.driver && r.driver.without, r.eps, r.bvps, p(r.roe), p(r.r), p(r.g)].concat(r.values);
      })));
  }

  /* ================= start ================= */
  function listCompanies() {
    if (!companies) {
      companies = get(CFG.company).then(function (d) {
        el("cf-co-list").innerHTML = d.companies.map(function (c) { return "<option value='" + esc(c.symbol) + "'>" + esc(c.name) + "</option>"; }).join("");
        return d.companies;
      });
      companies.catch(function () { companies = null; });
    }
    return companies;
  }
  function startValue() {
    if (iv.list || iv.loading) return;
    listCompanies().catch(function () {});
    var q = new URLSearchParams(location.search), want = q.get("tab") === "value" && q.get("c");
    loadValues();
    if (want) loadValue(want, null, true);
  }
  function startCompany() {
    listCompanies().catch(function () {});
    var want = new URLSearchParams(location.search).get("c");
    if (!co.sym) loadCompany(want || "NABIL");
  }

  document.addEventListener("DOMContentLoaded", function () {
    if (!CFG || !el("panel-company")) return;
    initTip();
    var opened = {};
    function open(tab) {
      if (tab === "company") startCompany();
      if (tab === "value") startValue();
      if (tab === "compare" && !opened.compare) { opened.compare = true; el("cf-se-sector").value = se.name; loadSector(); }
    }
    [].forEach.call(document.querySelectorAll(".dsx-tab[data-tab='company'],.dsx-tab[data-tab='compare'],.dsx-tab[data-tab='value']"), function (b) {
      b.addEventListener("click", function () { open(b.getAttribute("data-tab")); });
      if (b.classList.contains("active")) open(b.getAttribute("data-tab"));
    });
    onPick("basis", function (v) {
      basis = v; pick("basis", "data-val", v);
      if (se.data) drawSector();
      if (co.data) drawCompany();
    });
    onPick("group", function (v) { se.group = v; pick("group", "data-val", v); if (se.data) drawTable(); });
    onPick("fs", function (v) { co.fs = v; pick("fs", "data-val", v); if (co.data) drawStatement(); });
    onPick("view", function (v) { co.view = v; pick("view", "data-val", v); if (co.data) { drawCharts(); drawStatement(); } });
    onPick("alone", function (v) { co.alone = v === "1"; pick("alone", "data-val", v); if (co.data) drawStatement(); });
    el("cf-co-n").addEventListener("change", function () { co.n = this.value; if (co.data) { drawCharts(); drawStatement(); } });
    el("cf-se-sector").addEventListener("change", function () { se.name = this.value; loadSector(); });
    el("cf-se-csv").addEventListener("click", sectorCsv);
    el("cf-co-csv").addEventListener("click", companyCsv);
    el("cf-iv-csv").addEventListener("click", valueCsv);
    ["cf-iv-sector", "cf-iv-verdict"].forEach(function (id) { el(id).addEventListener("change", loadValues); });
    var ivInput = el("cf-iv-input");
    ivInput.addEventListener("focus", function () { ivInput.select(); });
    ivInput.addEventListener("change", function () { loadValue(ivInput.value); });
    var ivBox = el("cf-iv-window");
    el("cf-iv-onecsv").addEventListener("click", oneCsv);
    el("cf-iv-close").addEventListener("click", function () { ivBox.close(); });
    ivBox.addEventListener("close", closedValue);
    window.addEventListener("popstate", function (e) {
      var sym = e.state && e.state.iv, tab = document.querySelector(".dsx-tab[data-tab='value']");
      if (!sym) { if (ivBox.open) ivBox.close(); return; }
      if (!tab.classList.contains("active")) tab.click();
      loadValue(sym, null, true);
    });
    el("cf-iv-one").addEventListener("submit", function (e) {
      e.preventDefault();
      loadValue(iv.sym, { r: el("cf-iv-r").value, g: el("cf-iv-g").value });
    });
    var input = el("cf-co-input");
    input.addEventListener("focus", function () { input.select(); });
    input.addEventListener("change", function () { loadCompany(input.value); });
    document.addEventListener("click", function (e) {
      var t = e.target.closest && e.target.closest("#panel-company [data-se],#panel-compare [data-co],#panel-compare [data-sort],#panel-value [data-iv],#panel-value [data-ivco],#panel-value [data-ivsort],#panel-value [data-ivreset]");
      if (!t) return;
      if (t.hasAttribute("data-iv")) { loadValue(t.getAttribute("data-iv")); return; }
      if (t.hasAttribute("data-ivreset")) { loadValue(iv.sym); return; }
      if (t.hasAttribute("data-ivco")) { ivBox.close(); openCompany(t.getAttribute("data-ivco")); return; }
      if (t.hasAttribute("data-ivsort")) {
        var s = t.getAttribute("data-ivsort");
        iv.dir = iv.sort === s ? -iv.dir : s === "symbol" || s === "verdict" ? 1 : -1;
        iv.sort = s; drawValues(); return;
      }
      if (t.hasAttribute("data-co")) openCompany(t.getAttribute("data-co"));
      else if (t.hasAttribute("data-se")) {
        se.name = t.getAttribute("data-se"); el("cf-se-sector").value = se.name;
        opened.compare = true; loadSector();
        document.querySelector(".dsx-tab[data-tab='compare']").click();
      } else {
        var k = t.getAttribute("data-sort"), m = se.data.metrics.filter(function (x) { return x.key === k; })[0];
        se.dir = se.sort === k ? -se.dir : k === "symbol" || m && m.better < 0 ? 1 : -1;
        se.sort = k; drawTable();
      }
    });
    var wait;
    window.addEventListener("resize", function () {
      clearTimeout(wait);
      wait = setTimeout(function () { if (se.data && el("panel-compare").classList.contains("active")) drawPlot(); }, 150);
    });
  });
})();
