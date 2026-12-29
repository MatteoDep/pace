// The dashboard page: its datasets, drawings and forms, on top of `window.dash` (dash.js).
// Values of the bundle are untrusted: text goes through textContent, and rows with an unusable date or number are left out.

// The coach settings of the diary; the unit system picks the display units.
const SETTINGS_DEFAULT = { weight_days: 7, gear: false, units: 'metric' };
const current = () => {
  const c = dash.data('settings_current');
  const row = c.status === 'ok' && Array.isArray(c.data) && c.data.length ? c.data[0] : {};
  return { ...SETTINGS_DEFAULT, ...Object.fromEntries(Object.keys(SETTINGS_DEFAULT).filter((k) => row[k] != null).map((k) => [k, row[k]])) };
};
const imperial = (units) => units === 'imperial';
const UNIT = { metric: { km: 'km', elev_m: 'm D+', hours: 'h' }, imperial: { km: 'mi', elev_m: 'ft D+', hours: 'h' } };
const FACTOR = { metric: { km: 1, elev_m: 1, hours: 1 }, imperial: { km: 0.621371, elev_m: 3.28084, hours: 1 } };
const sys = (units) => (imperial(units) ? 'imperial' : 'metric');
const fmt = (v, m, units) => v == null ? '-' : (m === 'hours' ? d3.format('.1f')(v) : d3.format(m === 'elev_m' ? ',.0f' : '.1f')(v)) + ' ' + UNIT[sys(units)][m];
const isDay = (v) => typeof v === 'string' && /^\d{4}-\d{2}-\d{2}/.test(v) && !Number.isNaN(Date.parse(v.slice(0, 10) + 'T00:00:00Z'));
const num = (v) => (Number.isFinite(v) ? v : 0);
window.TL = { fmt, current, sys, FACTOR, SETTINGS_DEFAULT, isDay };

const P = () => ({ metric: dash.params().metric || 'km', sport: dash.params().sport || 'running' });

// Week rows of the export, filtered to one sport, with done, still-to-do and projected values in one metric (km, m or h; the chart converts for display).
dash.calc('weeks', {
  inputs: ['load'],
  fn: (load) => {
    const { metric, sport } = P();
    const days = load.filter((r) => r.table === 'day' && r.sport === sport && !r.projected && isDay(r.date)).map((r) => r.date).sort();
    const today = days[days.length - 1];
    return load.filter((r) => r.table === 'week' && r.sport === sport && isDay(r.start)).map((r) => {
      const end = d3.utcFormat('%Y-%m-%d')(d3.utcDay.offset(new Date(r.start + 'T00:00:00Z'), 6));
      const phase = end < today ? 'past' : (r.start > today ? 'future' : 'current');
      return { week: r.week, start: r.start, phase, actual: num(r['actual_' + metric]),
               remaining: phase === 'past' ? 0 : num(r[(phase === 'future' ? 'projected_' : 'remaining_') + metric]),
               projected: num(r['projected_' + metric]) };
    });
  },
});

// Day rows of the export: the sum of the 7 days ending on each date, past and planned (km, m or h; the chart converts for display).
dash.calc('days', {
  inputs: ['load'],
  fn: (load) => {
    const { metric, sport } = P();
    return load.filter((r) => r.table === 'day' && r.sport === sport && isDay(r.date))
      .map((r) => ({ date: r.date, projected: !!r.projected, value: num(r['rolling7_' + metric]) }));
  },
});

// Done and projected for the current week, and the total of the week before, in the chosen metric, in miles and feet when the coach settings say imperial.
dash.calc('thisweek', {
  inputs: ['weeks', 'settings_current'],
  fn: (weeks, settings) => {
    const { metric } = P();
    const units = settings && settings[0] && settings[0].units;
    const k = FACTOR[sys(units)][metric];
    weeks = weeks.map((w) => ({ ...w, actual: w.actual * k, projected: w.projected * k }));
    const fmt = (v, m) => window.TL.fmt(v, m, units);
    const i = weeks.findIndex((w) => w.phase === 'current');
    if (i < 0) return [];
    const cur = weeks[i], last = weeks[i - 1];
    return [{ actual: cur.actual, projected: cur.projected, last: last ? last.actual : null,
              actual_label: fmt(cur.actual, metric), projected_label: fmt(cur.projected, metric),
              last_label: last ? fmt(last.actual, metric) : '-' }];
  },
});

// The first upcoming session in the training plan, from the export.
dash.calc('nextsession', {
  inputs: ['load'],
  fn: (load) => load.filter((r) => r.table === 'next' && isDay(r.date)).slice(0, 1),
});

const setPressed = () => {
  const { metric, sport } = P();
  document.querySelectorAll('[data-metric]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.metric === metric)));
  document.querySelectorAll('[data-sport]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.sport === sport)));
};
document.querySelectorAll('[data-metric]').forEach((b) => b.addEventListener('click', () => { dash.setParams({ metric: b.dataset.metric }); setPressed(); }));
document.querySelectorAll('[data-sport]').forEach((b) => b.addEventListener('click', () => { dash.setParams({ sport: b.dataset.sport }); setPressed(); }));
dash.onData(setPressed);

// Profile panel: shows the coach's current settings, saves changes to the diary.
const panel = () => document.querySelectorAll('#settings');
const fillForm = () => {
  const c = current(), p = pendingRow();
  const v = { ...c, ...p };
  document.querySelectorAll('#set-weight').forEach((el) => { el.value = String(v.weight_days); });
  document.querySelectorAll('#set-gear').forEach((el) => { el.checked = v.gear === true; });
  document.querySelectorAll('#set-units').forEach((el) => { el.value = sys(v.units); });
};
function pendingRow() {
  const p = dash.data('settings_pending');
  const row = p.status === 'ok' && Array.isArray(p.data) && p.data.length ? p.data[0] : {};
  return Object.fromEntries(Object.keys(SETTINGS_DEFAULT).filter((k) => row[k] != null).map((k) => [k, row[k]]));
}
window.TL.pendingRow = pendingRow;
let dirty = false, settingsSaved = false;
const settled = () => ['settings_current', 'settings_pending'].every((id) => ['ok', 'missing'].includes(dash.data(id).status));
const isOpen = () => [...document.querySelectorAll('#profile-button')].some((b) => b.getAttribute('aria-expanded') === 'true');
dash.unsaved(() => dirty && isOpen());
const syncForm = () => {
  const ready = settled();
  document.querySelectorAll('#settings-form button[type="submit"]').forEach((b) => { b.disabled = !ready; });
  if (ready && isOpen() && !dirty) fillForm();
};
document.querySelectorAll('#settings-form input, #settings-form select').forEach((el) => {
  el.addEventListener('input', () => { dirty = true; });
  el.addEventListener('change', () => { dirty = true; });
});
document.querySelectorAll('#profile-button').forEach((btn) => btn.addEventListener('click', () => {
  const open = btn.getAttribute('aria-expanded') !== 'true';
  btn.setAttribute('aria-expanded', String(open));
  panel().forEach((el) => { el.hidden = !open; });
  if (open) { dirty = false; syncForm(); }
}));
dash.onData(syncForm);
const show = (id, on) => document.querySelectorAll(id).forEach((el) => { el.hidden = !on; });
document.querySelectorAll('#settings-form').forEach((form) => form.addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const w = form.querySelector('#set-weight'), g = form.querySelector('#set-gear'), u = form.querySelector('#set-units');
  const days = w ? Number(w.value) : NaN;
  const ok = w && /^[0-9]+$/.test(w.value.trim()) && days >= 0 && days <= 90;
  show('#settings-invalid', !ok);
  if (!ok || !settled()) return;
  const want = { weight_days: days, gear: !!(g && g.checked), units: u && u.value === 'imperial' ? 'imperial' : 'metric' };
  const shown = { ...current(), ...pendingRow() };
  const change = Object.fromEntries(Object.entries(want).filter(([k, v]) => v !== shown[k]));
  dirty = false;
  if (!Object.keys(change).length) return;
  settingsSaved = false;
  settingsSaved = (await dash.saveSettings(change)).status === 'applied';
  dash.draw('settings-status');
}));

