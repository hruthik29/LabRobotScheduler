const data = await fetch("data.json").then((r) => r.json());
const $ = (id) => document.getElementById(id);
const NS = "http://www.w3.org/2000/svg";
const A = data.actions;

const PLACE = {
  thaw: "Thaw station", liquid_handler: "Liquid handler", centrifuge: "Centrifuge",
  counter: "Cell counter", shelf: "Hand-off shelf", incubator: "Incubator", fill: "Fill station",
  store: "Store", out: "Out", A: "Arm A", B: "Arm B",
};
const SOLVERS = [
  ["cpsat", "CP-SAT"], ["greedy", "Greedy"], ["sequential", "One at a time"],
];
const PROCESS = { "car-t": "CAR-T", expansion: "expansion" };

const clock = (s) => {
  const m = Math.round(s / 60);
  return `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")}`;
};
const secs = (s) => (s < 120 ? `${s} s` : `${Math.round(s / 60)} min`);
const move = (a) => `${PLACE[a.from]} → ${PLACE[a.at]}`;
const batchName = (b) => `${data.batches[b].name} (${PROCESS[data.batches[b].process]})`;

function svg(tag, attrs = {}, parent) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}
function html(tag, attrs = {}, text, parent) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (text != null) e.textContent = text;
  if (parent) parent.appendChild(e);
  return e;
}

// ---------------------------------------------------------------- tooltip

const tip = $("tip");
function showTip(x, y, lines) {
  tip.replaceChildren();
  html("b", {}, lines[0], tip);
  for (const l of lines.slice(1)) html("span", { style: "display:block" }, l, tip);
  tip.hidden = false;
  const r = tip.getBoundingClientRect();
  let left = x + 14, top = y + 14;
  if (left + r.width > innerWidth - 8) left = x - r.width - 14;
  if (top + r.height > innerHeight - 8) top = y - r.height - 14;
  tip.style.left = `${Math.max(8, left)}px`;
  tip.style.top = `${Math.max(8, top)}px`;
}
const hideTip = () => { tip.hidden = true; };

// ---------------------------------------------------------------- the Gantt chart

const W = 980, L = 122, R = 18, TOP = 22, AXIS = 26;
const ROWS = [];
{
  let y = TOP;
  for (const arm of data.arms) {
    ROWS.push({ key: arm, name: PLACE[arm], lanes: 1, lh: 20, y });
    y += 26;
  }
  y += 10;
  for (const p of data.places) {
    const lanes = data.capacity[p];
    const lh = lanes > 1 ? 12 : 20;
    ROWS.push({ key: p, name: PLACE[p], lanes, lh, y });
    y += lanes * lh + 6;
  }
  ROWS.bottom = y;
}
const ROW = Object.fromEntries(ROWS.map((r) => [r.key, r]));

/** Bars for moves and steps, and washes for batches waiting inside an instrument. */
function layout(rows, jam) {
  const stays = [];
  for (const st of data.stays) {
    const into = st.enter >= 0 ? rows[st.enter] : null;
    const away = st.leave >= 0 ? rows[st.leave] : null;
    if (!into || !ROW[st.at]) continue;
    const e = away ? away[0] : jam;
    if (e == null) continue;
    stays.push({ kind: "stay", batch: st.batch, row: st.at, s: into[1], e });
  }
  stays.sort((a, b) => a.s - b.s || a.e - b.e);
  const ends = {};
  for (const st of stays) {
    const free = (ends[st.row] ??= Array(ROW[st.row].lanes).fill(-Infinity));
    let k = free.findIndex((e) => e <= st.s);
    if (k < 0) k = free.indexOf(Math.min(...free));
    free[k] = st.e;
    st.lane = k;
  }
  const bars = [];
  A.forEach((a, i) => {
    const r = rows[i];
    if (!r) return;
    if (a.kind === "move") {
      bars.push({ kind: "move", i, batch: a.batch, row: data.arms[r[2]], lane: 0, s: r[0], e: r[1] });
    } else {
      const st = stays.find((x) => x.batch === a.batch && x.row === a.at && x.s <= r[0] && r[1] <= x.e);
      bars.push({ kind: "step", i, batch: a.batch, row: a.at, lane: st ? st.lane : 0, s: r[0], e: r[1] });
    }
  });
  return { bars, stays };
}

function niceStep(T) {
  for (const m of [15, 30, 60, 120]) if (T / (m * 60) <= 12) return m * 60;
  return 240 * 60;
}

