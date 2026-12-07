// Checkout page (cart/checkout.html). A static file, not inline: the CSP allows no inline script.
// UI layer only: the server also rejects a second order for the same checkout token
(function () {
    var form = document.getElementById('checkout-form');
    var button = form.querySelector('[data-place-order]');
    var label = button.querySelector('[data-place-order-label]');
    var status = form.querySelector('[data-place-order-status]');
    var idle = label.textContent;
    form.addEventListener('submit', function (event) {
        if (event.submitter === button) {
            button.disabled = true;
            button.classList.add('is-processing');
            label.textContent = 'Processing payment…';
            status.textContent = 'Processing payment. Please keep this page open.';
        }
    });
    window.addEventListener('pageshow', function () {
        button.disabled = false;
        button.classList.remove('is-processing');
        label.textContent = idle;
        status.textContent = '';
    });

    // leave-checkout dialog: ask before dropping edited shipping/payment details
    var dialog = document.getElementById('leave-checkout');
    var dirty = false;
    var opener = null;
    form.addEventListener('input', function () { dirty = true; });
    form.addEventListener('change', function () { dirty = true; });
    document.querySelectorAll('[data-leave-checkout]').forEach(function (link) {
        link.addEventListener('click', function (event) {
            if (!dirty || !dialog || typeof dialog.showModal !== 'function') { return; }
            event.preventDefault();
            opener = link;  // the link actually used (there can be more than one)
            dialog.showModal();
        });
    });
    if (dialog) {
        dialog.querySelector('[data-dialog-close]').addEventListener('click', function () { dialog.close(); });
        // Esc closes (native); focus goes back to the link that opened it
        dialog.addEventListener('close', function () {
            if (opener && document.contains(opener)) { opener.focus(); }
            opener = null;
        });
    }
})();
