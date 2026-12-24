/* RRG desk shell: mode switch, period chips, index picker, rotation-board focus.
 *
 * The charts themselves are drawn by dashboard.js and the forms are submitted
 * over AJAX by workbench-ajax.js; this file only wires the page around them.
 */
(function () {
  'use strict';

  var desk = document.getElementById('rrgDesk');
  if (!desk) return;

  // ── Mode switch ────────────────────────────────────────────────────────
  function setMode(mode) {
    desk.setAttribute('data-mode', mode);
    desk.querySelectorAll('[data-rrg-mode]').forEach(function (btn) {
      var on = btn.getAttribute('data-rrg-mode') === mode;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    if (mode === 'stock') {
      var input = document.getElementById('rrgSearchInput');
      if (input && !input.value) input.focus();
    }
  }
  desk.querySelectorAll('[data-rrg-mode]').forEach(function (btn) {
    btn.addEventListener('click', function () { setMode(btn.getAttribute('data-rrg-mode')); });
  });
  setMode(desk.getAttribute('data-mode') || 'sector');

  // ── Period chips ───────────────────────────────────────────────────────
  var MONTHS = { '1m': 1, '3m': 3, '6m': 6, '1y': 12 };
  function iso(d) {
    var m = String(d.getMonth() + 1).padStart(2, '0');
    var day = String(d.getDate()).padStart(2, '0');
    return d.getFullYear() + '-' + m + '-' + day;
  }
  function setDate(id, value) {
    var el = document.getElementById(id);
    if (!el) return;
    if (el._flatpickr) el._flatpickr.setDate(value, false);
    el.value = value;
  }
  // Mark the chip whose span matches the dates now in the form (±4 days).
  function markChips(formId) {
    var chips = desk.querySelectorAll('[data-rrg-range][data-form="' + formId + '"]');
    if (!chips.length) return;
    var from = document.getElementById(chips[0].getAttribute('data-from'));
    var to = document.getElementById(chips[0].getAttribute('data-to'));
    var f = from && Date.parse(from.value);
    var t = to && Date.parse(to.value);
    chips.forEach(function (chip) {
      var start = new Date(t);
      start.setMonth(start.getMonth() - MONTHS[chip.getAttribute('data-rrg-range')]);
      var on = Number.isFinite(f) && Number.isFinite(t) && Math.abs(start - f) <= 4 * 864e5;
      chip.classList.toggle('active', on);
      chip.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }
  desk.querySelectorAll('[data-rrg-range]').forEach(function (chip) {
    chip.addEventListener('click', function () {
      var formId = chip.getAttribute('data-form');
      var to = new Date();
      var from = new Date(to);
      from.setMonth(from.getMonth() - MONTHS[chip.getAttribute('data-rrg-range')]);
      setDate(chip.getAttribute('data-from'), iso(from));
      setDate(chip.getAttribute('data-to'), iso(to));
      markChips(formId);
      var form = document.getElementById(formId);
      // The stock desk has nothing to run until a symbol is picked.
      var needsSymbol = formId === 'rrgForm' && !(document.getElementById('rrgSymbolHidden') || {}).value;
      if (form && !needsSymbol) {
        if (form.requestSubmit) form.requestSubmit(); else form.submit();
      }
    });
  });
  ['rrgIndicesForm', 'rrgForm'].forEach(function (id) {
    markChips(id);
    var form = document.getElementById(id);
    if (form) form.addEventListener('change', function () { markChips(id); });
  });

  // ── Index picker: close when clicking elsewhere ────────────────────────
  var picker = document.getElementById('rrgIndicesPicker');
  document.addEventListener('click', function (e) {
    if (picker && picker.open && !picker.contains(e.target)) picker.open = false;
  });

  // ── Rotation board ↔ chart focus ───────────────────────────────────────
  function markFocus(symbol) {
    desk.querySelectorAll('[data-rrg-focus]').forEach(function (el) {
      el.classList.toggle('is-focus', !!symbol && el.getAttribute('data-rrg-focus') === symbol);
    });
  }
  desk.addEventListener('click', function (e) {
    var hit = e.target.closest('[data-rrg-focus], #rrgIndicesChart .rrgx-pt');
    if (!hit || typeof window.rrgIndicesFocus !== 'function') return;
    var symbol = hit.getAttribute('data-rrg-focus') || hit.getAttribute('data-symbol');
    markFocus(window.rrgIndicesFocus(symbol));
  });
  // A recalculation swaps in a fresh board: drop the old focus with it.
  document.addEventListener('submit', function (e) {
    if (e.target && e.target.id === 'rrgIndicesForm' && typeof window.rrgIndicesFocus === 'function') {
      window.rrgIndicesFocus(null);
    }
  }, true);
})();