/**
 * Draws one plan. opts: rows, T (seconds on the axis), down [[s,e]] on downRow, now (the
 * breakdown time), done (set of indices already finished), late (broken windows), jam.
 */
function gantt(fig, opts) {
  const { rows, T } = opts;
  const x = (t) => L + (t / T) * (W - L - R);
  const H = ROWS.bottom + AXIS;
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "gantt", role: "img" });
  root.setAttribute("aria-label", opts.label);
  const step = niceStep(T);
  for (let t = 0; t <= T + 1; t += step) {
    svg("line", { x1: x(t), x2: x(t), y1: TOP - 6, y2: ROWS.bottom, class: "grid" }, root);
    const lab = svg("text", { x: x(t), y: ROWS.bottom + 17, "text-anchor": "middle" }, root);
    lab.textContent = clock(t);
  }
  for (const r of ROWS) {
    const name = svg("text", { x: 0, y: r.y + (r.lanes * r.lh) / 2 + 4, class: "rowname" }, root);
    name.textContent = r.name;
    svg("line", { x1: L, x2: W - R, y1: r.y + r.lanes * r.lh + 2, y2: r.y + r.lanes * r.lh + 2, class: "grid" }, root);
  }
  svg("line", { x1: L, x2: L, y1: TOP - 6, y2: ROWS.bottom, class: "axis" }, root);

  if (opts.down) {
    const r = ROW[opts.downRow];
    for (const [s, e] of opts.down) {
      svg("rect", { x: x(s), y: r.y - 2, width: x(e) - x(s), height: r.lanes * r.lh + 2, class: "downband" }, root);
      const t = svg("text", { x: x(s) + 4, y: r.y - 5, class: "val" }, root);
      t.textContent = `down ${Math.round((e - s) / 60)} min`;
    }
  }

  const { bars, stays } = layout(rows, opts.jam);
  const laneY = (row, lane) => ROW[row].y + lane * ROW[row].lh;
  for (const st of stays) {
    const r = ROW[st.row];
    svg("rect", {
      x: x(st.s), y: laneY(st.row, st.lane), width: Math.max(0, x(st.e) - x(st.s)), height: r.lh - 2,
      fill: `var(--s${st.batch + 1})`, class: "wait",
    }, root);
  }
  const done = opts.done || new Set();
  for (const b of bars) {
    const r = ROW[b.row];
    const w = Math.max(1.5, x(b.e) - x(b.s));
    b.el = svg("rect", {
      x: x(b.s), y: laneY(b.row, b.lane), width: w, height: r.lh - 2, rx: Math.min(3, w / 2),
      fill: `var(--s${b.batch + 1})`, class: `bar${done.has(b.i) ? " done" : ""}`,
    }, root);
    if (b.kind === "step" && w >= 22 && r.lh >= 12) {
      const t = svg("text", {
        x: x(b.s) + w / 2, y: laneY(b.row, b.lane) + r.lh / 2 + 2.5, "text-anchor": "middle",
        class: `inbar on${b.batch + 1}${done.has(b.i) ? " done" : ""}`,
      }, root);
      t.textContent = String(b.batch + 1);
    }
  }
  for (const w of opts.late || []) {
    const b = bars.find((z) => z.i === w.after);
    if (!b) continue;
    const cx = x(b.s), cy = laneY(b.row, b.lane) - 1;
    svg("path", { d: `M${cx - 5} ${cy - 7} L${cx + 5} ${cy - 7} L${cx} ${cy} Z`, class: "latemark" }, root);
  }
  if (opts.now != null) {
    svg("line", { x1: x(opts.now), x2: x(opts.now), y1: 6, y2: ROWS.bottom, class: "now" }, root);
    const t = svg("text", { x: x(opts.now) + 5, y: 12, class: "val" }, root);
    t.textContent = `breaks at ${clock(opts.now)}`;
  }
  if (opts.jam != null) {
    svg("line", { x1: x(opts.jam), x2: x(opts.jam), y1: 6, y2: ROWS.bottom, class: "jamline" }, root);
    const t = svg("text", { x: x(opts.jam) + 5, y: 12, class: "val" }, root);
    t.textContent = `jammed at ${clock(opts.jam)}`;
  }

  const lateBy = new Map((opts.late || []).map((w) => [w.after, w]));
  const describe = (h) => {
    if (h.kind === "stay") {
      return [`${secs(h.e - h.s)} inside`, `${batchName(h.batch)} in the ${PLACE[h.row].toLowerCase()}`, `${clock(h.s)} to ${clock(h.e)}`];
    }
    const a = A[h.i];
    const lines = h.kind === "move"
      ? [`${secs(h.e - h.s)} move`, `${move(a)}, ${PLACE[h.row]}`, `${batchName(h.batch)}, from ${clock(h.s)}`]
      : [`${secs(h.e - h.s)} ${a.what}`, `${batchName(h.batch)} in the ${PLACE[a.at].toLowerCase()}`, `${clock(h.s)} to ${clock(h.e)}`];
    if (h.kind === "move" && h.e - h.s > 120) lines.push("The arm held the batch, waiting for room");
    const w = lateBy.get(h.i);
    if (w) lines.push(`⚠ started ${secs(w.took - w.limit)} past its ${secs(w.limit)} window`);
    if (done.has(h.i)) lines.push("Already done when it broke");
    return lines;
  };
  let hot = null;
  const light = (h) => {
    if (hot && hot.el) hot.el.classList.remove("hot");
    hot = h;
    if (h && h.el) h.el.classList.add("hot");
  };
  root.addEventListener("pointermove", (ev) => {
    const p = new DOMPoint(ev.clientX, ev.clientY).matrixTransform(root.getScreenCTM().inverse());
    const t = ((p.x - L) / (W - L - R)) * T;
    const row = ROWS.find((r) => p.y >= r.y - 3 && p.y <= r.y + r.lanes * r.lh + 3);
    let h = null;
    if (row && p.x >= L) {
      const lane = Math.max(0, Math.min(row.lanes - 1, Math.floor((p.y - row.y) / row.lh)));
      const near = bars
        .filter((b) => b.row === row.key && b.lane === lane)
        .map((b) => [b, Math.max(0, x(b.s) - p.x, p.x - x(b.e))])
        .sort((a, b) => a[1] - b[1])[0];
      if (near && near[1] <= 8) h = near[0];
      else h = stays.find((s) => s.row === row.key && s.lane === lane && s.s <= t && t <= s.e) || null;
    }
    light(h);
    if (h) showTip(ev.clientX, ev.clientY, describe(h));
    else hideTip();
  });
  root.addEventListener("pointerleave", () => { light(null); hideTip(); });

  if (opts.keys) {
    root.setAttribute("tabindex", "0");
    const order = [...bars].sort((a, b) => a.s - b.s || a.i - b.i);
    let k = -1;
    root.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") { light(null); hideTip(); return; }
      if (ev.key !== "ArrowRight" && ev.key !== "ArrowLeft") return;
      ev.preventDefault();
      k = Math.max(0, Math.min(order.length - 1, k + (ev.key === "ArrowRight" ? 1 : -1)));
      const b = order[k];
      light(b);
      const r = b.el.getBoundingClientRect();
      showTip(r.right, r.bottom, describe(b));
    });
    root.addEventListener("blur", () => { light(null); hideTip(); });
  }
  fig.replaceChildren(root);
}

