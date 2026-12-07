// Sign-in and register pages (accounts/auth.html). A static file, not inline: the CSP allows no inline script.
// "Show" toggles a password field between hidden and visible text.
// Without JS the button stays hidden and the field works as a normal password input.
document.querySelectorAll('[data-password-toggle]').forEach(function (btn) {
  var input = document.getElementById(btn.getAttribute('data-password-toggle'));
  if (!input) { return; }
  btn.hidden = false;
  btn.addEventListener('click', function () {
    var show = input.type === 'password';
    input.type = show ? 'text' : 'password';
    btn.setAttribute('aria-pressed', show ? 'true' : 'false');
  });
});
