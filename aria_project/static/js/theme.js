/*
 * Colour theme menu (Auto / Light / Dark) in the top nav.
 * base.html's inline <head> script defines window.AriaTheme and applies the stored
 * preference before first paint; this file wires the menu, keeps "auto" in step with
 * the OS setting, and syncs other open tabs.
 */
(function () {
  'use strict';
  var T = window.AriaTheme;
  if (!T) { return; }
  var LABELS = { auto: 'Auto (match device)', light: 'Light', dark: 'Dark' };

  function save(pref) {
    try { window.localStorage.setItem(T.key, pref); } catch (e) { /* storage blocked: the choice lasts for this page only */ }
  }

  function sync(pref) {
    var trigger = document.querySelector('[data-theme-trigger]');
    if (trigger) { trigger.setAttribute('aria-label', 'Colour theme: ' + LABELS[pref]); }
    document.querySelectorAll('[data-theme-choice]').forEach(function (btn) {
      btn.setAttribute('aria-pressed', btn.getAttribute('data-theme-choice') === pref ? 'true' : 'false');
    });
  }

  function announce(pref) {
    var status = document.querySelector('[data-theme-status]');
    if (status) { status.textContent = 'Colour theme set to ' + LABELS[pref]; }
  }

  function choose(pref) {
    if (!LABELS[pref]) { return; }
    save(pref);
    T.apply(pref);
    sync(pref);
    announce(pref);
    // the menu closes on choose: return focus to its trigger so keyboard users stay in place
    var trigger = document.querySelector('[data-theme-trigger]');
    if (trigger) { trigger.focus(); }
  }

  document.addEventListener('DOMContentLoaded', function () {
    sync(T.read());
    document.querySelectorAll('[data-theme-choice]').forEach(function (btn) {
      btn.addEventListener('click', function () { choose(btn.getAttribute('data-theme-choice')); });
    });
  });

  // auto follows the OS setting live
  if (T.media) {
    var onChange = function () { if (T.read() === 'auto') { T.apply('auto'); } };
    if (T.media.addEventListener) { T.media.addEventListener('change', onChange); }
    else if (T.media.addListener) { T.media.addListener(onChange); }
  }

  // another tab changed the preference
  window.addEventListener('storage', function (event) {
    if (event.key === T.key || event.key === null) {
      var pref = T.read();
      T.apply(pref);
      sync(pref);
    }
  });
})();