// ---------------------------------------------------------------- plan a run

function stat(parent, value, label, cls) {
  const d = html("div", { class: "stat" }, null, parent);
  html("b", cls ? { class: cls } : {}, value, d);
  html("span", {}, label, d);
}

// Small bar charts are drawn at the width they get, so their text stays readable on a phone.
const widthOf = (fig) => Math.max(300, Math.round(fig.getBoundingClientRect().width - 22));

function finishChart(sel) {
  const rowH = 32, barH = 20, top = 6, Wf = widthOf($("finish")), L = 104;
  const max = Math.max(...SOLVERS.map(([k]) => data.plans[k].finish));
  const x = (t) => L + (t / max) * (Wf - L - 50);
  const root = svg("svg", { viewBox: `0 0 ${Wf} ${top + rowH * SOLVERS.length}`, role: "img" });
  root.setAttribute("aria-label", SOLVERS.map(([k, n]) => `${n} finishes at ${clock(data.plans[k].finish)}`).join(", "));
  SOLVERS.forEach(([k, name], i) => {
    const y = top + i * rowH;
    const f = data.plans[k].finish;
    const t = svg("text", { x: 0, y: y + barH / 2 + 4, class: "rowname" }, root);
    t.textContent = name;
    const x1 = x(f), r = 4;
    svg("path", {
      d: `M${L} ${y} H${x1 - r} Q${x1} ${y} ${x1} ${y + r} V${y + barH - r} Q${x1} ${y + barH} ${x1 - r} ${y + barH} H${L} Z`,
      fill: k === sel ? "var(--accent)" : "var(--down)",
    }, root);
    const v = svg("text", { x: x1 + 8, y: y + barH / 2 + 4, class: "val" }, root);
    v.textContent = clock(f);
  });
  svg("line", { x1: L, x2: L, y1: 0, y2: top + rowH * SOLVERS.length - (rowH - barH), class: "axis" }, root);
  $("finish").replaceChildren(root);
}

