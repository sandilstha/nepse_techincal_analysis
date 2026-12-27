/* sector-grading.js — Sector Grading tab on the Fundamental Analysis desk.
 *
 * Renders /fundamentals/grading/ (services/sector_grading.py): the desk's Excel
 * grading model (rank-based Quality + Valuation, 1 = best, 5 = worst) computed
 * from the database. Clicking a row expands every metric's raw value, its
 * 0-100 rank score and its weight, so each grade is auditable.
 *
 * Namespaced sg-* / SG_CONFIG — must not collide with ia-*, cs-*, ms-*.
 */
(function () {
  "use strict";

  var CFG = window.SG_CONFIG || { url: "/fundamentals/grading/", stockUrl: "/stock/" };
  var state = { loaded: false, data: null };

  var GRADE_COLORS = {
    "A+": "#15803d", "A": "#22c55e", "B": "#84cc16", "C": "#eab308", "D": "#f97316", "E": "#ef4444"
  };
  var SIGNAL_TONE = {
    "Quality + Fair price": "pos", "Value pick": "pos", "Quality but expensive": "mid",
    "Average, pricey": "mid", "Cheap but weak": "neg", "Weak - avoid": "neg"
  };

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function fmt(v, kind) {
    if (v == null) return "<span class='ms-dim'>—</span>";
    if (v >= 9999) return "<span class='ms-dim' title='Denominator ≤ 0 — ranked worst'>n/m</span>";
    if (kind === "pct") return (v * 100).toFixed(2) + "%";
    if (kind === "x") return v.toFixed(2);
    if (kind === "rs000") return Math.round(v).toLocaleString();
    return Math.abs(v) >= 1000 ? Math.round(v).toLocaleString() : v.toFixed(2);
  }
  // div_yield is stored as a percent already, not a fraction.
  function fmtMetric(key, v, kind) {
    if (key === "div_yield" && v != null) return v.toFixed(2) + "%";
    return fmt(v, kind);
  }

  function gradeChip(g) {
    var c = GRADE_COLORS[g] || "#94a3b8";
    return "<span class='sg-grade' style='background:" + c + "22;color:" + c + ";border-color:" + c + "66'>" + esc(g) + "</span>";
  }
  function gradeNum(v) {
    if (v == null) return "—";
    var cls = v <= 2.5 ? "num-pos" : v > 3.5 ? "num-neg" : "";
    return "<span class='" + cls + "'>" + v.toFixed(2) + "</span>";
  }
  function scoreBar(s) {
    var c = s >= 60 ? "var(--up,#22c55e)" : s < 40 ? "var(--down,#ef4444)" : "#eab308";
    return "<span class='sg-bar'><span style='width:" + Math.max(2, s) + "%;background:" + c + "'></span></span>" +
           "<span class='sg-bar-num'>" + s.toFixed(0) + "</span>";
  }

  function kpis(d) {
    var rows = d.rows, n = rows.length;
    var top = rows.filter(function (r) { return r.grade === "A+" || r.grade === "A"; }).length;
    var qf = rows.filter(function (r) { return r.signal === "Quality + Fair price"; }).length;
    var vp = rows.filter(function (r) { return r.signal === "Value pick"; }).length;
    var best = rows[0];
    function k(label, val, sub) {
      return "<div class='dsx-kpi'><span class='dsx-kpi-label'>" + label + "</span><span class='dsx-kpi-val'>" +
             val + "</span><span class='dsx-kpi-sub'>" + sub + "</span></div>";
    }
    el("sg-kpis").innerHTML =
      k("Companies graded", n, d.excluded.length ? d.excluded.length + " left out (see note)" : "whole sector") +
      k("Grade A+ / A", top, Math.round(top / n * 100) + "% of sector") +
      k("Quality + Fair price", qf, "both grades ≤ " + d.signal_cutoff) +
      k("Value picks", vp, "cheap with average-or-better quality") +
      k("Top ranked", best ? esc(best.ticker) : "—", best ? best.grade + " · final " + best.final.toFixed(2) : "");
  }

  function draw() {
    var d = state.data;
    if (!d) return;
    var g = el("sg-grade").value, sz = el("sg-size").value;
    var rows = d.rows.filter(function (r) { return (!g || r.grade === g) && (!sz || r.size === sz); });
    var t = el("sg-table");
    var head = "<thead><tr><th class='num'>Rank</th><th>Company</th><th>Size</th><th>Period</th>" +
      "<th class='num' title='Quality grade 1-5 (1 best)'>F. Grade</th><th class='num' title='Valuation grade 1-5 (1 best)'>V. Grade</th>" +
      "<th class='num' title='F × " + d.mix.F + " + V × " + d.mix.V + "'>Final</th><th>Grade</th><th>Signal</th>" +
      "<th class='num'>EPS</th><th class='num'>ROE</th>" +
      (d.kind === "bfi" ? "<th class='num'>NPL</th>" : "<th class='num'>Net margin</th>") +
      "<th class='num'>PE</th><th class='num'>PBV</th><th class='num'>Div. yield</th><th class='num'>LTP</th></tr></thead>";
    if (!rows.length) {
      t.innerHTML = head + "<tbody><tr><td colspan='16' class='dsx-empty'>No companies match the filter.</td></tr></tbody>";
      return;
    }
    var body = rows.map(function (r, i) {
      var m = r.metrics;
      var tone = SIGNAL_TONE[r.signal] || "mid";
      var main = "<tr class='ms-row sg-row' data-i='" + i + "'>" +
        "<td class='num'>" + r.rank + "</td>" +
        "<td><a class='sg-tk' href='" + CFG.stockUrl + encodeURIComponent(r.ticker) + "/' onclick='event.stopPropagation()'><b>" +
          esc(r.ticker) + "</b></a>" +
          (r.share_note ? " <span class='ms-chip ms-derived' title='" + esc(r.share_note) + "'>shares adj.</span>" : "") +
          "<span class='ms-name'>" + esc(r.name) + "</span></td>" +
        "<td>" + esc(r.size) + "</td>" +
        "<td><span class='" + (r.period === d.periods[0] ? "" : "sg-stale") + "'>" + esc(r.period) + "</span></td>" +
        "<td class='num'>" + gradeNum(r.f_grade) + "</td><td class='num'>" + gradeNum(r.v_grade) + "</td>" +
        "<td class='num'><b>" + r.final.toFixed(2) + "</b></td><td>" + gradeChip(r.grade) + "</td>" +
        "<td><span class='sg-sig sg-" + tone + "'>" + esc(r.signal) + "</span></td>" +
        "<td class='num'>" + fmt(m.eps, "num") + "</td><td class='num'>" + fmt(m.roe, "pct") + "</td>" +
        "<td class='num'>" + (d.kind === "bfi" ? fmt(m.npl, "pct") : fmt(m.net_margin, "pct")) + "</td>" +
        "<td class='num'>" + fmt(m.pe, "x") + "</td><td class='num'>" + fmt(m.pbv, "x") + "</td>" +
        "<td class='num'>" + fmtMetric("div_yield", m.div_yield) + "</td><td class='num'>" + fmt(r.price, "num") + "</td></tr>";
      var detail = ["F", "V"].map(function (grp) {
        var lines = d.weights.filter(function (w) { return w.group === grp; }).map(function (w) {
          var s = r.scores[w.key];
          return "<tr><td>" + esc(w.label) + "</td><td class='num'>" + fmtMetric(w.key, m[w.key], w.fmt) +
                 (m[w.key] == null ? " <span class='ms-dim'>(missing → 50)</span>" : "") + "</td>" +
                 "<td>" + esc(w.better) + "</td><td class='num'>" + w.weight + "</td><td>" + scoreBar(s) + "</td></tr>";
        }).join("");
        var sc = grp === "F" ? r.f_score : r.v_score, gr = grp === "F" ? r.f_grade : r.v_grade;
        return "<div class='ms-detail-block'><div class='ms-detail-head'>" +
          (grp === "F" ? "Quality (F)" : "Valuation (V)") + " — score " + sc.toFixed(1) + " / 100 → grade " + gr.toFixed(2) +
          "</div><table class='ms-detail-table'><thead><tr><th>Metric</th><th class='num'>Value</th><th>Better</th>" +
          "<th class='num'>Weight</th><th>Rank score (0-100)</th></tr></thead><tbody>" + lines + "</tbody></table></div>";
      }).join("");
      var div = r.dps_fy ? "<div class='ms-dim'>DPS source: " + esc(r.dps_fy) + "</div>" : "";
      if (r.share_note) div += "<div class='ms-dim'>Share basis: " + esc(r.share_note) + "</div>";
      return main + "<tr class='ms-detail' data-for='" + i + "' hidden><td colspan='16'>" + detail + div + "</td></tr>";
    }).join("");
    t.innerHTML = head + "<tbody>" + body + "</tbody>";
    t.querySelectorAll(".sg-row").forEach(function (row) {
      row.addEventListener("click", function () {
        var x = t.querySelector(".ms-detail[data-for='" + row.getAttribute("data-i") + "']");
        if (x) x.hidden = !x.hidden;
      });
    });
    el("sg-sub").textContent = rows.length + " of " + d.rows.length + " shown · latest period " +
      d.periods[0] + (d.price_date ? " · prices " + d.price_date : "");
  }

  function note(d) {
    var w = function (grp) {
      return d.weights.filter(function (x) { return x.group === grp; })
        .map(function (x) { return esc(x.label) + " " + x.weight + (x.better === "Lower" ? " (lower better)" : ""); }).join(", ");
    };
    var bands = d.bands.map(function (b) { return b.grade + " ≤ " + b.upto; }).join(" · ");
    var html = "<b>How it works</b> — each metric is ranked across the sector (best = 100, worst = 0; missing = 50). " +
      "<b>Quality (F):</b> " + w("F") + ". <b>Valuation (V):</b> " + w("V") + ". " +
      "Grades = 1 + 4 × (1 − score/100); Final = F × " + d.mix.F + " + V × " + d.mix.V + ". Bands: " + bands + ". " +
      (d.ttm
        ? "Net profit is the <b>trailing 12 months</b> (this year-to-date + last year's full year − last year's same quarter), not YTD × 4: " +
          "hydro Q1 is the wet-season peak and many plants lose money in the dry months, so Q1 × 4 overstates the year. "
        : "Net profit is annualised (YTD × 4 / quarter); ") +
      (d.roe_on_par ? "ROE uses book value or Rs 100 face value, whichever is higher, so accumulated losses cannot inflate it. " : "") +
      "EPS and book value are per <b>ordinary share listed on NEPSE</b>: preference capital is taken out, the real face value is used " +
      "(not always Rs 100), and bonus shares listed after the quarter end are counted; rows marked <i>shares adj.</i> say what changed. " +
      "PE/PBV/P/R show n/m and rank worst when EPS, book value or reserves are ≤ 0. " +
      "DPS = last declared total dividend (bonus + cash, % of face) from the two latest fiscal years. Click a row for its full breakdown.";
    if (d.periods.length > 1) {
      html += "<br><span class='sg-stale'>Highlighted periods</span> are older than the sector's latest (" + esc(d.periods[0]) +
        ") — those companies' newer statements are not synced yet.";
    }
    if (d.ttm) {
      var fb = d.rows.filter(function (r) { return r.earnings_basis && r.earnings_basis.indexOf("no prior") >= 0; });
      if (fb.length) {
        html += "<br><span class='sg-stale'>Still YTD × 4</span> (no prior-year statements, so no 12-month figure yet): " +
          fb.map(function (r) { return esc(r.ticker); }).join(", ") + ".";
      }
    }
    if (d.excluded.length) {
      html += "<br>Left out: " + d.excluded.map(function (e) { return esc(e.ticker) + " (" + esc(e.reason) + ")"; }).join(", ") + ".";
    }
    el("sg-note").innerHTML = html;
  }

  function fillSectors(sectors, selected) {
    var sel = el("sg-sector");
    if (!sel || sel.options.length) return;
    (sectors || []).forEach(function (s) {
      var o = document.createElement("option");
      o.value = s; o.textContent = s;
      if (s === selected) o.selected = true;
      sel.appendChild(o);
    });
  }

  function load() {
    var t = el("sg-table");
    if (t) t.innerHTML = "<tbody><tr><td class='dsx-empty'>Grading sector…</td></tr></tbody>";
    el("sg-csv").disabled = true;
    var sel = el("sg-sector");
    var url = CFG.url + (sel && sel.value ? "?sector=" + encodeURIComponent(sel.value) : "");
    fetch(url, { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        fillSectors(d.sectors, d.sector);
        if (!d.ok) {
          state.data = null;
          el("sg-kpis").innerHTML = ""; el("sg-note").innerHTML = ""; el("sg-sub").textContent = "";
          t.innerHTML = "<tbody><tr><td class='dsx-empty'>" + esc(d.error || "Grading failed.") + "</td></tr></tbody>";
          return;
        }
        state.loaded = true; state.data = d;
        el("sg-csv").disabled = false;
        kpis(d); draw(); note(d);
      })
      .catch(function () {
        if (t) t.innerHTML = "<tbody><tr><td class='dsx-empty'>Could not load the sector grading.</td></tr></tbody>";
      });
  }

  document.addEventListener("DOMContentLoaded", function () {
    var sel = el("sg-sector");
    if (!sel) return;
    sel.addEventListener("change", load);
    el("sg-refresh").addEventListener("click", load);
    el("sg-grade").addEventListener("change", draw);
    el("sg-size").addEventListener("change", draw);
    el("sg-csv").addEventListener("click", function () {
      if (!state.data) return;
      window.location.href = CFG.url + "?format=csv&sector=" + encodeURIComponent(state.data.sector);
    });
    var tab = document.querySelector(".dsx-tab[data-tab='grading']");
    if (tab) tab.addEventListener("click", function () { if (!state.loaded) load(); });
  });
})();
