/* Proposed dividends page (/dividends/). Rows come from dividend_views.dividend_rows. */
(function () {
  "use strict";
  var root = document.getElementById("dividends");
  if (!root) return;
  var $ = function (id) { return document.getElementById(id); };
  var ROWS = JSON.parse($("dvData").textContent);
  var stockUrl = root.dataset.stockUrl.replace(/\/$/, "");
  var soon = Number(root.dataset.soon);
  var sort = { k: "announced", dir: -1 };

  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; }); }
  function pc(v) { return v ? v.toFixed(2).replace(/\.00$/, "") + "%" : "–"; }
  function rs(v) { return v == null ? "–" : v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }

  function filtered() {
    var y = $("dvYear").value, sec = $("dvSector").value, kind = $("dvKind").value,
        st = $("dvStatus").value, q = $("dvFind").value.trim().toUpperCase();
    return ROWS.filter(function (r) {
      if (y && r.fy !== y) return false;
      if (sec && r.sector !== sec) return false;
      if (kind && r.kind !== kind) return false;
      if (st === "open" && r.status !== "soon" && r.status !== "upcoming" && r.status !== "awaiting") return false;
      if (st && st !== "open" && r.status !== st) return false;
      if (q && r.symbol.indexOf(q) === -1 && r.name.toUpperCase().indexOf(q) === -1) return false;
      return true;
    });
  }

  function sorted(rows) {
    var k = sort.k, d = sort.dir;
    return rows.slice().sort(function (a, b) {
      var x = a[k], y = b[k];
      var ex = x == null || x === "", ey = y == null || y === "";
      if (ex || ey) return ex === ey ? 0 : ex ? 1 : -1;       // blanks always last
      if (k === "bookclose" && a.days != null && b.days != null) { x = a.days; y = b.days; }
      return (x < y ? -1 : x > y ? 1 : 0) * d || (a.symbol < b.symbol ? -1 : 1);
    });
  }

  function bookCell(r) {
    if (r.status === "soon" || r.status === "upcoming") {
      var lbl = r.days === 0 ? "today" : r.days === 1 ? "tomorrow" : "in " + r.days + " days";
      return r.bookclose + ' <span class="dv-tag ' + r.status + '">' + lbl + "</span>";
    }
    if (r.status === "closed") return (r.bookclose || "") + ' <span class="dv-tag closed">closed</span>';
    return '<span class="dv-tag awaiting">not announced</span>';
  }

  function renderTable(rows) {
    $("dvBody").innerHTML = rows.map(function (r) {
      return "<tr>" +
        '<td><a class="dv-sym" href="' + stockUrl + "/" + encodeURIComponent(r.symbol) + '/">' + esc(r.symbol) + '</a><span class="dv-name">' + esc(r.name) + "</span></td>" +
        "<td>" + esc(r.sector || "–") + "</td>" +
        "<td>" + esc(r.fy) + "</td>" +
        '<td class="n">' + pc(r.bonus) + "</td>" +
        '<td class="n">' + pc(r.cash) + (r.cash && r.par !== 100 ? '<span class="dv-sub">Rs ' + rs(r.cash_rs) + "</span>" : "") + "</td>" +
        '<td class="n b">' + pc(r.total) + "</td>" +
        '<td class="n">' + rs(r.price) + "</td>" +
        '<td class="n' + (r.cash_yield >= 5 ? " hi" : "") + '">' + (r.cash_yield ? r.cash_yield.toFixed(2) + "%" : "–") + "</td>" +
        '<td class="n">' + rs(r.ex_bonus) + "</td>" +
        "<td>" + esc(r.announced) + "</td>" +
        '<td class="dv-bc">' + bookCell(r) + "</td></tr>";
    }).join("");
    $("dvEmpty").hidden = rows.length > 0;
    [].forEach.call(document.querySelectorAll("#dvTable th"), function (th) {
      th.classList.toggle("asc", th.dataset.k === sort.k && sort.dir > 0);
      th.classList.toggle("desc", th.dataset.k === sort.k && sort.dir < 0);
      th.setAttribute("aria-sort", th.dataset.k === sort.k ? (sort.dir > 0 ? "ascending" : "descending") : "none");
    });
  }

  function card(title, big, body) {
    return '<div class="dv-card"><h3>' + title + '</h3><div class="dv-big">' + big + "</div>" + (body || "") + "</div>";
  }
  function list(rows, fmt) {
    if (!rows.length) return '<p class="dv-none">None</p>';
    return '<ol class="dv-list">' + rows.map(function (r) {
      return '<li><a href="' + stockUrl + "/" + encodeURIComponent(r.symbol) + '/">' + esc(r.symbol) + "</a><span>" + fmt(r) + "</span></li>";
    }).join("") + "</ol>";
  }

  function renderCards(rows) {
    var n = { cash: 0, bonus: 0, both: 0 };
    rows.forEach(function (r) { if (n[r.kind] != null) n[r.kind]++; });
    var upcoming = rows.filter(function (r) { return r.status === "soon" || r.status === "upcoming"; })
      .sort(function (a, b) { return a.days - b.days; });
    var yields = rows.filter(function (r) { return r.cash_yield; }).sort(function (a, b) { return b.cash_yield - a.cash_yield; });
    var bonus = rows.filter(function (r) { return r.bonus; }).sort(function (a, b) { return b.bonus - a.bonus; });
    var y = $("dvYear").value;
    $("dvCards").innerHTML =
      card("Announcements" + (y ? " · FY " + esc(y) : ""), rows.length,
        '<p class="dv-split"><b>' + n.cash + "</b> cash only · <b>" + n.bonus + "</b> bonus only · <b>" + n.both + "</b> both</p>") +
      card("Book close coming up", upcoming.length,
        list(upcoming.slice(0, 5), function (r) { return r.bookclose + (r.days <= soon ? ' <span class="dv-tag soon">' + (r.days === 0 ? "today" : r.days + "d") + "</span>" : ""); })) +
      card("Highest cash yield", yields.length ? yields[0].cash_yield.toFixed(2) + "%" : "–",
        list(yields.slice(0, 5), function (r) { return r.cash_yield.toFixed(2) + "% · " + pc(r.cash) + " cash"; })) +
      card("Largest bonus", bonus.length ? pc(bonus[0].bonus) : "–",
        list(bonus.slice(0, 5), function (r) { return pc(r.bonus) + (r.cash ? " + " + pc(r.cash) + " cash" : ""); }));
  }

  function render() {
    var rows = filtered();
    $("dvCount").textContent = rows.length + " of " + ROWS.length;
    renderCards(rows);
    renderTable(sorted(rows));
  }

  document.querySelector("#dvTable thead").addEventListener("click", function (e) {
    var th = e.target.closest("th"); if (!th) return;
    var k = th.dataset.k;
    var numeric = th.classList.contains("n") || k === "announced";
    sort = sort.k === k ? { k: k, dir: -sort.dir } : { k: k, dir: numeric ? -1 : 1 };
    render();
  });
  ["dvYear", "dvSector", "dvKind", "dvStatus"].forEach(function (id) { $(id).addEventListener("change", render); });
  $("dvFind").addEventListener("input", render);
  render();
})();
