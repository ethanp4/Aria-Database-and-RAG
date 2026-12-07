// Back-office console: confirmation dialogs, bulk selection and the decision toast.
//
// Confirmation (user requirement): a form with data-confirm="<dialog id>" opens that <dialog>
// instead of submitting. Only the dialog's confirm button (name="confirm" value="1",
// form="<form id>") sends the request the server acts on. Without JS the form posts without
// confirm=1 and the server answers with a confirm page, so nothing changes by accident.
// showModal() makes the rest of the page inert (focus stays in the dialog, Tab cycles inside),
// Esc cancels, and focus returns to the button that opened it. Focus starts on Cancel (or on the
// decline reason box), so a stray Enter never confirms an irreversible action. A confirmed form is
// sent once: a second click while the first request is on its way is ignored (the second POST
// would fail the version check and replace the success toast with "someone else changed it").
(function () {
  'use strict';

  var FOCUSABLE = 'button:not([disabled]), [href], input:not([type="hidden"]):not([disabled]), ' +
    'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

  function openDialog(dialog, trigger) {
    if (!dialog || typeof dialog.showModal !== 'function') { return false; }
    dialog._trigger = trigger || document.activeElement;
    // Safari doesn't focus clicked buttons; focus the trigger so the browser's own focus
    // restore on close lands on it as well
    if (dialog._trigger && dialog._trigger.focus) { dialog._trigger.focus(); }
    dialog.querySelectorAll('[data-required]').forEach(function (el) { el.required = true; });
    dialog.showModal();
    var first = dialog.querySelector('textarea') || dialog.querySelector('[data-dialog-cancel]');
    if (first) { first.focus(); }
    return true;
  }

  // true the first time a form is sent with confirm=1; false (and the event cancelled) after that
  function sendOnce(form, event) {
    if (form._ariaSent) { event.preventDefault(); return false; }
    form._ariaSent = true;
    var submitter = event.submitter;
    // disable after the browser has read the form data (a disabled submitter isn't sent)
    window.setTimeout(function () {
      if (submitter) { submitter.disabled = true; submitter.setAttribute('aria-disabled', 'true'); }
    }, 0);
    return true;
  }

  // back/forward cache: a page restored after a submit must be usable again
  window.addEventListener('pageshow', function (event) {
    if (!event.persisted) { return; }
    document.querySelectorAll('form').forEach(function (form) { form._ariaSent = false; });
    document.querySelectorAll('button[name="confirm"][aria-disabled="true"]').forEach(function (b) {
      b.disabled = false;
      b.removeAttribute('aria-disabled');
    });
  });

  document.querySelectorAll('dialog.console-dialog').forEach(function (dialog) {
    dialog.addEventListener('close', function () {
      dialog.querySelectorAll('[data-required]').forEach(function (el) { el.required = false; });
      if (dialog._trigger && document.contains(dialog._trigger)) { dialog._trigger.focus(); }
    });
    dialog.querySelectorAll('[data-dialog-cancel]').forEach(function (button) {
      button.addEventListener('click', function () { dialog.close('cancel'); });
    });
    // keep Tab inside the dialog (showModal already makes the page inert; this also stops
    // focus leaving for the browser chrome)
    dialog.addEventListener('keydown', function (event) {
      if (event.key !== 'Tab') { return; }
      var items = Array.prototype.filter.call(dialog.querySelectorAll(FOCUSABLE), function (el) {
        return el.offsetParent !== null;
      });
      if (!items.length) { return; }
      var first = items[0], last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    });
  });

  // single-refund actions (approve, undo approval, decline, issue refund, bulk undo)
  document.querySelectorAll('form[data-confirm]').forEach(function (form) {
    form.addEventListener('submit', function (event) {
      var submitter = event.submitter;
      if (submitter && submitter.name === 'confirm') { sendOnce(form, event); return; }  // the dialog's confirm button
      var dialog = document.getElementById(form.getAttribute('data-confirm'));
      if (openDialog(dialog, submitter)) { event.preventDefault(); }
    });
  });

  // bulk selection in the refund queue
  var bulkForm = document.querySelector('form[data-confirm-bulk]');
  if (bulkForm) {
    var checks = Array.prototype.slice.call(bulkForm.querySelectorAll('[data-row-check]'));
    var selectAll = bulkForm.querySelector('[data-select-all]');
    var bar = bulkForm.querySelector('[data-bulk-bar]');
    var actionInput = bulkForm.querySelector('[data-bulk-action]');

    var update = function () {
      var n = checks.filter(function (c) { return c.checked; }).length;
      document.querySelectorAll('[data-bulk-count]').forEach(function (el) { el.textContent = n; });
      if (bar) { bar.classList.toggle('is-active', n > 0); }
      bulkForm.querySelectorAll('[data-bulk-open]').forEach(function (b) { b.disabled = n === 0; });
      if (selectAll) {
        selectAll.checked = n > 0 && n === checks.length;
        selectAll.indeterminate = n > 0 && n < checks.length;
      }
      checks.forEach(function (c) { c.closest('tr').classList.toggle('is-selected', c.checked); });
    };
    if (selectAll && checks.length) {
      selectAll.hidden = false;
      selectAll.addEventListener('change', function () {
        checks.forEach(function (c) { c.checked = selectAll.checked; });
        update();
      });
    }
    checks.forEach(function (c) { c.addEventListener('change', update); });

    bulkForm.addEventListener('submit', function (event) {
      var submitter = event.submitter;
      if (submitter && submitter.name === 'confirm') { sendOnce(bulkForm, event); return; }
      var dialogId = submitter && submitter.getAttribute('data-bulk-open');
      var dialog = dialogId && document.getElementById(dialogId);
      if (!dialog) { return; }
      actionInput.value = submitter.value;
      if (openDialog(dialog, submitter)) { event.preventDefault(); }
    });
    update();
  }

  // decision toast: "Done" just dismisses it (without JS it goes back to the queue)
  var toast = document.querySelector('[data-toast]');
  if (toast) {
    var done = toast.querySelector('[data-toast-done]');
    if (done) {
      done.addEventListener('click', function (event) {
        event.preventDefault();
        toast.hidden = true;
      });
    }
  }
})();
