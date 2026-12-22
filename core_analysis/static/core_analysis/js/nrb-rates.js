/* NEPSE Data -> NRB Data: the line chart above the table. nepse-data.js sends the
 * loaded report as an "nd:loaded" event; everything else on the page is generic. */
(function () {
  "use strict";
  var chart = null, last = null;
  var HUES = { light: ["#257de0", "#f47230", "#00b894", "#f2a600"], dark: ["#338ced", "#e76624", "#00a888", "#d28e05"] };

  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

  // Steps are drawn as our own points (old value up to the day before a change): the library's
  // "stepline" falls to zero at the end when the lines have different numbers of points.
  function points(line) {
    var out = [];
    line.data.forEach(function (p, i) {
      var x = Date.parse(p[0]);
      if (line.step && i && x - 864e5 > out[out.length - 1].x) out.push({ x: x - 864e5, y: line.data[i - 1][1] });
      out.push({ x: x, y: p[1] });
    });
    return out;
  }

  function draw(meta) {
    last = meta;
    document.getElementById("nrb-checked").textContent = meta.checked ? "Last checked " + meta.checked + " (Nepal time)." : "";
    var c = meta.chart || {}, lines = c.lines || [], box = document.getElementById("nrb-chart-card");
    box.hidden = !lines.length;
    if (chart) { chart.destroy(); chart = null; }
    if (!lines.length || typeof ApexCharts === "undefined") return;
    document.getElementById("nrb-chart-title").textContent = c.title + ", %";
    var mode = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
    var few = lines.every(function (l) { return !l.step && l.data.length < 40; });
    chart = new ApexCharts(document.getElementById("nrb-chart"), {
      chart: { type: "line", height: 300, background: "transparent", toolbar: { show: false }, zoom: { enabled: false },
               animations: { enabled: false }, fontFamily: "Manrope, sans-serif", foreColor: css("--ink-2") },
      theme: { mode: mode },
      colors: HUES[mode],
      series: lines.map(function (l) {
        return { name: l.name, data: points(l) };
      }),
      stroke: { width: 2, curve: "straight" },
      markers: { size: few ? 4 : 0, strokeColors: css("--surface"), strokeWidth: 2, hover: { size: 5 } },
      grid: { borderColor: css("--line"), padding: { left: 8, right: 8 } },
      legend: { show: lines.length > 1, position: "top", horizontalAlign: "left" },
      dataLabels: { enabled: false },
      xaxis: { type: "datetime", tooltip: { enabled: false } },
      yaxis: { forceNiceScale: true, labels: { formatter: function (v) { return v == null ? "" : (+v.toFixed(2)) + "%"; } } },
      tooltip: { shared: true, intersect: false, x: { format: "dd MMM yyyy" },
                 y: { formatter: function (v) { return v == null ? "no reading" : v.toFixed(4) + "%"; } } }
    });
    chart.render();
  }

  document.addEventListener("nd:loaded", function (e) { draw(e.detail); });
  new MutationObserver(function () { if (last) draw(last); })
    .observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
})();
