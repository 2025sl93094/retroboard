/* RetroBoard — dark/light mode toggle */
(function () {
  const KEY = 'retroboard_theme';

  function apply(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    // Update any toggle buttons already in the DOM
    document.querySelectorAll('.theme-toggle').forEach(function (btn) {
      btn.textContent = theme === 'dark' ? '☀️' : '🌙';
      btn.setAttribute('title', theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode');
      btn.setAttribute('aria-label', btn.getAttribute('title'));
    });
  }

  function toggle() {
    var current = document.documentElement.getAttribute('data-theme') || 'light';
    var next = current === 'dark' ? 'light' : 'dark';
    localStorage.setItem(KEY, next);
    apply(next);
  }

  // Apply saved preference immediately — before first paint to avoid flash
  var saved = localStorage.getItem(KEY) ||
    (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
  apply(saved);

  // Expose globally — buttons call themeToggle() via onclick
  window.themeToggle = toggle;

  // Re-run apply after DOM is ready so button icons are set correctly
  // (apply() above may run before buttons exist in the DOM)
  document.addEventListener('DOMContentLoaded', function () {
    apply(document.documentElement.getAttribute('data-theme') || 'light');
  });
})();
