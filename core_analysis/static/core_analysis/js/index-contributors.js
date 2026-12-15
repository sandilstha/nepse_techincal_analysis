/* Index Contributors "View all" (Market Insights): every stock's points in today's
 * NEPSE move from /insights/contributors/ (services/index_contributors.py). */
(function () {
  "use strict";
  var btn = document.getElementById("contrib-all-btn"), box = document.getElementById("contrib-all");
  if (!btn || !box) return;
  var st = { data: null, sector: "", q: "", sort: "points", dir: -1 };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function sgn(n, d) { return (n > 0 ? "+" : "") + Number(n).toFixed(d); }
  function tone(n) { return n > 0 ? "up" : n < 0 ? "down" : ""; }

  btn.addEventListener("click", function () {
    var open = box.hidden;
    box.hidden = !open;
    btn.textContent = open ? "Hide list" : "View all";
    btn.setAttribute("aria-expanded", String(open));
    if (open) load();
  });

  function load() {
    box.innerHTML = "<div class='mi-empty mi-loading'>Loading…</div>";
    fetch("/insights/contributors/", { credentials: "same-origin" }).then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d.ok) { box.innerHTML = "<div class='mi-empty'>" + esc(d.reason || "No data") + "</div>"; return; }
        st.data = d;
        shell();
        render();
      }).catch(function () { box.innerHTML = "<div class='mi-empty'>Could not load contributors.</div>"; });
  }

  function shell() {
    var d = st.data, sectors = {};
    d.all.forEach(function (r) { sectors[r.sector] = (sectors[r.sector] || 0) + r.points; });
    var ck = d.check || {};
    box.innerHTML =
      "<div class='mi-ca-bar'>" +
        "<input type='search' class='mi-ca-q' placeholder='Find a stock…'>" +
        "<select class='mi-ca-sector'><option value=''>All sectors</option>" +
          Object.keys(sectors).sort().map(function (s) {
            return "<option value='" + esc(s) + "'>" + esc(s) + " (" + sgn(sectors[s], 2) + ")</option>";
          }).join("") + "</select>" +
        "<span class='mi-ca-note'>" + (d.live ? "Live" : "Close") + " · " + esc(d.date) + (d.as_of ? " " + esc(d.as_of) : "") +
          " · " + d.all.length + " stocks moved · sum " + sgn(ck.computed_change || 0, 2) +
          (ck.official_change != null ? " vs NEPSE " + sgn(ck.official_change, 2) : "") + "</span>" +
      "</div><div class='mi-ca-body'></div>" +
      "<div class='mi-ca-foot'>Points = listed shares × (price − previous close) ÷ the index divisor " +
      "(yesterday's total market cap ÷ yesterday's index). Shares are NEPSE's listed counts, refreshed weekly.</div>";
    box.querySelector(".mi-ca-q").addEventListener("input", function () { st.q = this.value.trim().toUpperCase(); render(); });
    box.querySelector(".mi-ca-sector").addEventListener("change", function () { st.sector = this.value; render(); });
  }

  function render() {
    var rows = st.data.all.filter(function (r) {
      return (!st.sector || r.sector === st.sector) &&
        (!st.q || r.symbol.indexOf(st.q) >= 0 || String(r.name || "").toUpperCase().indexOf(st.q) >= 0);
    });
    var k = st.sort;
    rows.sort(function (a, b) {
      var x = a[k], y = b[k];
      if (typeof x === "string") return st.dir * x.localeCompare(y);
      return st.dir * ((x || 0) - (y || 0));
    });
    var max = rows.reduce(function (m, r) { return Math.max(m, Math.abs(r.points)); }, 0.01);
    var cols = [["#", null], ["Stock", "symbol"], ["Sector", "sector"], ["LTP", "ltp"], ["Change", "pct"], ["Points", "points"], ["", null]];
    var html = "<table class='mi-ca-table'><thead><tr>" + cols.map(function (c) {
      return "<th" + (c[1] ? " data-k='" + c[1] + "'" : "") + (st.sort === c[1] ? " class='on'" : "") + ">" + c[0] +
        (st.sort === c[1] ? (st.dir < 0 ? " ▾" : " ▴") : "") + "</th>";
    }).join("") + "</tr></thead><tbody>";
    rows.forEach(function (r, i) {
      var w = Math.min(100, Math.abs(r.points) / max * 100), t = tone(r.points);
      html += "<tr><td class='mi-ca-n'>" + (i + 1) + "</td>" +
        "<td><b>" + esc(r.symbol) + "</b><small>" + esc(r.name) + "</small></td>" +
        "<td class='mi-ca-sec'>" + esc(r.sector) + "</td>" +
        "<td class='num'>" + Number(r.ltp).toFixed(2) + "</td>" +
        "<td class='num " + tone(r.pct) + "'>" + sgn(r.pct, 2) + "%</td>" +
        "<td class='num " + t + "'><b>" + sgn(r.points, 2) + "</b></td>" +
        "<td class='mi-ca-barcell'><span class='mi-contrib-track'><i class='" + t + "' style='width:" + w + "%'></i></span></td></tr>";
    });
    var body = box.querySelector(".mi-ca-body");
    body.innerHTML = rows.length ? html + "</tbody></table>" : "<div class='mi-empty'>No stock matches.</div>";
    body.querySelectorAll("th[data-k]").forEach(function (th) {
      th.addEventListener("click", function () {
        var key = th.dataset.k;
        st.dir = st.sort === key ? -st.dir : (key === "symbol" || key === "sector" ? 1 : -1);
        st.sort = key;
        render();
      });
    });
  }
})();
