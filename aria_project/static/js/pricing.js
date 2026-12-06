// Set price page: live margin preview while typing (the server checks everything again).
(function () {
  'use strict';
  var input = document.querySelector('input[data-cost]');
  var out = document.getElementById('price-margin');
  if (!input || !out) { return; }
  var cost = parseFloat(input.getAttribute('data-cost'));
  var floor = parseFloat(input.getAttribute('data-floor'));
  var current = parseFloat(input.getAttribute('data-current-margin'));
  if (!(cost > 0)) { return; }
  function update() {
    var price = parseFloat(input.value);
    if (!(price > 0)) { out.textContent = 'Enter a price above 0 to see the margin.'; return; }
    var margin = (price - cost) / price * 100;
    var text = 'New margin ' + margin.toFixed(0) + '%';
    if (!isNaN(current)) {
      var diff = margin - current;
      text += ' · ' + (diff >= 0 ? 'up ' : 'down ') + Math.abs(diff).toFixed(0) + ' pts vs now';
    }
    if (margin < floor) { text += ' · below the ' + floor + '% floor'; }
    out.textContent = text + '.';
    out.classList.toggle('is-below', margin < floor);
  }
  input.addEventListener('input', update);
  update();
})();
