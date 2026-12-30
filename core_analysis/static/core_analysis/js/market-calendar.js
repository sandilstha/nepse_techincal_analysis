/* Market calendar (/calendar/). Data: services/market_calendar.month and .coming. */
(function () {
  "use strict";
  var root = document.getElementById("marketCalendar");
  if (!root) return;
  var $ = function (id) { return document.getElementById(id); };
  var stockUrl = root.dataset.stockUrl.replace(/\/$/, "");
  var data = JSON.parse($("mcMonth").textContent), ahead = JSON.parse($("mcComingData").textContent);
  var chosen = data.today, asked = 0, opened = {};          // opened: days of the list the reader clicked

  var MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  var DAY = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; }); }
  function pc(v) { return String(Math.round(v * 100) / 100) + "%"; }
  function when(iso) { var p = iso.split("-"); return new Date(+p[0], p[1] - 1, +p[2]); }
  function brief(iso) { var d = when(iso); return DAY[d.getDay()].slice(0, 3) + " " + d.getDate() + " " + MON[d.getMonth()]; }
  function full(iso) { var d = when(iso); return DAY[d.getDay()] + ", " + d.getDate() + " " + MON[d.getMonth()] + " " + d.getFullYear(); }
  function many(n, one, more) { return n + " " + (n === 1 ? one : more); }

  function meets(e) { return e.kind === "agm" || e.kind === "sgm"; }
  function dividend(e) { return [e.bonus ? pc(e.bonus) + " bonus" : "", e.cash ? pc(e.cash) + " cash" : ""].filter(Boolean).join(" + "); }

  function festive(e) { return e.kind === "festival"; }
  function business(e) { return e.kind !== "festival" && e.kind !== "holiday"; }

  function shown(list) {
    var k = $("mcKind").value, q = $("mcFind").value.trim().toUpperCase();
    return list.filter(function (e) {
      if (festive(e)) return k === "festival" ? e.find.toUpperCase().indexOf(q) !== -1 : !k && !q;
      if (k === "meet" ? !meets(e) : k && e.kind !== k) return false;
      return !q || e.symbol.indexOf(q) !== -1 || e.name.toUpperCase().indexOf(q) !== -1;
    });
  }
  function on(list, date) { return list.filter(function (e) { return e.date === date; }); }

  /* ── the month ── */
  function line(cls, text) { return '<span class="mc-ev ' + cls + '">' + text + "</span>"; }

  function cell(d, evs) {
    var book = evs.filter(function (e) { return e.kind === "book"; }).length,
        last = evs.filter(function (e) { return e.kind === "last"; }).length,
        meet = evs.filter(meets).length, other = evs.filter(function (e) { return e.kind === "other"; }),
        hol = evs.filter(function (e) { return e.kind === "holiday"; }), fest = evs.filter(festive)[0], n = when(d.date).getDate(), h = "";
    if (hol.length) h += line("holiday", esc(hol[0].text));
    else if (fest) h += line("fest", esc(fest.text));       // a holiday nearly always is the festival, under NEPSE's name
    if (last) h += line("last", "<b>" + last + "</b> <i>last day to buy</i>");
    if (book) h += line("book", "<b>" + book + "</b> <i>book close</i>");
    if (meet) h += line("meet", "<b>" + meet + "</b> <i>AGM / SGM</i>");
    if (other.length) h += line("other", other.length === 1 ? esc((other[0].symbol ? other[0].symbol + ": " : "") + other[0].text) : "<b>" + other.length + "</b> <i>other</i>");
    var big = data.nepali ? d.bs_day : n, small = data.nepali ? n : d.bs_day;
    return '<button type="button" class="mc-cell' + (d["in"] ? "" : " out") + (d.open ? "" : " shut") + (d.today ? " today" : "") +
      '" data-date="' + d.date + '" aria-pressed="' + (d.date === chosen) + '" aria-label="' +
      esc(full(d.date) + ", " + d.bs + (d.tithi ? ", " + d.tithi : "") + (d.open ? "" : ", market closed") +
        (fest ? ", " + fest.text : "") + ", " + many(evs.filter(business).length, "company event", "company events")) + '">' +
      '<span class="mc-num"><b>' + big + '</b><i>' + esc(d.tithi) + "</i><small>" + small + "</small></span>" + h + "</button>";
  }

  function drawMonth() {
    var evs = shown(data.events);
    $("mcTitle").textContent = data.title;
    $("mcSub").textContent = data.sub;
    $("mcGrid").innerHTML = data.days.map(function (d) { return cell(d, on(evs, d.date)); }).join("");
    $("mcFoot").textContent = (data.nepali ? "Large number: Nepali date. Small number: English date. " : "Large number: English date. Small number: Nepali date. ") +
      "Shaded days: market closed." + (data.tithi ? "" : " There is no tithi and festival list for all of this month yet.") +
      (data.past_holidays ? " NEPSE has listed holidays only up to " + brief(data.holidays_to) + " " + data.holidays_to.slice(0, 4) + ", so later holidays are missing here." : "");
    $("mcRead").textContent = data.read_at ? "Notices last read: " + data.read_at + "." : "";
    drawDay();
  }

  /* ── one row, used by the day panel and the list ── */
  function company(e) {
    if (!e.symbol) return "<td>–</td>";
    var s = e.listed ? '<a class="mc-sym" href="' + stockUrl + "/" + encodeURIComponent(e.symbol) + '/">' + esc(e.symbol) + "</a>" : '<span class="mc-sym">' + esc(e.symbol) + "</span>";
    return "<td>" + s + '<span class="mc-sub">' + esc(e.name) + (e.listed ? "" : " (not listed)") + "</span></td>";
  }
  function what(e) {
    if (e.kind === "book") {
      return "Book close" + (dividend(e) ? '<span class="mc-sub mc-pay">' + dividend(e) + "</span>" : '<span class="mc-sub">for the meeting</span>');
    }
    if (e.kind === "last") return 'Last day to buy<span class="mc-sub mc-pay">' + dividend(e) + "</span>";
    if (meets(e)) return esc(e.label);
    return e.kind === "holiday" ? "Holiday" : festive(e) ? "Festival" : esc(e.text);
  }
  function details(e) {
    var out = [];
    if (e.kind === "holiday") out.push(esc(e.text));
    if (festive(e)) out.push(esc(e.all));
    if (e.kind === "last") out.push("Book close " + brief(e.book));
    if (e.kind === "book") {
      if (e.last_buy) out.push(e.late ? "Last day to buy was " + brief(e.last_buy) : "Last day to buy: <b>" + (e.last_buy === data.today ? "today" : brief(e.last_buy)) + "</b>");
      if (e.meeting) out.push("Meeting " + brief(e.meeting));
    }
    if (meets(e)) {
      if (e.venue) out.push(esc(e.venue));
      if (e.moved_from) out.push('<span class="mc-warn">Moved from ' + brief(e.moved_from) + "</span>");
      if (e.other_date) out.push('<span class="mc-warn">ShareSansar says ' + brief(e.other_date) + "</span>");
      if (e.book) out.push("Book close " + brief(e.book));
      if (e.pdf) out.push('<a href="' + esc(e.pdf) + '" target="_blank" rel="noopener">Notice (PDF)</a>');
    }
    var h = out.map(function (x) { return '<span class="mc-line">' + x + "</span>"; }).join("");
    if (e.agenda) h += "<details><summary>Agenda</summary>" + esc(e.agenda) + "</details>";
    return h || "–";
  }
  function row(e) { return "<tr>" + company(e) + "<td>" + what(e) + "</td><td>" + details(e) + "</td></tr>"; }

  /* ── the chosen day ── */
  function block(title, rows) {
    if (!rows.length) return "";
    return "<h3>" + title + " <span>" + rows.length + '</span></h3><ul class="mc-list">' + rows.map(function (e) {
      var c = company(e).replace(/^<td>|<\/td>$/g, "");
      return "<li>" + (e.symbol ? '<div class="mc-who">' + c + "</div>" : "") + '<div class="mc-what">' + what(e) + "</div>" +
        '<div class="mc-info">' + (e.kind === "other" ? "" : details(e)) + "</div></li>";
    }).join("") + "</ul>";
  }
  function drawDay() {
    var d = data.days.filter(function (x) { return x.date === chosen; })[0];
    Array.prototype.forEach.call($("mcGrid").children, function (b) { b.setAttribute("aria-pressed", b.dataset.date === chosen); });
    if (!d) { $("mcDay").innerHTML = '<p class="mc-none">Choose a day to see what is on it.</p>'; return; }
    var all = on(data.events, chosen), evs = shown(all), of = function (f) { return evs.filter(f); }, fest = all.filter(festive)[0];
    $("mcDay").innerHTML = "<h2>" + full(chosen) + (d.today ? ' <span class="mc-tag">Today</span>' : "") + "</h2>" +
      '<p class="mc-state">' + esc(d.bs) + (d.tithi ? " · " + esc(d.tithi) : "") + " · " + (d.open ? "Market open" : "Market closed: " + esc(d.why)) + "</p>" +
      (fest ? '<p class="mc-fest">' + esc(fest.all) + "</p>" : "") +
      block("Last day to buy", of(function (e) { return e.kind === "last"; })) +
      block("Book closures", of(function (e) { return e.kind === "book"; })) +
      block("AGMs and SGMs", of(meets)) +
      block("Other dates", of(function (e) { return e.kind === "other"; })) +
      (evs.some(business) ? "" : '<p class="mc-none">' +
        (all.some(business) ? "Nothing here matches your filter." : "No company events on this day.") + "</p>");
    $("mcDay").scrollTop = 0;
  }

  /* ── coming up ── */
  function sums(r) {
    var n = function (f) { return r.filter(f).length; }, is = function (k) { return function (e) { return e.kind === k; }; };
    var last = n(is("last")), book = n(is("book")), meet = n(meets), other = n(is("other"));
    return [last ? "last day to buy for " + last : "", book ? many(book, "book closure", "book closures") : "",
            meet ? many(meet, "meeting", "meetings") : "", other ? many(other, "other date", "other dates") : ""].filter(Boolean).join(", ") ||
      esc(r[0].text);
  }
  function drawComing() {
    var only = $("mcKind").value === "festival", h = "", searching = only || $("mcFind").value.trim() !== "";
    var evs = shown(ahead.events).filter(function (e) { return only || !festive(e); });      // the list is about companies
    ahead.days.forEach(function (d) {
      var r = on(evs, d.date), gap = Math.round((when(d.date) - when(data.today)) / 864e5);
      if (!r.length) return;
      var is = opened[d.date] == null ? searching || gap < 2 : opened[d.date];
      h += '<tr class="mc-date"><th colspan="3" scope="rowgroup"><button type="button" data-day="' + d.date + '" aria-expanded="' + is + '"><span>' +
        (gap === 0 ? "Today, " : gap === 1 ? "Tomorrow, " : "") + full(d.date) + " <small>" + esc(d.bs) + (gap > 1 ? " · in " + gap + " days" : "") +
        (d.open ? "" : " · market closed") + "</small></span><small>" + sums(r) + "</small></button></th></tr>" + (is ? r.map(row).join("") : "");
    });
    $("mcComing").innerHTML = h || '<tr><td colspan="3" class="mc-none">Nothing in this period matches your filter.</td></tr>';
    var n = evs.filter(function (e) { return e.kind === "last"; }).length;
    var b = evs.filter(function (e) { return e.kind === "book"; }).length, m = evs.filter(meets).length;
    $("mcCount").textContent = only ? many(evs.length, "day with a festival", "days with a festival") : many(n, "dividend", "dividends") + " you can still buy for, " + many(b, "book closure", "book closures") + ", " + many(m, "meeting", "meetings");
    $("mcUndated").textContent = ahead.undated ? many(ahead.undated, "company has", "companies have") +
      " declared a dividend but not a book close date yet. They are on the Dividends page under \u201cDate not announced\u201d." : "";
  }

  /* ── moving around ── */
  function load(month, cal, day) {
    var mine = ++asked;
    root.classList.add("busy");
    return fetch(root.dataset.monthUrl + "?cal=" + cal + (month ? "&month=" + month : "") + (day ? "&day=" + day : ""))
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (j) {
        if (mine !== asked) return;
        data = j;
        var inside = j.days.filter(function (d) { return d["in"]; });
        var has = function (iso) { return inside.some(function (d) { return d.date === iso; }); };
        var first = j.events.filter(function (e) { return !festive(e) && has(e.date); })[0];
        chosen = day && has(day) ? day : has(j.today) ? j.today : first ? first.date : inside[0].date;
        drawMonth();
      })
      .catch(function () { if (mine === asked) $("mcFoot").textContent = "This month could not be loaded. Check the connection and try again."; })
      .then(function () { if (mine === asked) root.classList.remove("busy"); });
  }
  function cal() { return $("mcCal").value; }

  $("mcPrev").onclick = function () { load(data.prev, cal()); };
  $("mcNext").onclick = function () { load(data.next, cal()); };
  $("mcToday").onclick = function () { load("", cal()); };
  $("mcCal").onchange = function () { load("", cal(), chosen); };     // the month holding the chosen day
  $("mcKind").onchange = $("mcFind").oninput = function () {
    var fest = $("mcKind").value === "festival";
    $("mcFindName").textContent = fest ? "Festival" : "Company";
    $("mcFind").placeholder = fest ? "Name, e.g. Lhosar" : "Symbol or name";
    drawMonth();
    drawComing();
  };
  $("mcGrid").onclick = function (ev) {
    var b = ev.target.closest(".mc-cell");
    if (!b) return;
    chosen = b.dataset.date;
    drawDay();
    if (window.matchMedia("(max-width: 1150px)").matches) $("mcDay").scrollIntoView({ block: "start" });
  };
  $("mcComing").onclick = function (ev) {
    var b = ev.target.closest("button[data-day]");
    if (!b) return;
    opened[b.dataset.day] = b.getAttribute("aria-expanded") !== "true";
    drawComing();
    $("mcComing").querySelector('button[data-day="' + b.dataset.day + '"]').focus();
  };
  $("mcAhead").onchange = function () {
    fetch(root.dataset.comingUrl + "?days=" + this.value).then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (j) { ahead = j; drawComing(); })
      .catch(function () { $("mcCount").textContent = "Could not load. Try again."; });
  };

  drawMonth();
  drawComing();
})();
