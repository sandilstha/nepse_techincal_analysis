/* Fundamentals -> Banks (NRB): "P&L, all sectors" and "Dividends, all sectors".
 * Both read /nrb/api/outlook/?sector= once per sector (services/sector_outlook.py). Amounts are Rs crore. */
(function () {
  "use strict";
  var SECTORS = [], cache = {}, BANKS = "Commercial Banks";
  var pl = { host: null, sector: "", open: "", sort: "best", dir: -1 }, dv = { host: null, sector: "", sort: "next", dir: -1 };
  var SURE = { fair: "Fair", rough: "Rough", weak: "Too uncertain" };

  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  function num(v, d) { return v == null ? "–" : v.toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d }).replace(/^-/, "−").replace(/^−([0.]+)$/, "$1"); }
  function cr(v) { return num(v, v != null && Math.abs(v) >= 100 ? 0 : 2); }
  function pc(v, d) { return v == null ? "–" : num(v, d == null ? 0 : d) + "%"; }
  function miss(v) { return v == null ? "–" : Math.abs(v) > 200 ? "over 200%" : pc(Math.abs(v)); }
  function growth(a, b) { return a != null && b > 0 ? (a / b - 1) * 100 : null; }
  function get(name) {
    if (!cache[name]) {
      cache[name] = fetch("/nrb/api/outlook/?sector=" + encodeURIComponent(name), { headers: { Accept: "application/json" } })
        .then(function (r) { return r.json(); }).catch(function (e) { delete cache[name]; throw e; });
    }
    return cache[name];
  }
  /* every sector, three at a time; each row fills in as it arrives */
  function each(names, fn) {
    var i = 0;
    function next() {
      if (i >= names.length) return;
      var name = names[i++];
      get(name).then(function (d) { fn(name, d); }, function () { fn(name, { ok: false, error: "Could not load" }); }).then(next);
    }
    next(); next(); next();
  }
  function th(st, key, label, tip) {
    var on = st.sort === key;
    return "<th aria-sort='" + (on ? (st.dir < 0 ? "descending" : "ascending") : "none") + "'><button type='button' class='so-sort' data-sort='" + key + "'" + (tip ? " title='" + esc(tip) + "'" : "") + ">" +
      esc(label) + (on ? (st.dir < 0 ? " ▾" : " ▴") : "") + "</button></th>";
  }
  function sorted(rows, st, value) {
    return rows.slice().sort(function (a, b) {
      var x = value(a, st.sort), y = value(b, st.sort);
      if (x == null || y == null) return x == null ? (y == null ? 0 : 1) : -1;
      return (typeof x === "string" ? x.localeCompare(y) : x - y) * st.dir;
    });
  }
  function onSort(st, host, redraw) {
    [].forEach.call(host.querySelectorAll(".so-sort"), function (b) {
      b.addEventListener("click", function () {
        var k = b.getAttribute("data-sort");
        st.dir = st.sort === k ? -st.dir : k === "s" || k === "pe" || k === "miss" ? 1 : -1;
        st.sort = k; redraw();
        var again = host.querySelector(".so-sort[data-sort='" + k + "']");
        if (again) again.focus({ preventScroll: true });
      });
    });
  }
  function download(name, rows) {
    var text = rows.map(function (r) { return r.map(function (c) {
      var s = c == null ? "" : String(c);
      return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; }).join(","); }).join("\r\n");
    var url = URL.createObjectURL(new Blob(["\ufeff" + text], { type: "text/csv;charset=utf-8" })), a = document.createElement("a");
    a.href = url; a.download = name.replace(/[^A-Za-z0-9.]+/g, "_");
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }
  function pickName(s, name) { return "<button type='button' class='nrb-pick' data-open='" + esc(s) + "'>" + esc(s) + "</button><small>" + esc(name) + "</small>"; }
  function left(d, extra) {
    var out = (extra || []).concat(d.left_out).map(function (x) { return x.symbol + " (" + x.why + ")"; });
    return out.length ? " Left out: " + esc(out.join(", ")) + "." : "";
  }
  function show(st, draw, name, id) {
    st.sector = name; st.open = "";
    if (!name) { draw(); return; }
    st.host.setAttribute("aria-busy", "true");
    get(name).then(function (d) { if (st.sector === name) { st.host.removeAttribute("aria-busy"); draw(d); } }, function () {
      if (st.sector !== name) return;
      st.host.removeAttribute("aria-busy");
      st.host.innerHTML = "<div class='yr calm'>" + bar(st, id) + "<p>Could not load " + esc(name) + ". Check the connection and pick it again.</p></div>";
      bind(st, draw, id);
    });
  }
  function bind(st, draw, id) {
    st.host.querySelector("#" + id).addEventListener("change", function () { show(st, draw, this.value, id); });
  }
  /* ================= projected profit and loss ================= */
  function plSectors() { return SECTORS.filter(function (n) { return n !== BANKS; }); }

  /* Both sub-tabs share the plain look of the banks' Full-year P&L: only a fall is coloured. */
  function one1(v) { return num(v, 1); }
  function change(a, b) {
    var g = growth(a, b);
    if (g == null) return b != null && b <= 0 ? "from a loss" : "–";
    var t = Math.abs(g) >= 1000 ? (g > 0 ? "over +1,000%" : "below −1,000%") : (g > 0 ? "+" : "") + pc(g);
    return g < 0 ? "<span class='nrb-down'>" + t + "</span>" : t;
  }
  function bar(st, id, button) {
    return "<div class='nrb-stmt-bar'><select class='dsx-select' id='" + id + "' aria-label='Sector'><option value=''>All sectors</option>" + (st === pl ? plSectors() : SECTORS).map(function (n) {
      return "<option" + (n === st.sector ? " selected" : "") + ">" + esc(n) + "</option>"; }).join("") + "</select>" + (button || "") + "</div>";
  }

  function drawPl(d) {
    if (!d) { drawPlAll(); return; }
    var P = d.ok && d.profit, h = pl.host;
    if (!P || !P.rows.length) {
      h.innerHTML = "<div class='yr calm'>" + bar(pl, "so-pl-sector") + "<p>" +
        esc(!d.ok ? d.error : d.complete ? "FY " + d.complete + " is complete. The next projection starts with the first Q1 reports." : "No company has the reports needed for a projection.") + "</p></div>";
      bind(pl, drawPl, "so-pl-sector"); return;
    }
    if (pl.open) { drawPlOne(d, pl.open); return; }
    var T = P.test, sum = function (k) { return P.rows.reduce(function (s, r) { return s + r[k]; }, 0); }, up = growth(sum("best"), sum("last"));
    var rows = sorted(P.rows, pl, function (r, k) { return k === "growth" ? growth(r.best, r.last) : r[k]; });
    h.innerHTML = "<div class='yr calm'>" + bar(pl, "so-pl-sector", "<button type='button' class='calm-back' id='so-pl-csv'>Download CSV</button>") +
      "<div class='yr-lead'><h3>" + esc(d.sector) + ": projected net profit, FY " + P.fy + "</h3>" +
      "<p>" + P.rows.length + (P.rows.length === 1 ? " company" : " companies") + ": Rs " + cr(sum("best")) + " crore, " + (up == null ? "against Rs " + cr(sum("last")) + " crore last year" : pc(Math.abs(up)) + (up >= 0 ? " more" : " less") + " than last year") + "." +
      (T ? " In past years this was typically " + pc(T.best) + " off; repeating last year's profit was " + pc(T.last) + " off." + (T.best >= T.last ? " So in this sector last year's profit has been the better guide." : "") : "") +
      (P.sure === "weak" ? " That is too uncertain to rely on." : "") + "</p></div>" +
      "<div class='yr-scroll'><table class='yr-table calm-list'><thead><tr>" + th(pl, "s", "Company") + th(pl, "best", "Projected") + th(pl, "last", "Last year") + th(pl, "growth", "Growth") + "<th>Likely range</th>" +
      th(pl, "eps", "EPS", "Projected, on the shares listed today") + th(pl, "pe", "P/E", "Today's price ÷ projected EPS") + th(pl, "miss", "How sure", "Sorts on the company's usual miss in past years") + "</tr></thead><tbody>" +
      rows.map(function (r) {
        return "<tr class='" + (r.sure === "weak" ? "weak" : "") + "'><td>" + pickName(r.s, r.name) + "</td><td>" + one1(r.best) + "</td><td>" + one1(r.last) + "</td><td>" + change(r.best, r.last) + "</td><td>" +
          (r.low == null ? "–" : one1(r.low) + " to " + one1(r.high)) + "</td><td>" + num(r.eps, 2) + "</td><td>" + num(r.pe, 1) +
          "</td><td title='" + (r.miss == null ? "Fewer than three past years to test, so this is the sector's" : "Usual miss in past years: " + miss(r.miss)) + "'>" + (SURE[r.sure] || "–") + "</td></tr>";
      }).join("") + "</tbody></table></div><p class='yr-foot'>Rs crore. Click a company for its full profit and loss, or a heading to sort.</p>" +
      method("<p>How sure: fair is a usual miss up to 25% in the company's own past years, rough up to 50%, too uncertain above that. A company with fewer than three past years takes its sector's miss." +
        (P.held[1] ? " The likely range held the actual profit in " + P.held[0] + " of " + P.held[1] + " past cases." : "") +
        (T ? " Tested on " + T.n + " company-years, " + P.first + " to " + P.until + "; scaling the profit so far to a full year was " + pc(T.straight) + " off." : "") + left(d, P.skipped) + "</p>") + "</div>";
    bind(pl, drawPl, "so-pl-sector");
    onSort(pl, h, function () { drawPl(d); });
    [].forEach.call(h.querySelectorAll(".calm-list tbody tr"), function (tr) {
      tr.addEventListener("click", function () { pl.open = tr.querySelector("[data-open]").getAttribute("data-open"); drawPlOne(d, pl.open); });
    });
    h.querySelector("#so-pl-csv").addEventListener("click", function () {
      download("Projected_PL_" + d.sector + "_" + P.fy + ".csv", [["Sector", d.sector], ["Year", P.fy], ["Amounts", "Rs crore"], [],
        ["Symbol", "Company", "Report", "Booked", "Projected", "Range low", "Range high", "Last year", "EPS", "P/E", "Usual miss %", "How sure"]]
        .concat(rows.map(function (r) { return [r.s, r.name, "Q" + r.q, r.booked, r.best, r.low, r.high, r.last, r.eps, r.pe, r.miss, SURE[r.sure] || ""]; })));
    });
  }
  function method(more) {
    return "<details class='calm-more'><summary>How it is worked out</summary><ol><li><b>Booked</b> is the latest quarterly report.</li>" +
      "<li><b>Rest of the year</b> is what the same months of last year added, line by line, times the company's pace.</li>" +
      "<li><b>Pace</b> is halfway between 1 and this year's sales against the same months last year (held between 0.75 and 1.35). Every line moves by the same pace, so the totals still add up.</li>" +
      "<li><b>Likely range</b> is how far the actual profit fell from past projections in this sector, leaving out the worst tenth on each side.</li></ol>" + (more || "") +
      "<p>It cannot see a new plant, a merger, a one-off gain or a change in loan-loss rules before a report shows it. Commercial banks have a fuller model with monthly NRB figures in the Full-year P&amp;L sub-tab.</p></details>";
  }

  function drawPlOne(d, sym) {
    var P = d.profit, h = pl.host, r = P.rows.filter(function (x) { return x.s === sym; })[0];
    if (!r) { pl.open = ""; drawPl(d); return; }
    function fact(label, v, note) { return "<div><dt>" + label + "</dt><dd>" + v + "<small>" + note + "</small></dd></div>"; }
    h.innerHTML = "<div class='yr calm'><div class='nrb-stmt-bar'><button type='button' class='calm-back' id='so-back'>← " + esc(d.sector) + "</button><select class='dsx-select' id='so-one' aria-label='Company'>" +
      P.rows.map(function (x) { return x.s; }).sort().map(function (s) { return "<option" + (s === sym ? " selected" : "") + ">" + esc(s) + "</option>"; }).join("") +
      "</select><button type='button' class='calm-back' id='so-one-csv'>Download CSV</button><a class='calm-back' href='/stock/" + encodeURIComponent(sym) + "/'>Open Stock 360</a></div>" +
      "<div class='yr-lead'><h3>" + esc(r.name) + "</h3><p>Projected profit and loss, FY " + P.fy + ", Rs crore</p></div><dl class='calm-facts'>" +
      fact("Net profit", one1(r.best), r.low == null ? "no range" : "likely " + one1(r.low) + " to " + one1(r.high)) +
      fact("Last year", one1(r.last), r.last > 0 ? change(r.best, r.last) + " this year" : "a loss") + fact("EPS, Rs", num(r.eps, 2), "last year " + num(r.eps_last, 2)) +
      fact("P/E", num(r.pe, 1), r.price ? "at Rs " + num(r.price, 2) + (r.old_price ? ", last traded " + esc(r.old_price) : "") : "no price") +
      fact("How sure", SURE[r.sure] || "–", r.miss == null ? "sector's figure, too few past years" : "usually " + miss(r.miss) + " off") + "</dl>" +
      (r.note ? "<p class='so-note'>" + esc(r.note) + "</p>" : "") +
      "<section class='yr-block'><div class='yr-scroll'><table class='yr-table yr-pl'><thead><tr><th>Line</th><th>Booked</th><th>Rest of year</th><th class='fc'>Projected</th><th>" + P.last_fy + "</th><th>Change</th></tr></thead><tbody>" +
      r.lines.map(function (l) {
        var g = l[3] >= 0 ? growth(l[3], l[4]) : null;
        return "<tr class='" + (l[5] ? "total best" : /^(total |gross (operating )?profit|operating profit|net (interest|operating) income|profit before)/i.test(l[0]) ? "total" : "line") + "'><td>" + esc(l[0]) + "</td><td>" + num(l[1], 2) + "</td><td>" + num(l[2], 2) + "</td><td class='fc'>" + num(l[3], 2) + "</td><td>" + num(l[4], 2) + "</td><td>" +
          (g == null || Math.abs(g) >= 1000 ? "–" : (g > 0 ? "+" : "") + pc(g)) + "</td></tr>";
      }).join("") + "</tbody></table></div><p class='yr-foot'>Booked is the Q" + r.q + " report. Rest of year is what the same months of last year added, times this company's pace of " + num(r.pace, 2) + ". A dash means a line is missing from one of the reports, or the change has no meaning.</p></section>" +
      "<details class='calm-more'><summary>The same projection in past years</summary>" + (r.track.length ? "<div class='yr-scroll'><table class='yr-table calm-narrow'><thead><tr><th>Year</th><th>Projected</th><th>Actual</th><th>Off by</th></tr></thead><tbody>" +
      r.track.map(function (t) { return "<tr><td>" + t.fy + "</td><td>" + num(t.best, 2) + "</td><td>" + num(t.actual, 2) + "</td><td>" + (t.miss > 0 ? "+" : "−") + miss(t.miss) + "</td></tr>"; }).join("") +
      "</tbody></table></div><p>Each made from that year's Q" + r.q + " report. Plus means the projection was too high.</p>" : "<p>No past year has all the reports needed.</p>") + "</details></div>";
    h.querySelector("#so-back").addEventListener("click", function () { pl.open = ""; drawPl(d); });
    h.querySelector("#so-one").addEventListener("change", function () { pl.open = this.value; drawPlOne(d, this.value); });
    h.querySelector("#so-one-csv").addEventListener("click", function () {
      download("Projected_PL_" + r.s + "_" + P.fy + ".csv", [["Company", r.name], ["Amounts", "Rs crore"], [], ["Line", "Booked Q" + r.q, "Rest of year", "Projected " + P.fy, P.last_fy]]
        .concat(r.lines.map(function (l) { return l.slice(0, 5); })));
    });
    var y = h.getBoundingClientRect().top;
    if (y < 0) window.scrollBy(0, y - 110);
  }

  function drawPlAll() {
    var names = plSectors(), h = pl.host;
    h.innerHTML = "<div class='yr calm'>" + bar(pl, "so-pl-sector") + "<div class='yr-lead'><h3>Projected net profit by sector</h3>" +
      "<p>Each company's latest report carried to the end of the year. Commercial banks are in the Full-year P&amp;L sub-tab.</p></div>" +
      "<div class='yr-scroll'><table class='yr-table calm-list'><thead><tr><th>Sector</th><th>Companies</th><th>Projected</th><th>Last year</th><th>Growth</th><th>Usual miss</th><th>How sure</th></tr></thead><tbody>" +
      names.map(function (n) { return "<tr data-row='" + esc(n) + "'><td><button type='button' class='nrb-pick' data-open='" + esc(n) + "'>" + esc(n) + "</button></td><td colspan='6'>Loading…</td></tr>"; }).join("") +
      "</tbody></table></div><p class='yr-foot'>Rs crore. Usual miss is how far the same projection was off in past years. Click a sector for its companies.</p>" + method() + "</div>";
    bind(pl, drawPl, "so-pl-sector");
    [].forEach.call(h.querySelectorAll(".calm-list tbody tr"), function (tr) { tr.addEventListener("click", function () { show(pl, drawPl, tr.getAttribute("data-row"), "so-pl-sector"); }); });
    each(names, function (n, d) {
      var tr = h.querySelector("[data-row='" + n + "']");
      if (!tr) return;
      var first = tr.cells[0], P = d.ok && d.profit, sum = function (k) { return P.rows.reduce(function (s, r) { return s + r[k]; }, 0); };
      while (tr.cells.length > 1) tr.deleteCell(1);
      if (!P || !P.rows.length) { first.insertAdjacentHTML("afterend", "<td colspan='6'>" + esc(d.error || (d.complete ? "FY " + d.complete + " is complete" : "Not enough reports")) + "</td>"); return; }
      if (P.sure === "weak") tr.className = "weak";
      first.insertAdjacentHTML("afterend", "<td>" + P.rows.length + "</td><td>" + one1(sum("best")) + "</td><td>" + one1(sum("last")) + "</td><td>" + change(sum("best"), sum("last")) + "</td><td>" +
        (P.test ? pc(P.test.best) : "–") + "</td><td>" + (SURE[P.sure] || "–") + "</td>");
    });
  }

  /* ================= expected dividends ================= */
  function points(v) { return v == null ? "–" : num(v, 1) + " points"; }
  /* the split or the reason stands before the figure, so the figures stay in one column */
  function given(r) {
    if (r.declared == null) return "not yet";
    return (r.declared ? "<small>" + [r.bonus ? num(r.bonus, 2) + " bonus" : "", r.cash ? num(r.cash, 2) + " cash" : ""].filter(Boolean).join(", ") + "</small> " + num(r.declared, 2) + "%" : "nil");
  }
  function expect(v, why) { return v == null ? "–" : v === 0 ? (why ? "<small>" + esc(why) + "</small> " : "") + "nil" : num(v, 1) + "%"; }

  function drawDv(d) {
    if (!d) { drawDvAll(); return; }
    var h = dv.host, D = d.ok && d.dividend;
    if (!D) {
      h.innerHTML = "<div class='yr calm'>" + bar(dv, "so-dv-sector") + "<p>" + esc(d.error || "No full-year reports to estimate from.") + "</p></div>";
      bind(dv, drawDv, "so-dv-sector"); return;
    }
    var T = D.next ? D.test_next : D.test_done, bank = D.model === "banks", main = function (r) { return D.next ? r.next : r.declared == null ? r.estimate : r.declared; };
    var done = D.rows.length - D.undeclared, pays = D.rows.filter(function (r) { return main(r) > 0; }).length;
    var rows = sorted(D.rows, dv, function (r, k) { return k === "next" ? main(r) : r[k]; });
    var given_ = th(dv, "declared", "Declared " + D.done), ours = th(dv, "estimate", "Our estimate " + D.done, "From the year-end results, before looking at what was declared");
    h.innerHTML = "<div class='yr calm'>" + bar(dv, "so-dv-sector", "<button type='button' class='calm-back' id='so-dv-csv'>Download CSV</button>") +
      "<div class='yr-lead'><h3>" + esc(d.sector) + ": expected dividends, FY " + (D.next || D.done) + "</h3><p>" + pays + " of " + D.rows.length + (D.rows.length === 1 ? " company" : " companies") + (pays === 1 ? " is" : " are") + " expected to pay. " +
      (done ? done : "None") + (done === 1 ? " has" : " have") + " declared for FY " + D.done + "." + (D.undeclared && done ? " Where nothing is declared yet, our estimate comes from the year-end results." : "") +
      (T ? " In past years this was typically " + points(T.miss) + " off when a dividend was paid; repeating last year's dividend was " + points(T.miss_last) + " off." + (T.miss > T.miss_last ? " So in this sector last year's dividend has been the better guide." : "") : "") + "</p></div>" +
      "<div class='yr-scroll'><table class='yr-table calm-list calm-flat'><thead><tr>" + th(dv, "s", "Company") +
      (D.next ? th(dv, "next", "Expected " + D.next, "Bonus and cash together, % of paid-up capital") + th(dv, "yield", "Against price", "Expected dividend × face value ÷ price. A bonus part is shares, not cash") : "") + given_ + ours + "<th>Earlier years</th><th title='Past years in which paying or not was called right'>Pay or not, right</th></tr></thead><tbody>" +
      rows.map(function (r) {
        return "<tr class='" + (main(r) > 0 ? "" : "weak") + "'><td><b>" + esc(r.s) + "</b><small>" + esc(r.name) + "</small></td>" +
          (D.next ? "<td>" + expect(r.next, r.why) + "</td><td>" + (r.next ? pc(r["yield"], 1) : "–") + "</td>" : "") + "<td>" + given(r) + "</td><td>" + expect(r.estimate) + "</td><td>" +
          r.history.slice(1).map(function (x) { return "<span title='" + x.fy + "'>" + (x.bonus == null ? "–" : num(x.bonus + x.cash, 1)) + "</span>"; }).join(", ") + "</td><td>" +
          (r.right[1] ? r.right[0] + " of " + r.right[1] : "–") + "</td></tr>";
      }).join("") + "</tbody></table></div><p class='yr-foot'>% of paid-up capital, bonus and cash together. Earlier years run from " + esc(D.rows[0].history[1].fy) + " back; a dash means no dividend is on record. Click a heading to sort.</p>" +
      dvMethod(bank, (T ? "<p>Paying or not was called right " + pc(T.right) + " of the time at this point of past years; repeating last year was right " + pc(T.right_last) + ". Tested on " + T.n + " company-years since " + D.first + "." + left(d) + "</p>" : left(d) ? "<p>" + left(d) + "</p>" : "")) + "</div>";
    bind(dv, drawDv, "so-dv-sector");
    onSort(dv, h, function () { drawDv(d); });
    h.querySelector("#so-dv-csv").addEventListener("click", function () {
      download("Expected_dividends_" + d.sector + ".csv", [["Sector", d.sector], ["Figures", "% of paid-up capital"], [],
        ["Symbol", "Company", "Declared " + D.done, "Bonus", "Cash", "Estimate " + D.done, "Expected " + (D.next || ""), "Price"]].concat(rows.map(function (r) {
          return [r.s, r.name, r.declared, r.bonus, r.cash, r.estimate, r.next, r.price]; })));
    });
  }
  function dvMethod(bank, more) {
    return "<details class='calm-more'><summary>How it is worked out</summary>" + (bank ? "<p>Commercial banks use the model of the <a class='calm-back' href='/dividends/expected/'>Expected Dividends page</a>: distributable profit and retained earnings, less the preference dividend, mixed with last year's dividend.</p>" :
      "<ol><li>Half is last year's dividend, or our estimate of it when it is not declared yet.</li><li>Half is this year's projected EPS times the company's usual payout, the middle of its last three profitable years.</li>" +
      "<li>It is nil when a loss is projected or when shareholders' equity is below paid-up capital.</li></ol>") + (more || "") +
      "<p>The board and the regulator decide, not the formula: a company with the profit to pay often keeps it.</p></details>";
  }

  function drawDvAll() {
    var h = dv.host;
    h.innerHTML = "<div class='yr calm'>" + bar(dv, "so-dv-sector") + "<div class='yr-lead'><h3>Expected dividends by sector</h3>" +
      "<p>What this year's results point to, next to what has been declared for last year.</p></div>" +
      "<div class='yr-scroll'><table class='yr-table calm-list'><thead><tr><th>Sector</th><th>Companies</th><th>Expected to pay</th><th>Declared, last year</th><th>Middle dividend</th><th>Pay or not, right</th><th>Usual miss, points</th></tr></thead><tbody>" +
      SECTORS.map(function (n) { return "<tr data-row='" + esc(n) + "'><td><button type='button' class='nrb-pick' data-open='" + esc(n) + "'>" + esc(n) + "</button></td><td colspan='6'>Loading…</td></tr>"; }).join("") +
      "</tbody></table></div><p class='yr-foot'>Dividends are % of paid-up capital, bonus and cash together. The middle dividend is among companies expected to pay. Usual miss is how far the same estimate was off in past years when a dividend was paid. Click a sector for its companies.</p>" + dvMethod(false, "<p>Commercial banks have their own model, explained on their page.</p>") + "</div>";
    bind(dv, drawDv, "so-dv-sector");
    [].forEach.call(h.querySelectorAll(".calm-list tbody tr"), function (tr) { tr.addEventListener("click", function () { show(dv, drawDv, tr.getAttribute("data-row"), "so-dv-sector"); }); });
    each(SECTORS, function (n, d) {
      var tr = h.querySelector("[data-row='" + n + "']");
      if (!tr) return;
      var D = d.ok && d.dividend, first = tr.cells[0];
      while (tr.cells.length > 1) tr.deleteCell(1);
      if (!D) { first.insertAdjacentHTML("afterend", "<td colspan='6'>" + esc(d.error || "Not enough reports") + "</td>"); return; }
      var T = D.next ? D.test_next : D.test_done;
      var v = D.rows.map(function (r) { return D.next ? r.next : r.declared == null ? r.estimate : r.declared; }).filter(function (x) { return x > 0; }).sort(function (a, b) { return a - b; });
      var mid = v.length ? (v[Math.floor((v.length - 1) / 2)] + v[Math.ceil((v.length - 1) / 2)]) / 2 : null;
      first.insertAdjacentHTML("afterend", "<td>" + D.rows.length + "</td><td>" + v.length + "</td><td>" + (D.rows.length - D.undeclared) + "</td><td>" + pc(mid, 1) + "</td><td>" +
        (T ? pc(T.right) : "–") + "</td><td>" + (T ? "<span title='Repeating last year: " + points(T.miss_last) + "'>" + num(T.miss, 1) + "</span>" : "–") + "</td>");
    });
  }

  window.SectorOutlook = {
    profit: function (el) { if (!pl.host) { pl.host = el; drawPl(); } },
    dividends: function (el) { if (!dv.host) { dv.host = el; drawDv(); } }
  };
  document.addEventListener("DOMContentLoaded", function () {
    var host = document.getElementById("nrb-pl-host");
    if (host) SECTORS = JSON.parse(document.getElementById("so-sectors").textContent);
  });
})();