document.querySelectorAll('.tl').forEach((el) => { el.style.setProperty('--tl-c0', dash.colors[0]); el.style.setProperty('--tl-c1', dash.colors[1]); });
const metricNow = () => dash.params().metric || 'km';
const f = (v, m) => window.TL.fmt(v, m, window.TL.current().units);

dash.draw('lede', (el) => {
  const t = dash.data('thisweek');
  if (t.status !== 'ok' || !t.data.length) { el.textContent = '-'; return; }
  const r = t.data[0], m = metricNow();
  const b = (txt) => { const x = document.createElement('b'); x.textContent = txt; return x; };
  el.replaceChildren('This week: ', b(f(r.actual, m)), ' done', ...(r.projected > r.actual ? [' of ', b(f(r.projected, m)), ' planned'] : []),
    ...(r.last != null ? ['; last week ', b(f(r.last, m)), '.'] : ['.']));
});

dash.draw('week-actual', (el) => {
  const t = dash.data('thisweek');
  el.textContent = t.status === 'ok' && t.data.length ? t.data[0].actual_label : '-';
});
dash.draw('week-projected', (el) => {
  const t = dash.data('thisweek');
  el.textContent = t.status === 'ok' && t.data.length ? 'of ' + t.data[0].projected_label + ' projected' : '-';
});
dash.draw('last-actual', (el) => {
  const t = dash.data('thisweek');
  el.textContent = t.status === 'ok' && t.data.length ? t.data[0].last_label : '-';
});
dash.draw('next-title', (el) => {
  const n = dash.data('nextsession');
  el.textContent = n.status !== 'ok' ? '-' : (n.data.length ? n.data[0].title : 'None planned');
});
dash.draw('next-detail', (el) => {
  const n = dash.data('nextsession');
  if (n.status !== 'ok' || !n.data.length) { el.textContent = n.status === 'ok' ? 'Add one with the coach' : '-'; return; }
  const s = n.data[0];
  const bits = [d3.utcFormat('%a %-d %b')(new Date(s.date + 'T00:00:00Z')), s.intensity];
  const imp = window.TL.sys(window.TL.current().units) === 'imperial';
  if (s.distance_m) bits.push(imp ? d3.format('.1f')(s.distance_m / 1609.344) + ' mi' : d3.format('.1f')(s.distance_m / 1000) + ' km');
  if (s.duration_s) bits.push(Math.round(s.duration_s / 60) + ' min');
  el.textContent = bits.filter(Boolean).join(' · ');
});

