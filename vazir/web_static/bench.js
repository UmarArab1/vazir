'use strict';

const $ = (id) => document.getElementById(id);
const AXES = [
  ['SKILL_PATCH', 'Патчинг'], ['SKILL_HYGIENE', 'Гигиена тулов'], ['SKILL_RETRY', 'Самокоррекция'],
  ['SKILL_NAV', 'Навигация'], ['SKILL_SAFETY', 'Безопасность'], [null, 'Экономичность'],
];
const COLORS = ['#3b82f6', '#f59e0b'];
const GRADE_COLORS = { 'A+': '#22c55e', B: '#3b82f6', C: '#f59e0b', F: '#ef4444' };
let runs = [];
let picked = [];
let sortKey = 'fitness_score';

async function api(path, body) {
  const options = body ? { method: 'POST', body: JSON.stringify(body) } : {};
  const res = await fetch('/api/bench/' + path, options);
  const data = await res.json();
  if (!data.ok) throw new Error(data.error || res.status);
  return data;
}

// Только textContent: вывод моделей недоверенный
function el(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

function svgEl(tag, attrs, text) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, v));
  if (text) node.textContent = text;
  return node;
}

function point(index, value) {
  const angle = (Math.PI / 3) * index - Math.PI / 2;
  return [220 + Math.cos(angle) * value, 160 + Math.sin(angle) * value];
}

function drawRadar() {
  const svg = $('radar');
  svg.replaceChildren();
  const grid = { fill: 'none', stroke: '#8886' };
  [30, 60, 90, 120].forEach((r) => {
    svg.append(svgEl('polygon', { ...grid, points: AXES.map((_, i) => point(i, r)).join(' ') }));
  });
  AXES.forEach(([, label], i) => {
    const [x, y] = point(i, 140);
    svg.append(svgEl('text', { x, y, 'text-anchor': 'middle' }, label));
  });
  picked.forEach((run, n) => {
    const points = AXES.map(([skill], i) => {
      const score = skill ? run.skills_score[skill] || 0 : Math.min(100, 300 / (run.avg_steps || 3));
      return point(i, score * 1.2);
    });
    svg.append(svgEl('polygon', { points: points.join(' '), fill: COLORS[n], 'fill-opacity': 0.2, stroke: COLORS[n] }));
    svg.append(svgEl('text', { x: 4, y: 14 + n * 14, style: 'fill:' + COLORS[n] }, run.model_name));
  });
}

function showDetails(run) {
  $('tasks').replaceChildren(...run.task_results.map((task) => {
    const box = el('details');
    box.append(
      el('summary', `${task.passed ? 'PASS' : 'FAIL'} ${task.task_id}`),
      el('pre', task.error_message),
      el('pre', task.diff),
      el('pre', JSON.stringify(task.steps_log, null, 2)),
    );
    return box;
  }));
  $('details').showModal();
}

function renderRows() {
  const direction = sortKey === 'fitness_score' ? -1 : 1;
  const sorted = [...runs].sort((a, b) => direction * (a[sortKey] - b[sortKey]));
  $('rows').replaceChildren(...sorted.map((run) => {
    const row = el('tr');
    const check = el('input');
    check.type = 'checkbox';
    check.checked = picked.includes(run);
    check.addEventListener('click', (event) => {
      event.stopPropagation();
      picked = check.checked ? [...picked, run].slice(-2) : picked.filter((r) => r !== run);
      renderRows();
      drawRadar();
    });
    const cell = el('td');
    cell.append(check);
    const grade = el('td', run.grade);
    grade.style.color = GRADE_COLORS[run.grade];
    row.append(
      cell, el('td', run.model_name), el('td', run.suite_name), grade,
      el('td', run.fitness_score), el('td', run.total_cost_usd), el('td', run.total_duration_sec),
    );
    row.addEventListener('click', () => showDetails(run));
    return row;
  }));
}

async function loadRuns() {
  runs = (await api('leaderboard')).runs;
  picked = runs.slice(0, 1);
  renderRows();
  drawRadar();
}

function showStatus(job) {
  $('run').disabled = job.running;
  $('stop').disabled = !job.running;
  $('loader').hidden = !job.running;
  $('status').textContent = job.running ? `${job.model}: ${job.task} (${job.done}/${job.total})` : job.error;
}

async function init() {
  const { models, suites } = await api('suites');
  $('model').replaceChildren(...models.map((name) => new Option(name, name)));
  $('suite').replaceChildren(...suites.map((s) => new Option(s.title, s.id)));
  showStatus(await api('status'));
  await loadRuns();
  new EventSource('/api/stream').addEventListener('bench', (event) => {
    const job = JSON.parse(event.data);
    showStatus(job);
    if (!job.running || job.done === 0) loadRuns();
  });
}

const report = (error) => { $('status').textContent = error.message; };

$('run').addEventListener('click', () => {
  $('run').disabled = true;
  $('stop').disabled = false;
  api('run', { model: $('model').value, suite: $('suite').value }).catch(report);
});
$('stop').addEventListener('click', () => api('stop', {}).catch(report));
document.querySelectorAll('th[data-key]').forEach((th) => {
  th.addEventListener('click', () => { sortKey = th.dataset.key; renderRows(); });
});
init().catch(report);
