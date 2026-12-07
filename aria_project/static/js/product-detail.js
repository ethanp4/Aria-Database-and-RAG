// Product page (products/product_details.html). A static file, not inline: the CSP allows no inline script.
// Ask Aria's "Size guide" link (product URL + #size-guide) opens the guide
(function () {
  var guide = document.getElementById('size-guide');
  if (guide && window.location.hash === '#size-guide') { guide.open = true; }
}());
// −/+ buttons for the quantity field; without JS the number input works alone.
document.querySelectorAll('[data-stepper]').forEach(function (stepper) {
  var input = stepper.querySelector('input');
  if (!input) { return; }
  var min = parseInt(input.min || '1', 10), max = parseInt(input.max || '99', 10);
  stepper.querySelectorAll('[data-step]').forEach(function (btn) {
    btn.hidden = false;
    btn.addEventListener('click', function () {
      var value = parseInt(input.value || String(min), 10) + parseInt(btn.getAttribute('data-step'), 10);
      input.value = Math.min(max, Math.max(min, isNaN(value) ? min : value));
    });
  });
});