function planTable(plan) {
  const t = $("plantable");
  t.replaceChildren();
  const head = html("tr", {}, null, html("thead", {}, null, t));
  for (const c of ["Start", "End", "Batch", "What", "Who"]) html("th", {}, c, head);
  const body = html("tbody", {}, null, t);
  const order = A.map((a, i) => i).sort((i, j) => plan.rows[i][0] - plan.rows[j][0] || i - j);
  for (const i of order) {
    const a = A[i], r = plan.rows[i];
    const tr = html("tr", {}, null, body);
    html("td", {}, clock(r[0]), tr);
    html("td", {}, clock(r[1]), tr);
    html("td", {}, data.batches[a.batch].name, tr);
    html("td", {}, a.kind === "move" ? move(a) : a.what, tr);
    html("td", {}, a.kind === "move" ? PLACE[data.arms[r[2]]] : PLACE[a.at], tr);
  }
}

let solver = "cpsat";
function showPlan() {
  const p = data.plans[solver];
  for (const b of $("solvers").children) b.setAttribute("aria-pressed", String(b.dataset.k === solver));
  finishChart(solver);
  const s = $("planstats");
  s.replaceChildren();
  stat(s, clock(p.finish), "to finish all six batches");
  stat(s, `${data.windows - p.broken} of ${data.windows}`, "timing windows kept");
  stat(s, "0", "rules broken, by the validator");
  $("plannote").textContent = p.note;
  const T = Math.ceil(p.finish / 1800) * 1800;
  gantt($("planchart"), {
    rows: p.rows, T, keys: true,
    label: `Gantt chart of the ${solver} plan. Use the arrow keys to step through moves and steps.`,
  });
  planTable(p);
}
for (const [k, name] of SOLVERS) {
  const b = html("button", { type: "button", "data-k": k }, name, $("solvers"));
  b.addEventListener("click", () => { solver = k; showPlan(); });
}
{
  const lg = $("legend");
  data.batches.forEach((b, i) => {
    const s = html("span", {}, null, lg);
    html("i", { style: `background:var(--s${i + 1})` }, null, s);
    s.append(`${b.name} ${PROCESS[b.process]}`);
  });
}
showPlan();
addEventListener("resize", () => finishChart(solver));

// ---------------------------------------------------------------- break something

const RES = [...new Set(data.cases.map((c) => c.resource))];
const TIMES = [...new Set(data.cases.map((c) => c.at))];
const late = (x) => 600 * x.broken + x.over;
const score = (c) => late(c.push) - late(c.replan);
let pick = data.cases.filter((c) => !c.push.deadlock).sort((a, b) => score(b) - score(a))[0];
let res = pick.resource, at = pick.at;

function lateList(ul, side) {
  ul.replaceChildren();
  const ws = [...side.windows].sort((a, b) => b.took - b.limit - (a.took - a.limit));
  for (const w of ws.slice(0, 5)) {
    const li = html("li", {}, null, ul);
    html("span", { class: "icon", "aria-hidden": "true" }, "⚠", li);
    html("span", {}, `${w.batch}: ${w.what} took ${secs(w.took)}, limit ${secs(w.limit)}`, li);
  }
  if (ws.length > 5) html("li", { class: "more" }, `and ${ws.length - 5} more`, ul);
  if (!ws.length) {
    const li = html("li", {}, null, ul);
    html("span", { class: "okicon", "aria-hidden": "true" }, "✓", li);
    html("span", {}, "Every timing window kept", li);
  }
}