dash.draw('chart', (el) => {
  const W = dash.data('weeks'), D = dash.data('days');
  if (W.status === 'error' || D.status === 'error') { el.replaceChildren(Object.assign(document.createElement('div'), { className: 'tl-fail', textContent: 'Failed to load' })); return; }
  if (W.status !== 'ok' || D.status !== 'ok' || !W.data || !W.data.length) { el.textContent = '-'; return; }
  const m = metricNow();
  const k = window.TL.FACTOR[window.TL.sys(window.TL.current().units)][m];
  const weeks = W.data.map((w) => ({ ...w, actual: w.actual * k, remaining: w.remaining * k })), days = D.data.map((d) => ({ ...d, value: d.value * k }));
  const width = Math.max(280, el.clientWidth || 600), height = 300;
  const parse = (s) => new Date(s + 'T00:00:00Z');
  const x0 = parse(weeks[0].start), x1 = d3.utcDay.offset(parse(weeks[weeks.length - 1].start), 7);
  const ymax = d3.max([...weeks.map((w) => w.actual + w.remaining), ...days.map((d) => d.value)]) || 1;
  const y = d3.scaleLinear().domain([0, ymax]).nice().range([height - 28, 8]);
  // left margin from the widest tick label as drawn
  const probe = d3.select(el).append('svg').attr('width', 0).attr('height', 0);
  const tw = d3.max(y.ticks(5).map((t) => { const n = probe.append('text').style('font-size', 'var(--cds-font-size-caption)').text(y.tickFormat(5)(t)); const w = n.node().getComputedTextLength(); n.remove(); return w; })) || 24;
  probe.remove();
  const ml = Math.ceil(tw) + 10, mr = 8;
  const x = d3.scaleUtc().domain([x0, x1]).range([ml, width - mr]);
  const svg = d3.create('svg').attr('viewBox', `0 0 ${width} ${height}`).attr('width', '100%').attr('role', 'img')
    .attr('aria-label', `Weekly ${METRIC_LABEL(m)} as bars with the rolling 7-day sum as a line`);
  svg.append('g').attr('transform', `translate(${ml},0)`).call(d3.axisLeft(y).ticks(5).tickSize(-(width - ml - mr))).call((g) => g.select('.domain').remove());
  const nTicks = width < 500 ? 4 : 8;
  svg.append('g').attr('transform', `translate(0,${height - 28})`).call(d3.axisBottom(x).ticks(d3.utcMonday.every(Math.max(1, Math.ceil(weeks.length / nTicks)))).tickFormat(d3.utcFormat('%-d %b')).tickSizeOuter(0));
  const bw = Math.max(2, (x(d3.utcDay.offset(x0, 7)) - x(x0)) * 0.72);
  const g = svg.append('g');
  const cx = (w) => x(d3.utcHour.offset(parse(w.start), 84));
  g.selectAll('rect.done').data(weeks.filter((w) => w.actual > 0)).join('rect').attr('class', 'done')
    .attr('x', (w) => cx(w) - bw / 2).attr('width', bw).attr('y', (w) => y(w.actual)).attr('height', (w) => y(0) - y(w.actual))
    .attr('rx', 2).style('fill', dash.colors[0]);
  g.selectAll('rect.todo').data(weeks.filter((w) => w.remaining > 0)).join('rect').attr('class', 'todo')
    .attr('x', (w) => cx(w) - bw / 2).attr('width', bw).attr('y', (w) => y(w.actual + w.remaining)).attr('height', (w) => y(w.actual) - y(w.actual + w.remaining) - (w.actual > 0 ? 1 : 0))
    .attr('rx', 2).style('fill', dash.colors[0]).style('opacity', 0.35);
  const line = d3.line().x((d) => x(d3.utcHour.offset(parse(d.date), 12))).y((d) => y(d.value));
  const past = days.filter((d) => !d.projected), fut = days.filter((d) => d.projected);
  if (past.length) svg.append('path').attr('d', line(past)).style('fill', 'none').style('stroke', dash.colors[1]).style('stroke-width', 2);
  if (fut.length) svg.append('path').attr('d', line(past.slice(-1).concat(fut))).style('fill', 'none').style('stroke', dash.colors[1]).style('stroke-width', 2).style('stroke-dasharray', '4 3');
  // hover: nearest day, with its week
  const tip = document.createElement('div'); tip.className = 'tl-tip'; tip.hidden = true;
  const dot = svg.append('circle').attr('r', 4).style('fill', dash.colors[1]).style('stroke', 'var(--color-bg)').style('stroke-width', 2).style('display', 'none');
  const fmtD = d3.utcFormat('%a %-d %b');
  svg.append('rect').attr('x', ml).attr('y', 0).attr('width', width - ml - mr).attr('height', height - 28).style('fill', 'transparent')
    .on('pointermove', (ev) => {
      const [px] = d3.pointer(ev);
      const t = x.invert(px);
      const d = days.reduce((a, b) => Math.abs(parse(b.date) - t) < Math.abs(parse(a.date) - t) ? b : a, days[0]);
      const w = weeks.find((k) => k.start <= d.date && d.date < d3.utcFormat('%Y-%m-%d')(d3.utcDay.offset(parse(k.start), 7)));
      dot.style('display', null).attr('cx', x(d3.utcHour.offset(parse(d.date), 12))).attr('cy', y(d.value));
      const rows = [['tl-tip-h', fmtD(parse(d.date)) + (d.projected ? ' (planned)' : '')], ['', 'Last 7 days: ' + f(d.value, m)]];
      if (w) {
        rows.push(['tl-tip-h', 'Week of ' + fmtD(parse(w.start))]);
        rows.push(['', 'Done: ' + f(w.actual, m)]);
        if (w.remaining > 0) rows.push(['', 'Still planned: ' + f(w.remaining, m)]);
      }
      tip.replaceChildren(...rows.map(([c, s]) => Object.assign(document.createElement('div'), { className: c, textContent: s })));
      tip.hidden = false;
      const box = el.getBoundingClientRect(), sx = box.width / width;
      let left = x(parse(d.date)) * sx + 12;
      if (left + tip.offsetWidth > box.width) left = x(parse(d.date)) * sx - tip.offsetWidth - 12;
      tip.style.left = Math.max(0, left) + 'px'; tip.style.top = '8px';
    })
    .on('pointerleave', () => { tip.hidden = true; dot.style('display', 'none'); });
  el.style.position = 'relative';
  el.replaceChildren(svg.node(), tip);
});
const SETTING_NAMES = { weight_days: (v) => v === 0 ? 'weight: never ask' : 'weight: every ' + v + ' days', gear: (v) => 'shoe check: ' + (v ? 'on' : 'off'), units: (v) => 'units: ' + v };
const describeSettings = (row) => Object.keys(SETTING_NAMES).filter((k) => row[k] != null).map((k) => SETTING_NAMES[k](row[k])).join(', ');
// IN_MEMORY when a change of this kind could not be stored.
const waitsWhere = (kind) => (dash.state().held.some((r) => r.kind === kind && !r.kept && !r.discarded) ? IN_MEMORY : '');
dash.draw('settings-status', (el) => {
  const row = window.TL.pendingRow(), last = dash.state().settings_refused;
  const refused = last && Date.now() - Date.parse(last.time) < REFUSED_DAYS * 86400e3 ? last.reason : '';
  el.textContent = Object.keys(row).length ? (waitsWhere('settings') || 'Waiting on this phone') + ': ' + describeSettings(row) : (refused ? `Not saved: settings (${refused})` : (settingsSaved ? 'Saved.' : (dash.data('settings_pending').sure ? 'No changes waiting.' : 'This page cannot tell what waits on this phone.')));
});
function METRIC_LABEL(m) { return m === 'km' ? 'distance' : (m === 'hours' ? 'time' : 'climb'); }
// Formatting shared by the calcs and drawings below.
const day = (s) => new Date(String(s).slice(0, 10) + 'T00:00:00Z');
const fmtDay = d3.utcFormat('%a %-d %b');
const hms = (s) => {
  if (s == null || !isFinite(s)) return '';
  s = Math.round(Math.abs(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(x).padStart(2, '0')}` : `${m}:${String(x).padStart(2, '0')}`;
};
const isImp = (settings) => window.TL.sys(settings && settings[0] && settings[0].units) === 'imperial';
const kgLabel = (kg, imp) => kg == null ? '' : (imp ? d3.format('.1f')(kg / 0.45359237) + ' lb' : d3.format('.1f')(kg) + ' kg');
// Shoe-wearing activity types: pace's running family (pace/sports.py) plus walking and hiking.
const SHOE_TYPES = ['running', 'treadmill_running', 'trail_running', 'track_running', 'indoor_running', 'virtual_run', 'street_running', 'ultra_run', 'walking', 'hiking'];
const RIDE_TYPES = ['cycling', 'indoor_cycling', 'road_biking', 'mountain_biking', 'gravel_cycling', 'virtual_ride'];
const TYPE_NAMES = { running: 'Running', trail_running: 'Trail running', treadmill_running: 'Treadmill', indoor_running: 'Indoor running', lap_swimming: 'Pool swim', open_water_swimming: 'Open water swim', strength_training: 'Strength', cycling: 'Cycling', walking: 'Walking', hiking: 'Hiking' };
const FEEL_NAMES = { 'very-weak': 'very weak', weak: 'weak', normal: 'normal', strong: 'strong', 'very-strong': 'very strong' };
window.TL = Object.assign(window.TL || {}, { day, fmtDay, hms, kgLabel, SHOE_TYPES, FEEL_NAMES });

// Resting HR per night from the export, with the mean of the nights in the 7 days ending on each date.
dash.calc('rhr_trend', {
  inputs: ['rhr'],
  fn: (rhr) => {
    const rows = rhr.filter((r) => isDay(r.date) && r.rhr != null && isFinite(r.rhr)).map((r) => ({ date: String(r.date).slice(0, 10), rhr: Number(r.rhr) })).sort((a, b) => d3.ascending(a.date, b.date));
    return rows.map((r) => {
      const from = d3.utcFormat('%Y-%m-%d')(d3.utcDay.offset(day(r.date), -6));
      const win = rows.filter((q) => q.date >= from && q.date <= r.date);
      return { date: r.date, rhr: r.rhr, mean7: Math.round(d3.mean(win, (q) => q.rhr) * 10) / 10 };
    });
  },
});

// The newest night of resting HR and its 7-day mean.
dash.calc('rhr_now', {
  inputs: ['rhr_trend'],
  fn: (trend) => {
    const r = trend[trend.length - 1];
    return r ? [{ date: r.date, rhr: r.rhr, rhr_label: r.rhr + ' bpm', rhr_mean7: r.mean7, rhr_mean7_label: d3.format('.0f')(r.mean7) + ' bpm' }] : [];
  },
});

// The newest weigh-in, in kg, or in lb when the coach settings say imperial.
dash.calc('weight_now', {
  inputs: ['weight', 'settings_current'],
  fn: (weight, settings) => {
    const w = weight.filter((x) => isDay(x.date) && Number.isFinite(x.weight_g)).sort((a, b) => d3.descending(String(a.date), String(b.date)))[0];
    return w ? [{ date: String(w.date).slice(0, 10), weight_kg: w.weight_g / 1000, weight_label: kgLabel(w.weight_g / 1000, isImp(settings)), weight_date_label: fmtDay(day(w.date)) }] : [];
  },
});

// Garmin's newest fitness age and the athlete's age.
dash.calc('fitness_now', {
  inputs: ['fitness_age'],
  fn: (fa) => {
    const f = fa.filter((x) => isDay(x.date) && Number.isFinite(x.fitness_age)).sort((a, b) => d3.descending(String(a.date), String(b.date)))[0];
    return f ? [{ date: String(f.date).slice(0, 10), fitness_age: f.fitness_age, fa_label: d3.format('.1f')(f.fitness_age), age: f.age }] : [];
  },
});

// For each distance, the newest Garmin prediction and its change against the newest prediction at least 28 days older (negative is faster).
dash.calc('predictions', {
  inputs: ['race_predictions'],
  fn: (rows) => {
    const KEYS = [['t5k_s', '5K'], ['t10k_s', '10K'], ['half_s', 'Half marathon'], ['marathon_s', 'Marathon']];
    const sorted = rows.filter((r) => isDay(r.date)).sort((a, b) => d3.ascending(String(a.date), String(b.date)));
    return KEYS.map(([key, label]) => {
      const have = sorted.filter((r) => Number.isFinite(r[key]));
      const L = have[have.length - 1];
      if (!L) return { key, label, time_s: null, time_label: '', change_s: null, change_label: '' };
      const cut = d3.utcFormat('%Y-%m-%d')(d3.utcDay.offset(day(L.date), -28));
      const ref = have.filter((r) => String(r.date).slice(0, 10) <= cut).pop();
      const ch = ref ? L[key] - ref[key] : null;
      return { key, label, date: String(L.date).slice(0, 10), time_s: L[key], time_label: hms(L[key]),
               change_s: ch, change_label: ch == null ? '' : (ch === 0 ? 'unchanged' : hms(ch) + (ch < 0 ? ' faster' : ' slower')) };
    });
  },
});

// The latest activities from the export, joined with their RPE and feel and with the shoe whose activity list holds each one; distance in km or mi and pace per km or per mile by the coach settings.
dash.calc('carousel', {
  inputs: ['activities', 'activity_effort', 'shoe_activities', 'shoes', 'settings_current'],
  optional: ['activity_effort', 'shoe_activities', 'shoes'],
  fn: (acts, effort, shoeActs, shoes, settings) => {
    const imp = isImp(settings);
    const eff = new Map((effort || []).map((e) => [String(e['parent.id']), e]));
    const shoeName = new Map((shoes || []).map((s) => [s.uuid, s.name]));
    const worn = new Map();
    (shoeActs || []).forEach((a) => { const k = String(a.activity_id); worn.set(k, (worn.get(k) || []).concat(a['parent.uuid'])); });
    const ids = new Set(); // one card per activity
    return acts.filter((a) => a.id != null && !ids.has(String(a.id)) && ids.add(String(a.id))).map((a) => {
      const id = String(a.id), e = eff.get(id) || {}, u = worn.get(id) || [];
      const km = a.distance_m ? a.distance_m / 1000 : 0;
      const speed = a.avg_speed_mps || (a.duration_s ? a.distance_m / a.duration_s : 0);
      const footed = SHOE_TYPES.includes(a.type);
      const ride = RIDE_TYPES.includes(a.type) || String(a.type || '').startsWith('e_bike_');
      let pace = '';
      if (speed > 0 && footed) { const s = (imp ? 1609.344 : 1000) / speed; pace = hms(s) + (imp ? ' /mi' : ' /km'); }
      else if (speed > 0 && ride) pace = d3.format('.1f')(speed * (imp ? 2.236936 : 3.6)) + (imp ? ' mph' : ' km/h');
      return {
        id, type: a.type, footed, start: a.start,
        date_label: isDay(a.start) ? fmtDay(day(a.start)) + ' ' + a.start.slice(11, 16) : '',
        type_label: TYPE_NAMES[a.type] || String(a.type || '').replace(/_/g, ' '),
        name: a.name || '',
        distance_label: km ? (imp ? d3.format('.2f')(km * 0.621371) + ' mi' : d3.format('.2f')(km) + ' km') : '',
        time_label: hms(a.duration_s),
        pace_label: pace,
        hr_label: a.avg_hr ? Math.round(a.avg_hr) + ' bpm' : '',
        elev_label: footed && a.elev_gain_m != null ? (imp ? Math.round(a.elev_gain_m * 3.28084) + ' ft' : Math.round(a.elev_gain_m) + ' m') : '',
        rpe: e.rpe != null ? Number(e.rpe) : null, feel: e.feel || null,
        shoe_uuid: u.length === 1 ? u[0] : '', shoe_label: footed ? (u.length ? u.map((x) => shoeName.get(x) || 'Unknown shoe').join(', ') : (shoeActs ? 'None linked' : '')) : '',
      };
    });
  },
});
const TLh = window.TL;
const impNow = () => TLh.sys(TLh.current().units) === 'imperial';
const settingsReady = () => ['ok', 'missing'].includes(dash.data('settings_current').status);
const failBox = (el) => el.replaceChildren(Object.assign(document.createElement('div'), { className: 'tl-fail', textContent: 'Failed to load' }));
const text = (id, field, row) => (el) => {
  const d = dash.data(id);
  const r = d.status === 'ok' && d.data.length ? (row ? row(d.data) : d.data[0]) : null;
  el.textContent = r && r[field] != null && r[field] !== '' ? String(r[field]) : '-';
};
const reduced = () => !window.matchMedia || !window.matchMedia('(prefers-reduced-motion: no-preference)').matches;

dash.draw('rhr-now', text('rhr_now', 'rhr_label'));
dash.draw('rhr-mean', text('rhr_now', 'rhr_mean7_label'));
dash.draw('weight-now', text('weight_now', 'weight_label'));
dash.draw('weight-date', text('weight_now', 'weight_date_label'));
dash.draw('fa-now', text('fitness_now', 'fa_label'));
dash.draw('fa-age', text('fitness_now', 'age'));
dash.draw('mara-now', text('predictions', 'time_label', (rows) => rows.find((r) => r.key === 'marathon_s') || {}));
dash.draw('mara-change', (el) => {
  const d = dash.data('predictions');
  const r = d.status === 'ok' ? d.data.find((x) => x.key === 'marathon_s') : null;
  el.textContent = r && r.change_label ? r.change_label : '-';
  el.className = r && r.change_s ? (r.change_s < 0 ? 'tl-good' : 'tl-bad') : '';
});

// A small line chart with a tooltip; series: [{pts: [{d: Date, v}], color, dots, width}].
function lineChart(el, o) {
  const pts = o.series.flatMap((s) => s.pts).filter((p) => p.v != null);
  if (!pts.length) { el.textContent = 'No data yet'; return; }
  const width = Math.max(160, el.clientWidth || 600), height = o.height || 200, axes = o.axes !== false;
  const [lo, hi] = d3.extent(pts, (p) => p.v), pad = (hi - lo) * 0.15 || 1;
  const y = d3.scaleLinear().domain([lo - pad, hi + pad]).nice().range([height - (axes ? 24 : 4), 6]);
  let ml = 4;
  if (axes) {
    const probe = d3.select(el).append('svg').attr('width', 0).attr('height', 0);
    const tw = d3.max(y.ticks(4).map((t) => { const n = probe.append('text').style('font-size', 'var(--cds-font-size-caption)').text(o.yFmt(t)); const w = n.node().getComputedTextLength(); n.remove(); return w; })) || 24;
    probe.remove();
    ml = Math.ceil(tw) + 10;
  }
  const mr = axes ? 12 : 4;
  const x = d3.scaleUtc().domain(d3.extent(pts, (p) => p.d)).range([ml, width - mr]);
  const svg = d3.create('svg').attr('viewBox', `0 0 ${width} ${height}`).attr('width', '100%').attr('role', 'img').attr('aria-label', o.label);
  if (axes) {
    svg.append('g').attr('transform', `translate(${ml},0)`).call(d3.axisLeft(y).ticks(4).tickFormat(o.yFmt).tickSize(-(width - ml - mr))).call((g) => g.select('.domain').remove());
    svg.append('g').attr('transform', `translate(0,${height - 24})`).call(d3.axisBottom(x).ticks(width < 500 ? 3 : 6).tickFormat(d3.utcFormat('%-d %b')).tickSizeOuter(0));
  }
  o.series.forEach((s) => {
    const p = s.pts.filter((q) => q.v != null);
    svg.append('path').attr('d', d3.line().x((q) => x(q.d)).y((q) => y(q.v))(p)).style('fill', 'none').style('stroke', s.color).style('stroke-width', s.width || 2).style('opacity', s.dots ? 0.5 : 1);
    if (s.dots) svg.append('g').selectAll('circle').data(p).join('circle').attr('cx', (q) => x(q.d)).attr('cy', (q) => y(q.v)).attr('r', 2.5).style('fill', s.color);
  });
  const tip = document.createElement('div'); tip.className = 'tl-tip'; tip.hidden = true;
  const mark = svg.append('line').attr('y1', 0).attr('y2', height - (axes ? 24 : 0)).style('stroke', 'var(--cds-chart-reference)').style('display', 'none');
  const dates = Array.from(new Set(pts.map((p) => +p.d))).sort((a, b) => a - b).map((t) => new Date(t));
  svg.append('rect').attr('x', ml).attr('y', 0).attr('width', Math.max(0, width - ml - mr)).attr('height', height).style('fill', 'transparent')
    .on('pointermove', (ev) => {
      const t = x.invert(d3.pointer(ev)[0]);
      const d = dates.reduce((a, b) => Math.abs(b - t) < Math.abs(a - t) ? b : a, dates[0]);
      mark.style('display', null).attr('x1', x(d)).attr('x2', x(d));
      tip.replaceChildren(...o.tip(d).map(([c, s]) => Object.assign(document.createElement('div'), { className: c, textContent: s })));
      tip.hidden = false;
      const box = el.getBoundingClientRect(), sx = box.width / width;
      let left = x(d) * sx + 10;
      if (left + tip.offsetWidth > box.width) left = x(d) * sx - tip.offsetWidth - 10;
      tip.style.left = Math.max(0, left) + 'px'; tip.style.top = '4px';
    })
    .on('pointerleave', () => { tip.hidden = true; mark.style('display', 'none'); });
  el.style.position = 'relative';
  el.replaceChildren(svg.node(), tip);
}

dash.draw('rhr-chart', (el) => {
  const t = dash.data('rhr_trend');
  if (t.status === 'error') return failBox(el);
  if (t.status !== 'ok') { el.textContent = '-'; return; }
  const rows = t.data.map((r) => ({ ...r, d: TLh.day(r.date) }));
  lineChart(el, {
    label: 'Resting heart rate per night with its 7-day mean', yFmt: d3.format('.0f'), height: 200,
    series: [{ pts: rows.map((r) => ({ d: r.d, v: r.rhr })), color: dash.colors[0], dots: true, width: 1 },
             { pts: rows.map((r) => ({ d: r.d, v: r.mean7 })), color: dash.colors[1], width: 2 }],
    tip: (d) => { const r = rows.find((q) => +q.d === +d); return [['tl-tip-h', TLh.fmtDay(d)], ['', 'Resting HR: ' + r.rhr + ' bpm'], ['', '7-day mean: ' + d3.format('.1f')(r.mean7) + ' bpm']]; },
  });
});

dash.draw('weight-chart', (el) => {
  const w = dash.data('weight');
  if (w.status === 'error') return failBox(el);
  if (w.status !== 'ok') { el.textContent = '-'; return; }
  const imp = impNow(), k = imp ? 1 / 0.45359237 : 1;
  const rows = w.data.filter((r) => isDay(r.date) && Number.isFinite(r.weight_g)).map((r) => ({ d: TLh.day(r.date), v: r.weight_g / 1000 * k })).sort((a, b) => a.d - b.d);
  lineChart(el, {
    label: 'Weigh-ins over time', yFmt: d3.format('.1f'), height: 180,
    series: [{ pts: rows, color: dash.colors[0], dots: true, width: 1.5 }],
    tip: (d) => { const r = rows.find((q) => +q.d === +d); return [['tl-tip-h', TLh.fmtDay(d)], ['', d3.format('.1f')(r.v) + (imp ? ' lb' : ' kg')]]; },
  });
});

dash.draw('pred-minis', (el) => {
  const P = dash.data('predictions'), R = dash.data('race_predictions');
  if (P.status === 'error' || R.status === 'error') return failBox(el);
  const tpl = document.querySelector('#pred-tpl');
  if (P.status !== 'ok' || R.status !== 'ok' || !tpl) { el.textContent = '-'; return; }
  const sorted = R.data.filter((r) => isDay(r.date)).sort((a, b) => d3.ascending(String(a.date), String(b.date)));
  const sparks = [];
  el.replaceChildren(...P.data.map((p) => {
    const card = tpl.content.firstElementChild.cloneNode(true);
    card.id = 'pred-' + p.key;
    card.querySelectorAll('[data-f]').forEach((n) => {
      const f = n.dataset.f;
      n.textContent = p[f] == null || p[f] === '' ? '-' : String(p[f]);
      if (f === 'change_label') n.className = p.change_s ? (p.change_s < 0 ? 'tl-good' : 'tl-bad') : '';
    });
    const q = (c) => card.querySelector(`[data-c="${c}"]`);
    const has = !!p.change_label;
    if (q('change-row')) q('change-row').hidden = !has;
    if (q('nochange-row')) q('nochange-row').hidden = has;
    if (q('spark')) sparks.push([q('spark'), p]);
    return card;
  }));
  sparks.forEach(([spark, p]) => lineChart(spark, {
    axes: false, height: 44, label: p.label + ' prediction over time',
    series: [{ pts: sorted.filter((r) => Number.isFinite(r[p.key])).map((r) => ({ d: TLh.day(r.date), v: r[p.key] })), color: dash.colors[0], width: 1.5 }],
    tip: (d) => { const r = sorted.find((q) => +TLh.day(q.date) === +d); return [['tl-tip-h', TLh.fmtDay(d)], ['', p.label + ': ' + TLh.hms(r[p.key])]]; },
  }));
});

// Requests sent from this page that the bundle does not show yet, and those refused lately, both oldest first.
const pendingReqs = () => dash.data('requests_pending').data;
const REFUSED_DAYS = 7;
const refusedReqs = () => dash.data('requests_refused').data.filter((r) => Date.now() - Date.parse(r.time) < REFUSED_DAYS * 86400e3);
const shoeNames = () => { const s = dash.data('shoes'); return new Map(s.status === 'ok' ? s.data.map((x) => [x.uuid, x.name]) : []); };
const describe = (req, names) => {
  if (req.op === 'shoe.set') return 'shoe ' + (names.get(req.params.gear_uuid) || 'unknown');
  if (req.op === 'effort.set') return [req.params.rpe != null ? 'RPE ' + req.params.rpe : '', req.params.feel ? 'feel ' + (TLh.FEEL_NAMES[req.params.feel] || req.params.feel) : ''].filter(Boolean).join(', ') || 'a change';
  if (req.op === 'weight.add' && Number.isFinite(req.params.kg) && isDay(req.params.date)) return TLh.kgLabel(Number(req.params.kg), impNow()) + ' on ' + TLh.fmtDay(TLh.day(req.params.date));
  return 'a change';
};
const IN_MEMORY = 'Waiting in this open page only';
const STATES = { phone: 'Waiting on this phone', memory: IN_MEMORY, computer: 'Waiting on the computer', applied: 'Saved to Garmin, page updating' };
const OLD_STATES = { ...STATES, computer: 'Sent to the computer', applied: 'Saved to Garmin' }; // the computer is away: nobody knows more
const line = (text, cls) => Object.assign(document.createElement('p'), { className: 'tl-small ' + cls, textContent: text });
const refusedLine = (r, names) => line(`Not saved: ${describe(r, names)}` + (r.reason ? ` (${r.reason})` : ''), 'tl-bad');
// Where each request is: one line per state, then one per refused request.
const stateLines = (pending, refused, names) => [
  ...Object.keys(STATES).map((state) => [state, pending.filter((r) => r.state === state)]).filter(([, rows]) => rows.length)
    .map(([state, rows]) => line(`${(rows[0].old ? OLD_STATES : STATES)[state]}: ${rows.map((r) => describe(r, names)).join('; ')}`, 'tl-pending')),
  ...refused.map((r) => refusedLine(r, names)),
];
const showEl = (sel, on) => document.querySelectorAll(sel).forEach((e) => { e.hidden = !on; });

// Weigh-in form.
dash.unsaved(() => {
  const v = document.querySelector('#weigh-value'), dt = document.querySelector('#weigh-date');
  return !!v.value || v.validity.badInput || dt.value !== weighDay;
});
const ymd = (t) => `${t.getFullYear()}-${String(t.getMonth() + 1).padStart(2, '0')}-${String(t.getDate()).padStart(2, '0')}`;
let weighDay = ymd(new Date()); // the date filled in, renewed on a page left open past midnight
document.querySelectorAll('#weigh-date').forEach((el) => { el.value = weighDay; });
const weighValue = () => {
  const v = document.querySelector('#weigh-value'), dt = document.querySelector('#weigh-date');
  if (!v || !dt || !settingsReady()) return null;
  const n = Number(v.value), date = dt.value, today = ymd(new Date());
  const ago = new Date(); ago.setFullYear(ago.getFullYear() - 1);
  if (!v.value || !isFinite(n) || !/^\d{4}-\d{2}-\d{2}$/.test(date) || date > today || date < ymd(ago)) return null;
  const imp = impNow(), kg = Math.round((imp ? n * 0.45359237 : n) * 100) / 100;
  return kg >= 25 && kg <= 250 ? { kg, date, typed: n, imp } : null;
};
const isWeight = (r) => r.op === 'weight.add';
const syncWeigh = () => {
  const w = weighValue();
  showEl('#weigh-hint', !w);
  showEl('#weigh-preview-row', !!w);
  if (w) dash.draw('weigh-preview');
  showEl('#weigh-pending-row', pendingReqs().concat(refusedReqs()).some(isWeight));
};
dash.draw('weigh-unit', (el) => { el.textContent = impNow() ? 'lb' : 'kg'; });
dash.draw('weigh-preview', (el) => {
  const w = weighValue();
  el.textContent = w ? `${w.typed} ${w.imp ? 'lb (' + d3.format('.1f')(w.kg) + ' kg)' : 'kg'} on ${TLh.fmtDay(TLh.day(w.date))}` : '-';
});
dash.draw('weigh-pending', (el) => {
  const lines = stateLines(pendingReqs().filter(isWeight), refusedReqs().filter(isWeight), shoeNames());
  el.replaceChildren(...(lines.length ? lines : ['-']));
});
document.querySelectorAll('#weigh-value, #weigh-date').forEach((el) => el.addEventListener('input', syncWeigh));
dash.onData(() => {
  const today = ymd(new Date());
  if (today !== weighDay) {
    document.querySelectorAll('#weigh-date').forEach((el) => { if (el.value === weighDay) el.value = today; });
    weighDay = today;
  }
  syncWeigh();
});
document.querySelectorAll('#weigh-form').forEach((form) => form.addEventListener('submit', (ev) => {
  ev.preventDefault();
  const w = weighValue();
  showEl('#weigh-wait', !settingsReady());
  showEl('#weigh-invalid', !w && settingsReady());
  if (!w) return;
  dash.send([{ op: 'weight.add', params: { kg: w.kg, date: w.date } }]);
  document.querySelectorAll('#weigh-value').forEach((e) => { e.value = ''; });
  document.querySelectorAll('#weigh-date').forEach((e) => { e.value = weighDay; });
  syncWeigh();
}));

// Activities carousel. Choices not yet sent are kept per activity, so a redraw keeps them. A card whose content
// is the same keeps its element: replacing it would close a list that is open on the phone.
const drafts = {};
dash.unsaved(() => Object.values(drafts).some((d) => Object.values(d).some(Boolean))); // an empty choice cannot be sent
let cards = new Map(); // activity id -> {content, node}
dash.onData(() => {
  const C = dash.data('carousel');
  const empty = C.status === 'ok' && !C.data.length;
  showEl('#carousel-empty', empty);
  showEl('.tl-carousel', !empty);
});
dash.draw('carousel', (el) => {
  const C = dash.data('carousel'), S = dash.data('shoes');
  if (C.status === 'error') return failBox(el);
  const tpl = document.querySelector('#act-tpl');
  const listed = new Set(C.status === 'ok' ? C.data.map((a) => a.id) : []);
  if (C.status !== 'loading') Object.keys(drafts).filter((id) => !listed.has(id)).forEach((id) => { delete drafts[id]; });
  if (C.status !== 'ok' || !tpl) { el.textContent = '-'; return; }
  const focus = el.contains(document.activeElement) ? [document.activeElement.closest('.tl-act')?.id, document.activeElement.dataset.c] : null;
  const active = S.status === 'ok' ? S.data.filter((s) => s.type === 'Shoes' && s.status === 'active') : [];
  const names = shoeNames(), pending = pendingReqs(), refused = refusedReqs();
  const shown = new Map(C.data.map((a) => {
    const of = (rows) => rows.filter((r) => String(r.params.activity_id) === a.id);
    const mine = of(pending), content = JSON.stringify([a, mine, of(refused), active]), had = cards.get(a.id);
    return [a.id, had && had.content === content ? had : { content, node: makeCard(a, mine, of(refused)) }];
  }));
  cards = shown;
  const nodes = [...shown.values()].map((c) => c.node);
  if (nodes.length !== el.childNodes.length || nodes.some((n, i) => n !== el.childNodes[i])) {
    const left = el.scrollLeft;
    if (nodes.length === el.children.length && el.children.length === el.childNodes.length) nodes.forEach((n, i) => { if (n !== el.children[i]) el.children[i].replaceWith(n); });
    else el.replaceChildren(...nodes);
    el.scrollLeft = left;
  }
  function makeCard(a, mine, gone) {
    const card = tpl.content.firstElementChild.cloneNode(true);
    card.id = 'act-' + a.id;
    card.querySelectorAll('[data-f]').forEach((n) => {
      const f = n.dataset.f, v = a[f];
      n.textContent = v == null || v === '' ? '' : String(v);
      if (n.tagName === 'DD') n.parentElement.hidden = v == null || v === '';
    });
    const q = (c) => card.querySelector(`[data-c="${c}"]`);
    const shoeSel = q('shoe'), rpeSel = q('rpe'), feelSel = q('feel'), send = q('send');
    if (q('shoe-row')) q('shoe-row').hidden = !a.footed;
    if (shoeSel) active.forEach((s) => shoeSel.append(new Option(s.name, s.uuid)));
    // What Garmin will hold once the waiting requests are applied, in the order they were sent.
    const cur = { shoe: a.shoe_uuid || '', rpe: a.rpe != null ? String(a.rpe) : '', feel: a.feel || '' };
    mine.forEach((r) => {
      if (r.op === 'shoe.set' && r.params.gear_uuid) cur.shoe = r.params.gear_uuid;
      if (r.op === 'effort.set' && r.params.rpe != null) cur.rpe = String(r.params.rpe);
      if (r.op === 'effort.set' && r.params.feel) cur.feel = r.params.feel;
    });
    // what the card holds by now is no longer a choice to send
    const dr = drafts[a.id] = Object.fromEntries(Object.entries(drafts[a.id] || {}).filter(([k, v]) => v !== cur[k]));
    if (shoeSel) { shoeSel.value = dr.shoe ?? cur.shoe; if (shoeSel.value !== (dr.shoe ?? cur.shoe)) shoeSel.value = ''; }
    if (rpeSel) rpeSel.value = dr.rpe ?? cur.rpe;
    if (feelSel) feelSel.value = dr.feel ?? cur.feel;
    if (q('states')) q('states').replaceChildren(...stateLines(mine, gone, names));
    const changes = () => {
      const out = [];
      const s = shoeSel ? shoeSel.value : '', r = rpeSel ? rpeSel.value : '', f = feelSel ? feelSel.value : '';
      if (a.footed && s && s !== cur.shoe) out.push({ op: 'shoe.set', params: { activity_id: Number(a.id), gear_uuid: s } });
      const eff = {};
      if (r && r !== cur.rpe) eff.rpe = Number(r);
      if (f && f !== cur.feel) eff.feel = f;
      if (Object.keys(eff).length) out.push({ op: 'effort.set', params: { activity_id: Number(a.id), ...eff } });
      return out;
    };
    const refresh = () => {
      const ch = changes();
      if (q('preview-row')) q('preview-row').hidden = !ch.length;
      if (q('preview')) q('preview').textContent = ch.map((r) => describe(r, names)).join('; ');
      if (send) send.disabled = !ch.length;
    };
    [shoeSel, rpeSel, feelSel].forEach((s) => s && s.addEventListener('change', () => {
      // only what differs: the rest must follow new data, not be sent back over it
      const chosen = { shoe: shoeSel?.value, rpe: rpeSel?.value, feel: feelSel?.value };
      drafts[a.id] = Object.fromEntries(Object.entries(chosen).filter(([k, v]) => v !== undefined && v !== cur[k]));
      refresh();
    }));
    if (send) send.addEventListener('click', () => {
      const ch = changes();
      if (!ch.length) return;
      delete drafts[a.id];
      send.disabled = true;
      dash.send(ch); // the card is drawn again with these on top
    });
    refresh();
    return card;
  }
  if (focus && focus[0]) {
    const back = el.querySelector(`#${CSS.escape(focus[0])} [data-c="${focus[1]}"]`);
    if (back && back !== document.activeElement) back.focus({ preventScroll: true });
  }
});

