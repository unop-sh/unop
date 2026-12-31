export default async function (root, { api, el }) {
  const runs = await api("/api/runs");
  root.append(el("p", {}, `${runs.length} runs`));
  try { await api("/api/kill-all", {}); } catch (error) { root.append(el("p", {}, error.message)); }
}
