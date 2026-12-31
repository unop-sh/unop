// A classic script in <head>: it sets the saved theme before the first paint.
(() => {
  try {
    const saved = localStorage.getItem("unop-theme");
    if (saved === "dark" || saved === "light") document.documentElement.dataset.theme = saved;
  } catch { /* no storage: the page follows the system */ }
})();