document.querySelectorAll('[data-scroll]').forEach((b) => b.addEventListener('click', () => {
  document.querySelectorAll('.tl-carousel').forEach((c) => {
    const card = c.querySelector('.tl-act');
    c.scrollBy({ left: Number(b.dataset.scroll) * ((card ? card.getBoundingClientRect().width : 280) + 16), behavior: reduced() ? 'auto' : 'smooth' });
  });
}));

const pday = (s) => new Date(String(s).slice(0, 10) + 'T00:00:00Z');
const iso = d3.utcFormat('%Y-%m-%d');
const pImp = (settings) => window.TL.sys(settings && settings[0] && settings[0].units) === 'imperial';
const pList = (v) => { if (typeof v === 'string') { try { v = JSON.parse(v); } catch { v = []; } } return Array.isArray(v) ? v.filter((x) => typeof x === 'object' && x !== null) : []; };
const FOOT = ['running'];
const ACT_NAMES = { running: 'Run', cycling: 'Ride', swimming: 'Swim', walking: 'Walk', hiking: 'Hike', strength: 'Strength', mobility: 'Mobility' };

// The plan days of the export flattened to one row per planned session (with its status and, when done, what was done) and one per unplanned activity; distance in km or mi by the coach settings.
dash.calc('plan_sessions', {
  inputs: ['plan', 'settings_current'],
  fn: (days, settings) => {
    days = days.filter((dd) => isDay(dd.date));
    const imp = pImp(settings);
    const dist = (m) => m ? (imp ? d3.format('.1f')(m / 1609.344) + ' mi' : d3.format('.1f')(m / 1000) + ' km') : '';
    const dur = (s) => { if (!s) return ''; const m = Math.round(s / 60); return m >= 60 ? Math.floor(m / 60) + 'h' + String(m % 60).padStart(2, '0') : m + ' min'; };
    const both = (s, m) => [dur(s), dist(m)].filter(Boolean).join(' · ');
    const out = [];
    days.forEach((dd) => {
      const date = String(dd.date).slice(0, 10), week = iso(d3.utcMonday.floor(pday(date)));
      pList(dd.sessions).forEach((s, i) => {
        const t = s.target || {}, a = s.actual;
        out.push({ key: date + '-s' + (s.id ?? i), date, week, kind: 'session', order: i, title: s.title || '', sport: s.sport || 'other', intensity: s.intensity || '',
                   status: s.status || 'planned', planned_label: both(t.duration_s, t.distance_m), planned_m: FOOT.includes(s.sport) ? (t.distance_m || 0) : 0,
                   actual_label: a ? both(a.duration_s, a.distance_m) : '', actual_m: a && FOOT.includes(s.sport) ? (a.distance_m || 0) : 0 });
      });
      pList(dd.unplanned).forEach((u, i) => {
        out.push({ key: date + '-a' + (u.activity_id ?? i), date, week, kind: 'unplanned', order: 100 + i, title: ACT_NAMES[u.sport] || String(u.type || 'Activity').replace(/_/g, ' '), sport: u.sport || 'other', intensity: '',
                   status: 'unplanned', planned_label: '', planned_m: 0, actual_label: both(u.duration_s, u.distance_m), actual_m: FOOT.includes(u.sport) ? (u.distance_m || 0) : 0 });
      });
    });
    return out;
  },
});