function showCase() {
  const c = data.cases.find((z) => z.resource === res && z.at === at);
  for (const b of $("resources").children) b.setAttribute("aria-pressed", String(b.dataset.k === res));
  for (const b of $("times").children) b.setAttribute("aria-pressed", String(Number(b.dataset.k) === at));
  const done = new Set(c.done);
  const T = Math.ceil(Math.max(c.replan.finish, c.push.finish || c.push.jam || 0, data.plans.cpsat.finish) / 1800) * 1800;
  const common = { T, down: c.down, downRow: res, now: at, done };

  const ps = $("pushstats");
  ps.replaceChildren();
  if (c.push.deadlock) {
    stat(ps, `${clock(c.push.jam)}`, "jammed: every arm waits on another", "bad");
    stat(ps, `${c.push.stuck.length}`, "batches stuck mid-process", "bad");
    $("pushlate").replaceChildren();
    const li = html("li", {}, null, $("pushlate"));
    html("span", { class: "icon", "aria-hidden": "true" }, "⚠", li);
    html("span", {}, "An arm holds a batch for an instrument that is full, and the batch inside needs an arm that is waiting too. Someone has to step in.", li);
  } else {
    stat(ps, clock(c.push.finish), "to finish");
    stat(ps, String(c.push.broken), `timing windows broken, ${Math.round(c.push.over / 60)} min over in all`, c.push.broken ? "bad" : "ok");
    lateList($("pushlate"), c.push);
  }
  gantt($("pushchart"), {
    ...common, rows: c.push.rows, late: c.push.windows || [], jam: c.push.deadlock ? c.push.jam : null,
    label: c.push.deadlock ? "The old plan, pushed later, jams" : `The old plan pushed later finishes at ${clock(c.push.finish)}`,
  });

  const rs = $("replanstats");
  rs.replaceChildren();
  stat(rs, clock(c.replan.finish), "to finish");
  stat(rs, String(c.replan.broken), `timing windows broken, ${Math.round(c.replan.over / 60)} min over in all`, c.replan.broken ? "bad" : "ok");
  stat(rs, c.replan.seconds < 0.1 ? "<0.1 s" : `${c.replan.seconds} s`, c.replan.status === "optimal" ? "to solve, proven best" : "to solve, best found");
  lateList($("replanlate"), c.replan);
  gantt($("replanchart"), {
    ...common, rows: c.replan.rows, late: c.replan.windows,
    label: `The replanned run finishes at ${clock(c.replan.finish)}`,
  });
}
for (const r of RES) {
  const b = html("button", { type: "button", "data-k": r }, `${PLACE[r]} breaks`, $("resources"));
  b.addEventListener("click", () => { res = r; showCase(); });
}
for (const t of TIMES) {
  const b = html("button", { type: "button", "data-k": String(t) }, `at ${clock(t)}`, $("times"));
  b.addEventListener("click", () => { at = t; showCase(); });
}
showCase();

// ---------------------------------------------------------------- results

function hbars(fig, rows) {
  const rowH = 32, barH = 20, top = 4, left = 150, Wf = widthOf(fig);
  const max = Math.max(...rows.map((r) => r.value), 1);
  const x = (v) => left + (v / max) * (Wf - left - 66);
  const root = svg("svg", { viewBox: `0 0 ${Wf} ${top + rowH * rows.length}`, role: "img" });
  root.setAttribute("aria-label", rows.map((r) => `${r.name}: ${r.label}`).join(", "));
  rows.forEach((r, i) => {
    const y = top + i * rowH;
    const t = svg("text", { x: 0, y: y + barH / 2 + 4, class: "rowname" }, root);
    t.textContent = r.name;
    const x1 = Math.max(left + 1, x(r.value)), rad = Math.min(4, x1 - left);
    svg("path", {
      d: `M${left} ${y} H${x1 - rad} Q${x1} ${y} ${x1} ${y + rad} V${y + barH - rad} Q${x1} ${y + barH} ${x1 - rad} ${y + barH} H${left} Z`,
      fill: r.hi ? "var(--accent)" : "var(--down)",
    }, root);
    const v = svg("text", { x: x1 + 8, y: y + barH / 2 + 4, class: "val" }, root);
    v.textContent = r.label;
  });
  svg("line", { x1: left, x2: left, y1: 0, y2: top + rowH * rows.length - (rowH - barH), class: "axis" }, root);
  fig.replaceChildren(root);
}

