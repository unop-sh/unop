// Places of the cards, and the path of a run. No access to the page, thus a test can call it.
const GAP_X = 56, GAP_Y = 24, LANE = 40;

/** Edges without those that go back: a loop must not move a card without end. */
function forward(ids, edges) {
  const next = new Map(ids.map(id => [id, []])), state = new Map(), kept = [];
  for (const [from, to] of edges) next.get(from)?.push(to);
  const visit = id => {
    state.set(id, 1);
    for (const to of next.get(id) ?? []) {
      if (state.get(to) === 1) continue;
      kept.push([id, to]);
      if (!state.has(to)) visit(to);
    }
    state.set(id, 2);
  };
  for (const id of ids) if (!state.has(id)) visit(id);
  return kept;
}

/** Columns from left to right by the longest path. Agent calls are below their step. Hooks and unused parts are in a lane at the bottom. */
export function place(nodes, edges, links, size) {
  const used = new Set(edges.flat()), flow = nodes.filter(node => used.has(node.id)), ids = flow.map(node => node.id), kept = forward(ids, edges);
  const column = new Map(ids.map(id => [id, 0]));
  for (let count = 0, moved = true; moved && count <= ids.length; count++) {
    moved = false;
    for (const [from, to] of kept) if (column.get(to) < column.get(from) + 1) { column.set(to, column.get(from) + 1); moved = true; }
  }
  const agents = new Map();
  for (const node of nodes) if (node.kind === "agent") agents.set(node.step, [...(agents.get(node.step) ?? []), node.id]);
  const columns = [], boxes = new Map(), below = [];
  for (const id of ids) (columns[column.get(id)] ??= []).push([id, ...(agents.get(id) ?? [])]);
  const heights = columns.map(blocks => blocks.flat().reduce((sum, id) => sum + size(id).height + GAP_Y, -GAP_Y)), tallest = Math.max(0, ...heights);
  let x = 0;
  columns.forEach((blocks, index) => {
    let y = (tallest - heights[index]) / 2, width = 0;
    for (const id of blocks.flat()) {
      const box = { x, y, ...size(id), column: index };
      boxes.set(id, box);
      y += box.height + GAP_Y;
      width = Math.max(width, box.width);
    }
    below.push(y - GAP_Y);
    x += width + GAP_X;
  });
  let width = Math.max(0, x - GAP_X), height = tallest, free = 0;
  const long = kept.filter(([from, to]) => column.get(to) - column.get(from) > 1).length, lane = tallest + (tallest ? LANE + long * 8 : 0);
  for (const node of nodes) {
    if (boxes.has(node.id) || node.kind === "end" && used.size) continue;
    const want = boxes.get(links.find(([from]) => from === node.id)?.[1])?.x ?? 0, box = { x: Math.max(free, want), y: lane, ...size(node.id), column: -1 };
    boxes.set(node.id, box);
    free = box.x + box.width + GAP_Y;
    width = Math.max(width, box.x + box.width);
    height = Math.max(height, lane + box.height);
  }
  return { boxes, below, width: Math.max(1, width), height: Math.max(1, height, long ? tallest + 16 + long * 8 : 0), lanes: new Map() };
}

export function edges_path(places, from, to, link = false) {
  const a = places.boxes.get(from), b = places.boxes.get(to);
  if (!a || !b) return "";
  if (link) {  // a hook goes up to its step, a step goes down to its agent call
    const up = a.y > b.y, x1 = a.x + a.width / 2, x2 = b.x + b.width / 2, y1 = up ? a.y : a.y + a.height, y2 = up ? b.y + b.height : b.y, middle = (y1 + y2) / 2;
    return `M${x1} ${y1}C${x1} ${middle} ${x2} ${middle} ${x2} ${y2}`;
  }
  const x1 = a.x + a.width, y1 = a.y + a.height / 2, x2 = b.x, y2 = b.y + b.height / 2, bend = GAP_X / 2;
  if (b.column === a.column + 1) return `M${x1} ${y1}C${x1 + bend} ${y1} ${x2 - bend} ${y2} ${x2} ${y2}`;
  const [low, high] = [Math.min(a.column, b.column), Math.max(a.column, b.column)];  // go below the cards between the two
  const lane = Math.max(...places.below.slice(low, high + 1)) + 16 + places.lanes.size * 8;
  places.lanes.set(`${from}>${to}`, lane);
  return `M${x1} ${y1}C${x1 + bend} ${y1} ${x1} ${lane} ${x1 + bend} ${lane}L${x2 - bend} ${lane}C${x2} ${lane} ${x2 - bend} ${y2} ${x2} ${y2}`;
}

/** The parts of the graph that a dry run used, in their order, and the edges between them: [from, to, part that the edge leads to]. */
export function taken(graph, run) {
  const flows = graph.nodes.filter(node => node.kind === "subflow").map(node => node.name), order = [], known = new Map();
  for (const item of run.steps) {
    const flow = flows.find(name => item.step.startsWith(`${name}/`) && !graph.nodes.some(node => node.id === `step:${item.step}`));
    const id = flow ? `flow:${flow}` : `step:${item.step}`;
    if (!known.has(id)) { known.set(id, order.length); order.push({ id, steps: [] }); }
    order[known.get(id)].steps.push(item);
  }
  if (run.state === "SUCCEEDED") known.set("end", order.length);
  const direct = [];
  for (const [from, to] of graph.edges) {
    if (to.startsWith("route:")) { for (const [middle, next] of graph.edges) if (middle === to) direct.push([from, next, to]); } else if (!from.startsWith("route:")) direct.push([from, to, null]);
  }
  const failed = id => order[known.get(id)]?.steps.at(-1).state?.startsWith("FAILED");  // a parallel branch that was not first
  const ran = direct.filter(([from, to]) => known.has(from) && known.has(to) && !failed(from) && known.get(from) < known.get(to));
  const reaches = (from, to) => {  // a longer way: the short edge was not used
    const seen = new Set(), next = ran.filter(edge => edge[0] === from && edge[1] !== to).map(edge => edge[1]);
    while (next.length) {
      const id = next.pop();
      if (id === to) return true;
      if (!seen.has(id)) { seen.add(id); next.push(...ran.filter(edge => edge[0] === id).map(edge => edge[1])); }
    }
    return false;
  };
  return { order, edges: ran.filter(([from, to]) => !reaches(from, to)).flatMap(([from, to, route]) => route ? [[from, route, to], [route, to, to]] : [[from, to, to]]) };
}