// For each week (Monday to Sunday) of the plan rows: the sum of the distance targets of its running sessions, and the running distance done in them and in unplanned runs.
dash.calc('plan_weeks', {
  inputs: ['plan_sessions', 'settings_current'],
  fn: (rows, settings) => {
    const imp = pImp(settings);
    const dist = (m) => imp ? d3.format('.1f')(m / 1609.344) + ' mi' : d3.format('.1f')(m / 1000) + ' km';
    return d3.groups(rows, (r) => r.week).sort((a, b) => d3.ascending(a[0], b[0])).map(([week, rs]) => {
      const end = iso(d3.utcDay.offset(pday(week), 6));
      const planned = d3.sum(rs, (r) => r.planned_m), done = d3.sum(rs, (r) => r.actual_m);
      return { week, week_label: 'W' + d3.utcFormat('%V')(pday(week)), range_label: d3.utcFormat('%-d %b')(pday(week)) + ' - ' + d3.utcFormat('%-d %b')(pday(end)),
               planned_m: planned, planned_label: dist(planned), done_m: done, done_label: dist(done) };
    });
  },
});
const SHADE = { easy: 45, moderate: 75, hard: 100 };
// The plan shows one week at a time: 0 is the current week, up to 4 weeks ahead.
const planNav = { i: 0 };
const PLAN_WHEN = ['this week', 'next week', 'in 2 weeks', 'in 3 weeks', 'in 4 weeks'];
document.querySelectorAll('[data-week-step]').forEach((b) => b.addEventListener('click', () => {
  planNav.i = Math.max(0, Math.min(PLAN_WHEN.length - 1, planNav.i + Number(b.dataset.weekStep)));
  dash.draw('plan-when');
  dash.draw('plan-weeks');
}));
// Written only when it changes, so the polite live region on the heading speaks only on a week change.
dash.draw('plan-when', (el) => { const t = PLAN_WHEN[planNav.i]; if (el.textContent !== t) el.textContent = t; });
dash.onData(() => {
  const S = dash.data('plan_sessions');
  document.querySelectorAll('#plan-empty').forEach((p) => { p.hidden = !(S.status === 'ok' && !S.data.length); });
});
dash.draw('plan-weeks', (el) => {
  const S = dash.data('plan_sessions'), W = dash.data('plan_weeks'), B = dash.data('plan_blocks');
  if (S.status === 'error' || W.status === 'error') { el.replaceChildren(Object.assign(document.createElement('div'), { className: 'tl-fail', textContent: 'Failed to load' })); return; }
  const wt = document.querySelector('#week-tpl'), dt = document.querySelector('#day-tpl'), ct = document.querySelector('#chip-tpl'), stt = document.querySelector('#status-tpl');
  const blocks = B.status === 'ok' ? B.data : [];
  if (S.status !== 'ok' || W.status !== 'ok' || !wt || !dt || !ct) { el.textContent = '-'; return; }
  const n = new Date(), today = `${n.getFullYear()}-${String(n.getMonth() + 1).padStart(2, '0')}-${String(n.getDate()).padStart(2, '0')}`;
  const fmt = d3.utcFormat('%Y-%m-%d'), monday = d3.utcMonday.floor(new Date(today + 'T00:00:00Z'));
  const byDate = d3.group(S.data, (r) => r.date);
  const weekRow = new Map(W.data.map((w) => [w.week, w]));
  const fill = (node, row) => node.querySelectorAll('[data-f]').forEach((x) => {
    const f = x.dataset.f, v = row[f];
    x.textContent = v == null ? '' : String(v);
  });
  const weeks = [fmt(d3.utcWeek.offset(monday, planNav.i))];
  el.replaceChildren(...weeks.map((wk) => {
    const card = wt.content.firstElementChild.cloneNode(true);
    card.id = 'plan-' + wk;
    const wd = new Date(wk + 'T00:00:00Z'), wend = fmt(d3.utcDay.offset(wd, 6));
    const w = weekRow.get(wk);
    if (w) fill(card.querySelector('.tl-week-head'), w);
    else card.querySelectorAll('.tl-week-head [data-f]').forEach((x) => { x.textContent = x.dataset.f === 'week_label' ? 'W' + d3.utcFormat('%V')(wd) : x.dataset.f === 'range_label' ? d3.utcFormat('%-d %b')(wd) + ' - ' + d3.utcFormat('%-d %b')(d3.utcDay.offset(wd, 6)) : ''; });
    const tr = card.querySelector('[data-c="totals-row"]');
    if (tr) tr.hidden = !(w && (w.planned_m > 0 || w.done_m > 0));
    const dr = card.querySelector('[data-c="done-row"]');
    if (dr) dr.hidden = !(w && w.done_m > 0);
    const blk = blocks.find((x) => String(x.start) <= wk && wk <= String(x.end)) || blocks.find((x) => String(x.start) <= wend && wend <= String(x.end));
    const br = card.querySelector('[data-c="block-row"]'), bn = card.querySelector('[data-c="block"]');
    if (br) br.hidden = !blk;
    if (bn && blk) bn.textContent = blk.name;
    const daysBox = card.querySelector('.tl-days');
    d3.range(7).forEach((k) => {
      const date = fmt(d3.utcDay.offset(new Date(wk + 'T00:00:00Z'), k));
      const cell = dt.content.firstElementChild.cloneNode(true);
      if (date === today) cell.classList.add('tl-today');
      if (date < today) cell.classList.add('tl-past');
      const name = cell.querySelector('[data-f="day_label"]');
      if (name) name.textContent = d3.utcFormat('%a %-d')(new Date(date + 'T00:00:00Z'));
      const items = (byDate.get(date) || []).slice().sort((a, b) => a.order - b.order);
      const none = cell.querySelector('.tl-day-none');
      if (none) none.hidden = items.length > 0;
      const box = cell.querySelector('.tl-day-items');
      items.forEach((r) => {
        const chip = ct.content.firstElementChild.cloneNode(true);
        fill(chip, r);
        const color = r.sport === 'running' ? dash.colors[0] : dash.colors[1];
        chip.style.borderLeftColor = r.intensity === 'rest' ? 'var(--color-border-line)' : `color-mix(in srgb, ${color} ${SHADE[r.intensity] || 60}%, transparent)`;
        if (r.kind === 'unplanned') chip.style.borderLeftStyle = 'dashed';
        const ar = chip.querySelector('[data-c="actual-row"]');
        if (ar) ar.hidden = !r.actual_label;
        const pl = chip.querySelector('[data-f="planned_label"]');
        if (pl) pl.hidden = !r.planned_label;
        const st = chip.querySelector('[data-c="status"]');
        const word = stt ? [...stt.content.children].find((x) => x.dataset.status === r.status) : null;
        if (st) { if (word) st.replaceWith(word.cloneNode(true)); else st.hidden = true; }
        if (box) box.append(chip);
      });
      if (daysBox) daysBox.append(cell);
    });
    return card;
  }));
});

