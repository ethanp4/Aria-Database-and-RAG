// UI layer only: disable a form's submit button after the first click so a double click
// sends one request. The server also rejects duplicates (idempotency keys), so this is
// a convenience, not a guarantee. Re-enabled when the page is shown again (back button).
(function () {
  document.querySelectorAll('form[data-once-form]').forEach(function (form) {
    var button = form.querySelector('[data-once-submit]');
    if (!button) { return; }
    form.addEventListener('submit', function (event) {
      if (button.disabled) { event.preventDefault(); return; }
      // let the browser include the button in the submission before disabling it
      window.setTimeout(function () {
        button.disabled = true;
        button.setAttribute('aria-disabled', 'true');
      }, 0);
    });
    window.addEventListener('pageshow', function () {
      button.disabled = false;
      button.removeAttribute('aria-disabled');
    });
  });
})();