function results() {
  const s = data.summary;
  const out = $("results");
  if (!s) return;
  const runs = s.planning.reduce((n, r) => n + r.scenarios, 0);
  const b = s.breakdowns, late = s.late_steps, x = s.crosscheck;

  html("h3", {}, `Planning ${runs} runs of 4 to 12 batches`, out);
  html("p", {}, "Half the runs arrive together, half every 20 minutes; half use one process, half two. CP-SAT gets 30 seconds per run and starts from the greedy plan. Every plan from every solver passed the validator.", out);
  const wrap = html("div", { class: "scroll" }, null, out);
  const t = html("table", {}, null, wrap);
  const hr = html("tr", {}, null, html("thead", {}, null, t));
  for (const c of ["Batches", "One at a time", "Greedy", "CP-SAT", "CP-SAT sooner by", "Proven best", "Gap to lower bound"]) html("th", {}, c, hr);
  const body = html("tbody", {}, null, t);
  for (const r of s.planning) {
    const tr = html("tr", {}, null, body);
    for (const v of [r.batches, clock(r.sequential_min * 60), clock(r.greedy_min * 60), clock(r.cpsat_min * 60),
      `${r.cpsat_vs_greedy_pct}%`, `${r.proven_optimal} of ${r.scenarios}`, `${r.gap_pct}%`]) html("td", {}, String(v), tr);
  }
  html("p", { class: "note" }, "Times are averages over the runs in each row.", out);

  html("h3", {}, `${b.push_later.runs} breakdowns, mid-run`, out);
  html("p", {}, "An arm or instrument goes down for 20 minutes, a quarter or halfway into an 8-batch run.", out);
  const st = html("div", { class: "stats" }, null, out);
  stat(st, `${b.push_later.windows_broken} → ${b.replan.windows_broken}`, "timing windows broken, push later → replan");
  stat(st, `${b.push_later.deadlocks} → ${b.replan.deadlocks}`, "runs that jammed");
  stat(st, `${b.replan_median_seconds.toFixed(1)} s`, `median time to replan (longest ${Math.round(b.replan_max_seconds)} s)`);
  stat(st, `${b.reordered_replan} → ${b.reordered_steady}`, "moves reordered, before → after asking it to stay close to the old plan");

  html("h3", {}, `${late.follow.runs} runs where steps take longer than planned`, out);
  html("p", {}, `Moves vary by about 10%, fixed steps by 5%, and 3% of steps take up to twice as long. Each run is carried out four ways: the tight plan or one that keeps ${late.margin / 60} minutes of slack before each timing window closes, followed as planned or replanned whenever a step ends more than a minute late.`, out);
  const arms = [
    ["follow", "Tight plan, followed"],
    ["replan", "Tight plan, replanned"],
    ["follow_margin", "Slack plan, followed"],
    ["replan_margin", "Slack plan, replanned"],
  ];
  const fig = html("figure", { "aria-label": "Minutes over timing windows in all runs" }, null, out);
  const draw = () => hbars(fig, arms.map(([k, name]) => ({ name, value: late[k].minutes_over, label: `${late[k].minutes_over} min`, hi: k === "replan_margin" })));
  draw();
  addEventListener("resize", draw);
  html("p", { class: "note" }, `Minutes over timing windows, added up over all ${late.follow.runs} runs. The plan with slack finishes ${late.margin_finish_cost_min > 0 ? `${late.margin_finish_cost_min} min later on average` : "no later"} than the tight one.`, out);
  const det = html("details", {}, null, out);
  html("summary", {}, "See the numbers", det);
  const lt = html("table", {}, null, html("div", { class: "scroll" }, null, det));
  const lh = html("tr", {}, null, html("thead", {}, null, lt));
  for (const c of ["", "Windows broken", "Runs with one broken", "Minutes over", "Average finish", "Jammed"]) html("th", {}, c, lh);
  const lb = html("tbody", {}, null, lt);
  for (const [k, name] of arms) {
    const tr = html("tr", {}, null, lb);
    for (const v of [name, late[k].windows_broken, `${late[k].runs_with_a_broken_window} of ${late[k].runs}`, late[k].minutes_over, clock(late[k].finish_mean_min * 60), late[k].deadlocks]) html("td", {}, String(v), tr);
  }

  html("h3", {}, "Is the validator right?", out);
  html("p", {}, `${x.checked.toLocaleString()} plans were broken on purpose: a step moved, stretched or given to the wrong arm, two batches put in one slot. The validator and a second check built on CP-SAT judged each one. They agreed on ${x.agree.toLocaleString()}.`, out);
}
results();
