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
  // the explicit choice made on this page; kept here because a blocked localStorage (privacy
  // mode, storage disabled) would read back as "auto" and let the OS setting override it
  var chosen = null;

  // auto follows the OS setting live; attached first, before anything that touches storage (C-M8)
  function onSystemChange() { if (current() === 'auto') { T.apply('auto'); } }
  if (T.media) {
    if (T.media.addEventListener) { T.media.addEventListener('change', onSystemChange); }
    else if (T.media.addListener) { T.media.addListener(onSystemChange); }
  }

  function current() { return chosen || T.read(); }

  function save(pref) {
    chosen = pref;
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
    sync(current());
    document.querySelectorAll('[data-theme-choice]').forEach(function (btn) {
      btn.addEventListener('click', function () { choose(btn.getAttribute('data-theme-choice')); });
    });
  });

  // another tab changed the preference
  window.addEventListener('storage', function (event) {
    if (event.key === T.key || event.key === null) {
      chosen = null;  // storage works and holds the latest choice from any tab
      var pref = T.read();
      T.apply(pref);
      sync(pref);
    }
  });
})();