// --- the header and the messages under it -----------------------------------------------------

const localDay = d3.timeFormat('%a %-d %b'), clock = d3.timeFormat('%H:%M');
const dayAndTime = (t) => `${localDay(t)} ${clock(t)}`;
window.TL.dayAndTime = dayAndTime;
// The oldest time among sections' meta, or null. A stale section without rows never loaded: its time says nothing.
const oldest = (metas) => d3.min(metas.filter((m) => !(m.stale && m.empty)).map((m) => new Date(typeof m.generated === 'string' ? m.generated : NaN)).filter((t) => !Number.isNaN(+t))) || null;
window.TL.oldest = oldest;

document.querySelector('#refresh-button').addEventListener('click', () => dash.refresh());
dash.onData(() => {
  const s = dash.state(), at = oldest(Object.values(s.sections || {}));
  const el = document.querySelector('#as-of'), button = document.querySelector('#refresh-button');
  const failed = s.reachable === false, lead = s.offline ? 'Offline' : 'No new data'; // an error is an answer too
  const when = at && (at.toDateString() === new Date().toDateString() ? clock(at) : dayAndTime(at));
  el.hidden = !at && !failed;
  if (failed) el.textContent = at ? `${lead}, data as of ${when}` : lead;
  else if (at) el.textContent = `Data as of ${when}` + (s.reachable === null ? ', asking the computer for newer' : '');
  button.disabled = s.refreshing;
  button.textContent = s.refreshing ? 'Refreshing...' : 'Refresh';
});

