// No-flash theme choice for the standalone 500 page (templates/500.html). Loaded as a blocking
// script in <head> so it still runs before paint; a file, because the 500 page is rendered
// without a request, so it has no CSP nonce for an inline script.
(function () {
    var root = document.documentElement, pref = 'auto';
    try { pref = window.localStorage.getItem('aria-theme') || 'auto'; } catch (e) {}
    var dark = pref === 'dark' || (pref !== 'light' && window.matchMedia
        && window.matchMedia('(prefers-color-scheme: dark)').matches);
    root.setAttribute('data-theme', dark ? 'dark' : 'light');
    root.setAttribute('data-bs-theme', dark ? 'dark' : 'light');
})();
