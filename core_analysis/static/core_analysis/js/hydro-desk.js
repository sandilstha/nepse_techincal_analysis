/* Hydropower desk — DoED monthly energy sales per listed hydro company. */
(function () {
  "use strict";
  var CFG = window.HD_CONFIG || {};
  var data = null, view = "companies", sortKey = "gen12_gwh", sortDir = -1, selected = null;

  function el(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function num(v, d) {
    if (v == null || isNaN(v)) return "—";
    return Number(v).toLocaleString("en-US", { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 });
  }
  function pct(v, d) {
    if (v == null || isNaN(v)) return "<span class='hd-dim'>—</span>";
    var cls = v > 0 ? "hd-pos" : v < 0 ? "hd-neg" : "";
    return "<span class='" + cls + "'>" + (v > 0 ? "+" : "") + num(v, d == null ? 1 : d) + "%</span>";
  }
  function bsLabel(ym) {
    if (!ym) return "—";
    var M = ["", "Bai", "Jes", "Asa", "Shr", "Bha", "Asw", "Kar", "Man", "Pou", "Mag", "Fal", "Cha"];
    var p = ym.split("/");
    return M[+p[1]] + " " + p[0];
  }

  function royaltyCell(r) {
    if (r.royalty_paid == null) return "<span class='hd-dim'>—</span>";
    var arrears = r.royalty_arrears || (r.flag || "").indexOf("Royalty arrears") >= 0;
    var cls = arrears ? "hd-neg" : (r.royalty_paid < 90 ? "hd-warn" : "");
    var fy = data && data.kpis ? data.kpis.royalty_fy : "";
    return "<span class='" + cls + "' title='Share of FY " + esc(fy) + " royalty paid to DoED" +
      (r.royalty_due_m ? "; Rs " + num(r.royalty_due_m, 1) + " M still unpaid" : "") + "'>" + num(r.royalty_paid, 0) + "%</span>";
  }

  function licenseCell(v) {
    if (v == null) return "—";
    if (v < 0) return "<span class='hd-warn' title='The validity date in DoED has passed; the register is usually not updated after renewal'>passed</span>";
    return "<span class='" + (v <= 5 ? "hd-warn" : "") + "'>" + num(v, 1) + "y</span>";
  }

  // ── columns ──────────────────────────────────────────────────────────────
  var COMPANY_COLS = [
    { k: "symbol", h: "Symbol", f: function (r) {
        return "<a class='hd-sym' href='" + CFG.stockUrl + encodeURIComponent(r.symbol) + "/' onclick='event.stopPropagation()'>" +
          esc(r.symbol) + "</a><div class='hd-sub'>" + esc(r.name) + "</div>"; } },
    { k: "plants", h: "Plants", num: 1, f: function (r) {
        return "<span title='" + esc(r.plant_names) + "'>" + r.plants + "</span>"; } },
    { k: "mw", h: "MW", num: 1, f: function (r) { return num(r.mw, 1); } },
    { k: "gen12_gwh", h: "Gen 12m GWh", num: 1, f: function (r) { return num(r.gen12_gwh, 1); } },
    { k: "rev12_m", h: "Revenue 12m Rs M", num: 1, f: function (r) { return num(r.rev12_m, 0); } },
    { k: "plf", h: "Load factor", num: 1, f: function (r) { return r.plf == null ? "<span class='hd-dim'>—</span>" : num(r.plf, 1) + "%"; } },
    { k: "yoy", h: "Gen YoY", num: 1, f: function (r) { return pct(r.yoy); } },
    { k: "tariff", h: "Rs/kWh", num: 1, f: function (r) { return num(r.tariff, 2); } },
    { k: "royalty_rate", h: "Royalty", num: 1, f: function (r) { return r.royalty_rate == null ? "—" : num(r.royalty_rate, 1) + "%"; } },
    { k: "step_up_in", h: "Step-up in", num: 1, f: function (r) {
        return r.step_up_in == null ? "<span class='hd-dim'>passed</span>" :
          "<span class='" + (r.step_up_in <= 3 ? "hd-warn" : "") + "'>" + num(r.step_up_in, 1) + "y</span>"; } },
    { k: "license_left", h: "License left", num: 1, f: function (r) {
        return licenseCell(r.license_left); } },
    { k: "royalty_paid", h: "Royalty paid", num: 1, f: royaltyCell },
    { k: "latest", h: "Data to", f: function (r) {
        return r.no_data ? "<span class='hd-dim'>no data</span>" :
          bsLabel(r.latest) + (r.stale ? " <span class='hd-warn' title='Some plants have older data'>*</span>" : ""); } },
    { k: "price", h: "Price", num: 1, f: function (r) { return num(r.price, 1); } },
    { k: "chg30", h: "1M", num: 1, f: function (r) { return pct(r.chg30); } },
    { k: "grade", h: "Grade", f: function (r) { return r.grade ? "<span class='sg-grade hd-grade-" + esc(r.grade.replace("+", "p")) + "'>" + esc(r.grade) + "</span>" : "—"; } },
    { k: "flag", h: "Watch", f: function (r) { return r.flag ? "<span class='hd-flag'>" + esc(r.flag) + "</span>" : ""; } },
  ];
  var PLANT_COLS = [
    { k: "name", h: "Plant", f: function (r) {
        return "<b>" + esc(r.name) + "</b><div class='hd-sub'>" + esc(r.company) + (r.river ? " · " + esc(r.river) : "") + "</div>"; } },
    { k: "symbol", h: "Listed", f: function (r) {
        return r.symbol ? "<a class='hd-sym' href='" + CFG.stockUrl + encodeURIComponent(r.symbol) + "/' onclick='event.stopPropagation()'>" + esc(r.symbol) + "</a>" : "<span class='hd-dim'>—</span>"; } },
    { k: "mw", h: "MW", num: 1, f: function (r) { return num(r.mw, 1); } },
    { k: "cod", h: "COD (BS)", f: function (r) { return esc(r.cod || "—"); } },
    { k: "gen12_gwh", h: "Gen 12m GWh", num: 1, f: function (r) { return num(r.gen12_gwh, 2); } },
    { k: "rev12_m", h: "Revenue 12m Rs M", num: 1, f: function (r) { return num(r.rev12_m, 1); } },
    { k: "plf", h: "Load factor", num: 1, f: function (r) { return r.plf == null ? "<span class='hd-dim'>—</span>" : num(r.plf, 1) + "%"; } },
    { k: "yoy", h: "Gen YoY", num: 1, f: function (r) { return pct(r.yoy); } },
    { k: "dry_share", h: "Dry share", num: 1, f: function (r) { return r.dry_share == null ? "—" : num(r.dry_share, 1) + "%"; } },
    { k: "tariff", h: "Rs/kWh", num: 1, f: function (r) { return num(r.tariff, 2); } },
    { k: "royalty_rate", h: "Royalty", num: 1, f: function (r) { return r.royalty_rate == null ? "—" : num(r.royalty_rate, 1) + "%"; } },
    { k: "years_op", h: "Years run", num: 1, f: function (r) { return num(r.years_op, 1); } },
    { k: "license_left", h: "License left", num: 1, f: function (r) {
        return licenseCell(r.license_left); } },
    { k: "royalty_paid", h: "Royalty paid", num: 1, f: royaltyCell },
    { k: "latest", h: "Data to", f: function (r) { return r.latest ? bsLabel(r.latest) : "<span class='hd-dim'>no data</span>"; } },
    { k: "flag", h: "Watch", f: function (r) { return r.flag ? "<span class='hd-flag'>" + esc(r.flag) + "</span>" : ""; } },
  ];

  // ── KPIs ─────────────────────────────────────────────────────────────────
  // Analyst research view (hydro_company_research, from the analyst Google Sheet).
  var PRIO_RANK = { HIGH: 3, MEDIUM: 2, ROUTINE: 1 };
  function doedMw(sym) {
    var c = data && data.companies ? data.companies.filter(function (x) { return x.symbol === sym; })[0] : null;
    return c ? c.mw : null;
  }
  var RESEARCH_COLS = [
    { k: "symbol", h: "Symbol", f: function (r) { return "<b>" + esc(r.symbol) + "</b>"; } },
    { k: "company", h: "Company", f: function (r) { return esc(r.company); } },
    { k: "prio_rank", h: "Priority", num: 1, f: function (r) {
      return r.review_priority ? "<span class='hd-prio hd-prio-" + esc(r.review_priority.toLowerCase()) + "'>" + esc(r.review_priority) + "</span>" : "—"; } },
    { k: "risk_tags", h: "Risk / event tags", f: function (r) {
      return r.risk_tags ? r.risk_tags.split("|").map(function (t) { return "<span class='hd-tag'>" + esc(t.trim()) + "</span>"; }).join(" ") : ""; } },
    { k: "capacity_mw", h: "MW", num: 1, f: function (r) { return num(r.capacity_mw, 1); } },
    { k: "doed_mw", h: "DoED MW", num: 1, f: function (r) { return r.doed_mw == null ? "<span class='hd-dim'>—</span>" : num(r.doed_mw, 1); } },
    { k: "project_stage", h: "Stage", f: function (r) { return esc(r.project_stage || "—"); } },
    { k: "contracted_gwh", h: "GWh/yr", num: 1, f: function (r) { return num(r.contracted_gwh, 1); } },
    { k: "energy_basis", h: "Energy basis", f: function (r) { return "<span class='hd-dim'>" + esc(r.energy_basis || "") + "</span>"; } },
    { k: "issuer_rating", h: "Rating", f: function (r) { return esc(r.issuer_rating || "—"); } },
    { k: "rating_band", h: "Band", f: function (r) { return esc(r.rating_band || ""); } },
    { k: "rating_agency", h: "Agency", f: function (r) { return esc(r.rating_agency || ""); } },
    { k: "rating_date", h: "Rated", f: function (r) { return esc(r.rating_date || "—"); } }
  ];
  function researchRows() {
    return (data.research || []).map(function (r) {
      r.prio_rank = PRIO_RANK[r.review_priority] || 0;
      r.doed_mw = doedMw(r.symbol);
      return r;
    });
  }
  function researchHtml(r) {
    function block(t, v) {
      return v ? "<div class='hd-rs-block'><div class='hd-rs-h'>" + t + "</div><div class='hd-rs-t'>" + esc(v) + "</div></div>" : "";
    }
    return "<div class='hd-rs'>" +
      block("Direct projects &amp; status", r.direct_projects) +
      block("Investments / subsidiaries / associates", r.investments) +
      block("Construction / COD progress", r.construction_progress) +
      block("Credit &amp; operational watchouts", r.watchouts) +
      block("Promoters / major shareholders", r.promoters) +
      "<div class='hd-rs-foot'>Analyst sheet, synced " + esc(r.synced_at || "—") +
      " · <a href='?tab=hydro#" + encodeURIComponent(r.symbol) + "' data-open='" + esc(r.symbol) + "'>Show " + esc(r.symbol) + " monthly generation</a>" +
      "</div></div>";
  }

  function renderKpis() {
    var k = data.kpis;
    function kpi(label, val, sub, cls) {
      return "<div class='dsx-kpi'><span class='dsx-kpi-label'>" + label + "</span><span class='dsx-kpi-val " + (cls || "") + "'>" +
        val + "</span><span class='dsx-kpi-sub'>" + sub + "</span></div>";
    }
    el("hd-kpis").innerHTML =
      kpi("Plants (&gt;1 MW)", num(k.plants), num(k.mw, 0) + " MW in DoED's register") +
      kpi("Listed companies", num(k.listed), num(k.listed_mw, 0) + " MW · " + num(k.listed_share, 0) + "% of capacity") +
      kpi("Listed generation YoY", k.yoy == null ? "—" : (k.yoy > 0 ? "+" : "") + num(k.yoy, 1) + "%",
          "same months, a year earlier", k.yoy > 0 ? "num-pos" : k.yoy < 0 ? "num-neg" : "") +
      kpi("Royalty step-up ≤ 3 yrs", num(k.step_soon), "listed plants nearing 15 years (2% → 10%)") +
      kpi("Royalty arrears", num(k.arrears), k.royalty_fy ? "listed companies with &gt;50% of FY " + esc(k.royalty_fy) + " royalty unpaid" : "no completed year synced",
          k.arrears ? "num-neg" : "") +
      kpi("Data to", esc(data.latest_label || "—"), "DoED posts with ~3-month lag");
  }

  // ── table ────────────────────────────────────────────────────────────────
  function rowsFor() {
    var research = view === "research";
    var rows = research ? researchRows() : view === "companies" ? data.companies : data.plants;
    var q = (el("hd-search").value || "").trim().toLowerCase();
    var f = research ? "" : el("hd-filter").value;
    rows = rows.filter(function (r) {
      if (q) {
        var hay = (research
          ? [r.symbol, r.company, r.review_priority, r.risk_tags, r.project_stage, r.issuer_rating, r.rating_band,
             r.rating_agency, r.direct_projects, r.investments, r.construction_progress, r.watchouts, r.promoters]
          : [r.symbol, r.name, r.company, r.plant_names, r.river]).join(" ").toLowerCase();
        if (hay.indexOf(q) < 0) return false;
      }
      if (f === "flag" && !r.flag) return false;
      if (f === "up" && !(r.yoy > 0)) return false;
      if (f === "down" && !(r.yoy < 0)) return false;
      return true;
    });
    var cols = colsFor();
    var col = cols.filter(function (c) { return c.k === sortKey; })[0];
    rows = rows.slice().sort(function (a, b) {
      var x = a[sortKey], y = b[sortKey];
      var xn = x == null || x === "", yn = y == null || y === "";
      if (xn && yn) return 0;
      if (xn) return 1;
      if (yn) return -1;
      if (col && col.num) return (x - y) * sortDir;
      return String(x).localeCompare(String(y)) * sortDir;
    });
    return rows;
  }

  function colsFor() { return view === "research" ? RESEARCH_COLS : view === "companies" ? COMPANY_COLS : PLANT_COLS; }

  function renderTable() {
    el("hd-map-card").hidden = view !== "map";
    el("hd-table-card").hidden = view === "map";
    el("hd-note").hidden = view === "research";
    el("hd-note-research").hidden = view !== "research";
    el("hd-filter").disabled = view === "research";
    el("hd-table").classList.toggle("hd-research", view === "research");
    el("hd-csv").href = CFG.api + (view === "research" ? "?format=research_csv" : "?format=csv");
    el("hd-csv").title = view === "research" ? "Download the analyst research table" : "Download the listed-company table";
    if (view === "map") { renderMap(); return; }
    var cols = colsFor();
    var rows = rowsFor();
    var head = "<thead><tr>" + cols.map(function (c) {
      var arrow = c.k === sortKey ? (sortDir < 0 ? " ▾" : " ▴") : "";
      return "<th class='hd-th" + (c.num ? " num" : "") + "' data-k='" + c.k + "'>" + c.h + arrow + "</th>";
    }).join("") + "</tr></thead>";
    var body = rows.length ? rows.map(function (r) {
      var key = view === "plants" ? r.id : r.symbol;
      var sel = selected && String(selected.key) === String(key) ? " hd-selected" : "";
      var tr = "<tr class='hd-row" + sel + "' data-key='" + esc(key) + "'>" + cols.map(function (c) {
        return "<td" + (c.num ? " class='num'" : "") + ">" + c.f(r) + "</td>";
      }).join("") + "</tr>";
      if (view === "research" && sel) tr += "<tr class='hd-rs-row'><td colspan='" + cols.length + "'>" + researchHtml(r) + "</td></tr>";
      return tr;
    }).join("") : "<tr><td colspan='" + cols.length + "' class='dsx-empty'>Nothing matches.</td></tr>";
    el("hd-table").innerHTML = head + "<tbody>" + body + "</tbody>";
    el("hd-sub").textContent = rows.length + " shown";
    el("hd-table-title").textContent = view === "research"
      ? "ANALYST RESEARCH — PRIORITY, CREDIT RATING & WATCHOUTS (CLICK A ROW FOR NOTES)"
      : view === "companies"
      ? "LISTED HYDRO COMPANIES — TRAILING 12 MONTHS OF ENERGY SALES"
      : "ALL PLANTS IN DoED'S REGISTER — TRAILING 12 MONTHS";
  }

  // ── map ──────────────────────────────────────────────────────────────────
  var map = null, plantLayer = null, riverPick = "";
  var KIND_COLOR = { listed: "#16a34a", nea: "#2563eb", other: "#9333ea" };
  var NEPAL = [[26.35, 80.05], [30.45, 88.2]];

  function initMap() {
    map = L.map("hd-map", { zoomSnap: 0.5, scrollWheelZoom: true });
    var topo = L.tileLayer("https://{s}.tile.opentopomap.org/{z}/{x}/{y}.png", {
      maxZoom: 17, attribution: "Map data &copy; OpenStreetMap contributors, SRTM | Style &copy; OpenTopoMap (CC-BY-SA)" });
    var osm = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19, attribution: "&copy; OpenStreetMap contributors" });
    var sat = L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {
      maxZoom: 18, attribution: "Imagery &copy; Esri" });
    var rivers = L.tileLayer("https://tiles.arcgis.com/tiles/P3ePLMYs2RVChkJx/arcgis/rest/services/Esri_Hydro_Reference_Overlay/MapServer/tile/{z}/{y}/{x}", {
      maxZoom: 18, opacity: 0.95, attribution: "Rivers &copy; Esri World Hydro" });
    var districts = L.geoJSON(null, {
      style: { color: "#475569", weight: 0.8, opacity: 0.8, fill: false },
      onEachFeature: function (f, l) { l.bindTooltip(f.properties.name + " · " + f.properties.province, { sticky: true }); }
    });
    topo.addTo(map); rivers.addTo(map); districts.addTo(map);
    fetch(CFG.districts).then(function (r) { return r.json(); }).then(function (g) { districts.addData(g); districts.bringToBack(); });
    plantLayer = L.layerGroup().addTo(map);
    L.control.layers({ "Terrain": topo, "Streets": osm, "Satellite": sat },
                     { "Rivers": rivers, "District borders": districts }, { collapsed: true }).addTo(map);
    var legend = L.control({ position: "bottomleft" });
    legend.onAdd = function () {
      var d = L.DomUtil.create("div", "hd-map-legend");
      d.innerHTML = "<span><i style='background:" + KIND_COLOR.listed + "'></i>Listed</span>" +
        "<span><i style='background:" + KIND_COLOR.nea + "'></i>NEA</span>" +
        "<span><i style='background:" + KIND_COLOR.other + "'></i>Other</span>" +
        "<span><i class='hd-lg-dash'></i>Approx. (district)</span>";
      return d;
    };
    legend.addTo(map);
    map.fitBounds(NEPAL);
    map.on("popupopen", function (e) {
      var b = e.popup.getElement().querySelector("[data-plant]");
      if (b) b.addEventListener("click", function () { openDetail(b.getAttribute("data-plant")); });
    });
  }

  function popupHtml(r) {
    var sym = r.symbol ? " · <a href='" + CFG.stockUrl + encodeURIComponent(r.symbol) + "/'>" + esc(r.symbol) + "</a>" : "";
    var loc = r.loc === "doed" ? "DoED coordinates" : "approx. — " + esc(r.district) + " district centre";
    return "<div class='hd-pop'><b>" + esc(r.name) + "</b><div class='hd-sub'>" + esc(r.company) + sym + "</div>" +
      "<table>" +
      "<tr><td>Capacity</td><td>" + num(r.mw, 1) + " MW</td></tr>" +
      "<tr><td>River</td><td>" + esc(r.river || "—") + "</td></tr>" +
      "<tr><td>District</td><td>" + esc(r.district || "—") + (r.province ? ", " + esc(r.province) : "") + "</td></tr>" +
      "<tr><td>COD (BS)</td><td>" + esc(r.cod || "—") + "</td></tr>" +
      "<tr><td>Gen 12m</td><td>" + num(r.gen12_gwh, 1) + " GWh" + (r.plf != null ? " · LF " + num(r.plf, 0) + "%" : "") + "</td></tr>" +
      "<tr><td>YoY</td><td>" + pct(r.yoy) + "</td></tr>" +
      "<tr><td>Location</td><td>" + loc + "</td></tr></table>" +
      (r.latest ? "<button type='button' class='hd-pop-btn' data-plant='" + r.id + "'>Monthly chart</button>" : "") + "</div>";
  }

  function titleCase(s) {
    return s.toLowerCase().replace(/(^|[\s(\-])([a-z])/g, function (m, p, c) { return p + c.toUpperCase(); });
  }

  function riverKey(s) { return String(s || "").trim().replace(/\s+/g, " ").toLowerCase(); }

  function renderRivers() {
    var agg = {};
    data.plants.forEach(function (r) {
      var k = riverKey(r.river);
      if (!k || !/[a-z]{3}/.test(k)) return;   // skip blanks and junk like "11"
      var a = agg[k] || (agg[k] = { name: titleCase(String(r.river).trim()), mw: 0, n: 0, listed: 0 });
      a.mw += r.mw || 0; a.n += 1; if (r.symbol) a.listed += 1;
    });
    var list = Object.keys(agg).map(function (k) { return agg[k]; })
      .sort(function (a, b) { return b.mw - a.mw; }).slice(0, 40);
    el("hd-rivers").innerHTML = list.map(function (a) {
      var on = riverKey(a.name) === riverPick ? " hd-river-on" : "";
      return "<button type='button' class='hd-river" + on + "' data-river='" + esc(a.name) + "'><span>" + esc(a.name) +
        "</span><span class='hd-river-n'>" + a.n + " plant" + (a.n > 1 ? "s" : "") + (a.listed ? " · " + a.listed + " listed" : "") +
        "</span><b>" + num(a.mw, 0) + " MW</b></button>";
    }).join("");
  }

  function renderMap() {
    if (!window.L) { el("hd-map").innerHTML = "<div class='dsx-empty'>The map library could not load (no internet?).</div>"; return; }
    if (!map) initMap();
    setTimeout(function () { map.invalidateSize(); }, 60);
    plantLayer.clearLayers();
    var rows = rowsFor();
    if (riverPick) rows = rows.filter(function (r) { return riverKey(r.river) === riverPick; });
    var placed = rows.filter(function (r) { return r.lat != null && r.lon != null; })
      .sort(function (a, b) { return (b.mw || 0) - (a.mw || 0); });
    placed.forEach(function (r) {
      var c = KIND_COLOR[r.kind] || KIND_COLOR.other, approx = r.loc !== "doed";
      L.circleMarker([r.lat, r.lon], {
        radius: Math.min(26, 3.5 + Math.sqrt(r.mw || 1) * 1.25), color: c, weight: approx ? 1.6 : 1.2,
        dashArray: approx ? "3 3" : null, fillColor: c, fillOpacity: approx ? 0.22 : 0.6
      }).bindTooltip(esc(r.name) + " · " + num(r.mw, 1) + " MW").bindPopup(popupHtml(r), { maxWidth: 300 }).addTo(plantLayer);
    });
    var exact = placed.filter(function (r) { return r.loc === "doed"; }).length;
    el("hd-map-sub").textContent = placed.length + " plants on map (" + exact + " exact, " + (placed.length - exact) +
      " approx.)" + (rows.length > placed.length ? " · " + (rows.length - placed.length) + " without a location" : "") +
      (riverPick ? " · river: " + riverPick : "");
    renderRivers();
    if (riverPick && placed.length) {
      map.fitBounds(L.latLngBounds(placed.map(function (r) { return [r.lat, r.lon]; })).pad(0.4), { maxZoom: 11 });
    }
  }

  // ── detail chart ─────────────────────────────────────────────────────────
  function drawChart(rows) {
    rows = rows.slice(-36);
    var W = 900, H = 260, L = 48, R = 12, T = 14, B = 34;
    if (!rows.length) { el("hd-chart").innerHTML = "<div class='dsx-empty'>No monthly data.</div>"; return; }
    var max = 0;
    rows.forEach(function (r) { max = Math.max(max, r.gwh || 0, r.prev_gwh || 0); });
    max = max || 1;
    var step = Math.pow(10, Math.floor(Math.log10(max)));
    var top = Math.ceil(max / step) * step; if (top / step > 6) step *= 2; else if (top / step < 3) step /= 2;
    top = Math.ceil(max / step) * step;
    var bw = (W - L - R) / rows.length;
    function y(v) { return T + (H - T - B) * (1 - v / top); }
    var s = "<svg viewBox='0 0 " + W + " " + H + "' class='hd-svg' role='img' aria-label='Monthly generation'>";
    for (var t = 0; t <= top + 1e-9; t += step) {
      s += "<line x1='" + L + "' x2='" + (W - R) + "' y1='" + y(t) + "' y2='" + y(t) + "' class='hd-grid'/>" +
           "<text x='" + (L - 6) + "' y='" + (y(t) + 3) + "' class='hd-ax' text-anchor='end'>" + (+t.toFixed(3)) + "</text>";
    }
    var prevPts = [];
    rows.forEach(function (r, i) {
      var x = L + i * bw;
      var h = (H - T - B) * (r.gwh / top);
      s += "<rect x='" + (x + bw * 0.14) + "' y='" + y(r.gwh) + "' width='" + (bw * 0.72) + "' height='" + Math.max(h, 0) +
           "' class='" + (r.dry ? "hd-bar-dry" : "hd-bar-wet") + (r.partial ? " hd-bar-part" : "") + "'><title>" + esc(r.label) + (r.partial ? " — partial: " + esc(r.partial) : "") + " (~" + esc(r.ad) + "): " +
           num(r.gwh, 2) + " GWh, Rs " + num(r.rev_m, 1) + " M" + (r.cf != null ? ", " + num(r.cf, 0) + "% of capacity" : "") +
           (r.prev_gwh != null ? " · last year " + num(r.prev_gwh, 2) + " GWh" : "") + "</title></rect>";
      if (r.prev_gwh != null) prevPts.push((x + bw / 2) + "," + y(r.prev_gwh));
      if (i % 3 === 0 || i === rows.length - 1) {
        s += "<text x='" + (x + bw / 2) + "' y='" + (H - B + 14) + "' class='hd-ax' text-anchor='middle'>" + esc(r.label) + "</text>" +
             "<text x='" + (x + bw / 2) + "' y='" + (H - B + 26) + "' class='hd-ax hd-ax2' text-anchor='middle'>" + esc(r.ad) + "</text>";
      }
    });
    if (prevPts.length > 1) s += "<polyline points='" + prevPts.join(" ") + "' class='hd-prev'/>";
    s += "<text x='" + L + "' y='10' class='hd-ax'>GWh</text></svg>";
    el("hd-chart").innerHTML = s;
  }

  function drawMonths(rows) {
    var last = rows.slice(-12).reverse();
    el("hd-months").innerHTML =
      "<thead><tr><th>Month (BS)</th><th>~AD</th><th class='num'>GWh</th><th class='num'>Last year</th>" +
      "<th class='num'>YoY</th><th class='num'>Revenue Rs M</th><th class='num'>% of capacity</th></tr></thead><tbody>" +
      last.map(function (r) {
        var yoy = r.prev_gwh && !r.partial ? (r.gwh / r.prev_gwh - 1) * 100 : null;
        return "<tr><td>" + esc(r.label) + (r.dry ? " <span class='hd-dim'>dry</span>" : "") + (r.partial ? " <span class='hd-flag' title='" + esc(r.partial) + "'>partial</span>" : "") + "</td><td>" + esc(r.ad) +
          "</td><td class='num'>" + num(r.gwh, 2) + "</td><td class='num'>" + num(r.prev_gwh, 2) + "</td><td class='num'>" +
          pct(yoy) + "</td><td class='num'>" + num(r.rev_m, 1) + "</td><td class='num'>" + (r.cf == null ? "—" : num(r.cf, 0) + "%") + "</td></tr>";
      }).join("") + "</tbody>";
  }

  function openDetail(key) {
    selected = { key: key, view: view };
    renderTable();
    var url = CFG.series + (view === "companies" ? "?symbol=" + encodeURIComponent(key) : "?plant=" + encodeURIComponent(key));
    el("hd-detail").hidden = false;
    el("hd-detail-title").textContent = "Loading…";
    el("hd-chart").innerHTML = "";
    el("hd-months").innerHTML = "";
    fetch(url).then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) { el("hd-detail-title").textContent = d.error || "Could not load"; return; }
      var title = view === "companies" ? key + " · " : "";
      el("hd-detail-title").textContent = (title + d.plants.join(", ") + " · " + num(d.mw, 1) + " MW").toUpperCase();
      drawChart(d.rows);
      drawMonths(d.rows);
      el("hd-detail").scrollIntoView({ behavior: "smooth", block: "nearest" });
    }).catch(function () { el("hd-detail-title").textContent = "Could not load the monthly series."; });
  }

  // View pills: Listed companies | All plants | Map.
  function setView(v) {
    view = v; sortKey = v === "research" ? "prio_rank" : "gen12_gwh"; sortDir = -1; selected = null;
    [].forEach.call(el("hd-view").querySelectorAll(".dsx-pill"), function (p) {
      p.classList.toggle("active", p.getAttribute("data-val") === v);
    });
    el("hd-detail").hidden = true;
    if (data) renderTable();
  }

  // ── load + wiring ────────────────────────────────────────────────────────
  var loading = false;
  function load(refresh) {
    loading = true;
    el("hd-table").innerHTML = "<tbody><tr><td class='dsx-empty'>Loading DoED data…</td></tr></tbody>";
    fetch(CFG.api + (refresh ? "?refresh=1" : "")).then(function (r) { return r.json(); }).then(function (d) {
      loading = false;
      if (!d.ok) {
        el("hd-kpis").innerHTML = "";
        el("hd-table").innerHTML = "<tbody><tr><td class='dsx-empty'>" + esc(d.error || "No data") + "</td></tr></tbody>";
        return;
      }
      data = d;
      renderKpis();
      renderTable();
      // Deep link: /fundamentals/?tab=hydro#UPPER opens that company's detail; #map the map.
      var h = decodeURIComponent((location.hash || "").slice(1)).toUpperCase();
      if (h === "MAP") { setView("map"); return; }
      if (h === "RESEARCH") { setView("research"); return; }
      if (h && !selected && data.companies.some(function (c) { return c.symbol === h; })) openDetail(h);
    }).catch(function () {
      loading = false;
      el("hd-table").innerHTML = "<tbody><tr><td class='dsx-empty'>Could not load the hydropower desk.</td></tr></tbody>";
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    el("hd-view").addEventListener("click", function (e) {
      var pill = e.target.closest(".dsx-pill");
      if (pill) setView(pill.getAttribute("data-val"));
    });
    el("hd-search").addEventListener("input", function () { if (data) renderTable(); });
    el("hd-rivers").addEventListener("click", function (e) {
      var b = e.target.closest("[data-river]");
      if (!b) return;
      var k = riverKey(b.getAttribute("data-river"));
      riverPick = riverPick === k ? "" : k;
      if (!riverPick) map.fitBounds(NEPAL);
      renderMap();
    });
    el("hd-filter").addEventListener("change", function () { if (data) renderTable(); });
    el("hd-refresh").addEventListener("click", function () { load(true); });
    el("hd-close").addEventListener("click", function () { el("hd-detail").hidden = true; selected = null; if (data) renderTable(); });
    el("hd-table").addEventListener("click", function (e) {
      var th = e.target.closest("th.hd-th");
      if (th) {
        var k = th.getAttribute("data-k");
        if (k === sortKey) sortDir = -sortDir; else { sortKey = k; sortDir = th.classList.contains("num") ? -1 : 1; }
        renderTable();
        return;
      }
      var link = e.target.closest("a[data-open]");
      if (link) {                                   // research notes -> that company's monthly chart
        e.preventDefault();
        var sym = link.getAttribute("data-open");
        setView("companies");
        if (data.companies.some(function (c) { return c.symbol === sym; })) openDetail(sym);
        return;
      }
      if (e.target.closest("a, .hd-rs-row")) return;
      var tr = e.target.closest("tr.hd-row");
      if (!tr) return;
      if (view === "research") {
        var k2 = tr.getAttribute("data-key");
        selected = selected && selected.key === k2 ? null : { key: k2 };
        renderTable();
        return;
      }
      openDetail(tr.getAttribute("data-key"));
    });
    // Inside the Fundamentals page: fetch only when the Hydropower tab opens.
    var panel = el("panel-hydro"), tab = document.querySelector(".dsx-tab[data-tab='hydro']");
    if (!tab || !panel || panel.classList.contains("active")) { load(false); return; }
    tab.addEventListener("click", function () {
      if (!data && !loading) load(false);
      else if (map) setTimeout(function () { map.invalidateSize(); }, 60);
    });
  });
})();