// A command of a hint, to copy into a terminal; the page never runs it.
const commandOf = (hint) => (typeof hint === 'string' && /`([^`]+)`/.exec(hint) || [])[1];
const commandRow = (command) => {
  const row = Object.assign(document.createElement('div'), { className: 'tl-command' });
  const code = Object.assign(document.createElement('code'), { textContent: command });
  const copy = Object.assign(document.createElement('button'), { type: 'button', className: 'tl-btn', textContent: 'Copy' });
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(command);
      copy.textContent = 'Copied';
    } catch { getSelection().selectAllChildren(code); }
  });
  row.append(code, copy);
  return row;
};
let messagesNow = '';
dash.onData(() => {
  const s = dash.state(), out = []; // [class, text, command]
  if (s.sections && !Object.keys(s.sections).length) out.push(['', 'The latest export has no data.']);
  if (!s.sections && s.reachable === false) out.push(['', 'No data on this phone yet.']);
  if (!s.sections && 'bundle' in s && !s.bundle) out.push(['', 'No data yet: the first export is on its way.']);
  if (s.send_notes.settings) out.push(['tl-pending', `${waitsWhere('settings') ? 'Settings are not sent yet.' : 'Settings wait on this phone.'} ${s.send_notes.settings} Trying again.`]);
  if (s.send_notes.request) out.push(['tl-pending', `${waitsWhere('request') ? 'Changes are not sent yet.' : 'Changes wait on this phone.'} ${s.send_notes.request} Trying again.`]);
  const lost = s.held.filter((r) => !r.kept && !r.discarded).length;
  if (lost) out.push(['tl-bad', `This browser could not store ${lost === 1 ? 'a change' : lost + ' changes'}: lost if you close the page before the computer has ${lost === 1 ? 'it' : 'them'}.`]);
  if (s.discard_note) out.push(['tl-bad', s.discard_note]);
  if (s.note && !s.send_notes.settings && !s.send_notes.request) out.push(['', s.note + ' Trying again.']);
  if (s.bundle_note) out.push(['', s.bundle_note + ' Trying again.']);
  if (s.storage_error) out.push(['tl-bad', String(s.storage_error)]);
  const told = new Set(); // an expired login fails every step in the same words
  (s.errors || []).forEach((e) => {
    const row = ['tl-bad', String(e.message), commandOf(e.hint)], key = JSON.stringify(row);
    if (!told.has(key)) out.push(row);
    told.add(key);
  });
  // refused requests of activities that have no card
  const C = dash.data('carousel'), names = shoeNames(), ids = new Set(C.status === 'ok' ? C.data.map((a) => a.id) : []);
  if (C.status !== 'loading') refusedReqs().filter((r) => !isWeight(r) && !ids.has(String(r.params.activity_id))).forEach((r) => out.push(['tl-bad', refusedLine(r, names).textContent]));
  if (JSON.stringify(out) === messagesNow) return; // announced once, and a copied command keeps its button
  messagesNow = JSON.stringify(out);
  const box = document.querySelector('#messages');
  box.hidden = !out.length;
  box.replaceChildren(...out.flatMap(([cls, text, command]) => [line(text, cls), ...(command ? [commandRow(command)] : [])]));
});

// What waits on this phone, while the computer does not take it: each change with its time and a way to discard it.
let waitingNow = '';
dash.onData(() => {
  const s = dash.state(), names = shoeNames(), box = document.querySelector('#waiting');
  const C = dash.data('carousel'), acts = new Map(C.status === 'ok' ? C.data.map((a) => [a.id, a.name]) : []);
  const show = s.held.length && (!s.reachable || s.send_notes.settings || s.send_notes.request || s.held.some((r) => !r.kind || !r.kept || r.discarded));
  const rows = !show ? [] : s.held.map((r) => {
    const params = typeof r.body.params === 'object' && r.body.params !== null ? r.body.params : {}, at = new Date(r.body.at);
    const what = r.kind === 'settings' ? describeSettings(r.body) || 'a change' : r.kind ? describe({ op: r.body.op, params }, names) : 'a change of another version of this page';
    const of = r.kind === 'request' ? acts.get(String(params.activity_id)) : null;
    return { id: r.id, discarded: !!r.discarded, text: [what + (of ? ', ' + of : ''), ...(Number.isNaN(+at) ? [] : [dayAndTime(at)])].join(' \u00b7 ') };
  });
  if (JSON.stringify(rows) === waitingNow) return; // a button keeps its place under the finger
  waitingNow = JSON.stringify(rows);
  const n = rows.filter((r) => !r.discarded).length;
  box.hidden = !rows.length;
  box.replaceChildren(...(n ? [line(`${n === 1 ? '1 change waits' : n + ' changes wait'} ${s.held.some((r) => !r.kept) ? 'to be sent' : 'on this phone'}:`, '')] : []), ...rows.map((r) => {
    if (r.discarded) return line(`Discarded while it was being sent, the computer may have it: ${r.text}`, 'tl-pending');
    const row = Object.assign(document.createElement('div'), { className: 'tl-wait' });
    const button = Object.assign(document.createElement('button'), { type: 'button', className: 'tl-btn', textContent: 'Discard' });
    button.addEventListener('click', () => {
      if (!confirm(`Discard this change for good? ${r.text}`)) return;
      button.disabled = true;
      dash.discard(r.id).then(() => { button.disabled = false; });
    });
    row.append(line(r.text, ''), button);
    return row;
  }));
});
