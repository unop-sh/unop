// A classic script inside each page, so that the page also works as a file.
document.getElementById("theme").addEventListener("click", () => {
  const root = document.documentElement, dark = root.dataset.theme ? root.dataset.theme === "dark" : !matchMedia("(prefers-color-scheme: light)").matches;
  root.dataset.theme = dark ? "light" : "dark";
  try { localStorage.setItem("unop-theme", root.dataset.theme); } catch { /* this page only */ }
});
const box = document.getElementById("filter");
if (box) {
  const rows = [...document.querySelectorAll("tbody tr")], count = document.getElementById("count");
  box.addEventListener("input", () => {
    const words = box.value.toLowerCase().split(/\s+/).filter(Boolean);
    for (const row of rows) row.hidden = !words.every(word => row.dataset.text.includes(word));
    count.textContent = `${rows.filter(row => !row.hidden).length} of ${rows.length} workflows`;
  });
}
