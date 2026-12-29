// The page's parts in the order of the recipe's `layout`, and the views a recipe adds: `line`, `bar` and `table`.
(() => {
  'use strict';

  const { isDay, oldest, dayAndTime } = window.TL;
  const box = document.querySelector('#parts');
  const builtIn = new Map([...box.querySelectorAll('[data-part]')].map((el) => [el.dataset.part, el]));
  const DRAWINGS = { line: drawChart, bar: drawChart, table: drawTable };
  const html = (tag, className, text) => Object.assign(document.createElement(tag), { className, textContent: text ?? '' });

  // --- one view -------------------------------------------------------------------------------

  // Null for an item this page cannot draw.
  function makeView(item, i) {
    const columns = item.view === 'table' ? item.columns : item.y;
    if (!Object.hasOwn(DRAWINGS, item.view) || typeof item.dataset !== 'string' || !Array.isArray(columns)) return null;
    const el = html('section', 'tl-sec');
    el.dataset.needs = item.dataset;
    const drawing = html('div', 'tl-chart', '-');
    drawing.dataset.draw = `view-${i}`;
    const stale = html('p', 'tl-small');
    stale.dataset.stale = item.dataset;
    stale.hidden = true;
    el.append(html('h2', 'tl-h2', String(item.title)), drawing, stale);
    dash.draw(`view-${i}`, (target) => {
      const d = dash.rows(item.dataset);
      if (d.status !== 'ok') { target.textContent = '-'; return; }
      DRAWINGS[item.view](target, item, d.data);
    });
    return el;
  }

  const fmtNumber = (v) => (Number.isInteger(v) ? String(v) : d3.format('.2~f')(v));
  const show = (v) => (v == null ? '' : typeof v === 'number' ? fmtNumber(v) : typeof v === 'object' ? JSON.stringify(v) : String(v));

  function drawTable(el, item, rows) {
    if (!rows.length) { el.textContent = 'No data yet'; return; }
    const numeric = new Set(item.columns.filter((c) => rows.every((r) => r[c] == null || typeof r[c] === 'number')));
    const wrap = d3.create('div').attr('class', 'tl-table').attr('tabindex', 0);
    const table = wrap.append('table');
    const cells = (row, tag, value) => row.selectAll(tag).data(item.columns).join(tag).attr('class', (c) => (numeric.has(c) ? 'tl-num' : null)).text(value);
    cells(table.append('thead').append('tr'), 'th', (c) => String(c));
    table.append('tbody').selectAll('tr').data(rows).join('tr').each(function (r) { cells(d3.select(this), 'td', (c) => show(r[c])); });
    el.replaceChildren(wrap.node());
  }

  // Where the rows stand on x: days (a time of day is kept), numbers, or names in the order they come.
  function xScale(rows, x) {
    const values = rows.map((r) => r[x]);
    if (values.every(isDay)) {
      const at = (v) => { const t = Date.parse(v.slice(0, 19).replace(' ', 'T') + (v.length > 10 ? 'Z' : '')); return Number.isNaN(t) ? Date.parse(v.slice(0, 10)) : t; };
      return { at, make: d3.scaleUtc, step: 86400e3, label: (v) => d3.utcFormat('%a %-d %b')(at(v)), ticks: (axis, n) => axis.ticks(n).tickFormat(d3.utcFormat('%-d %b')) };
    }
    if (values.every(Number.isFinite)) return { at: (v) => v, make: d3.scaleLinear, step: 1, label: show, ticks: (axis, n) => axis.ticks(n) };
    const names = [...new Set(values.map(show))];
    const short = (s) => (s.length > 12 ? s.slice(0, 11) + '.' : s);
    return { at: (v) => names.indexOf(show(v)), make: d3.scaleLinear, step: 1, label: show,
             ticks: (axis, n) => axis.tickValues(d3.range(0, names.length, Math.ceil(names.length / n))).tickFormat((i) => short(names[i])) };
  }

  function drawChart(el, item, all) {
    const bars = item.view === 'bar', ys = item.y, height = 240, bottom = height - 28;
    const rows = all.filter((r) => r[item.x] != null && ys.some((y) => Number.isFinite(r[y])));
    if (!rows.length) { el.textContent = 'No data yet'; return; }
    const scale = xScale(rows, item.x);
    const points = rows.map((r) => ({ r, at: scale.at(r[item.x]) })).sort((a, b) => a.at - b.at);
    const spots = [...new Set(points.map((p) => p.at))];
    const step = d3.min(d3.pairs(spots), ([a, b]) => b - a) || scale.step;
    const width = Math.max(240, el.clientWidth || 600);

    let [lo, hi] = d3.extent(points.flatMap((p) => ys.map((y) => p.r[y]).filter(Number.isFinite)));
    if (bars) { lo = Math.min(0, lo); hi = Math.max(0, hi); if (lo === hi) hi = 1; } else { const pad = (hi - lo) * 0.1 || 1; lo -= pad; hi += pad; }
    const y = d3.scaleLinear().domain([lo, hi]).nice().range([bottom, 8]);
    const svg = d3.create('svg').attr('viewBox', `0 0 ${width} ${height}`).attr('width', '100%').attr('role', 'img').attr('aria-label', String(item.title));
    const legend = ys.length > 1 ? [html('div', 'tl-legend')] : [];
    legend.forEach((l) => l.append(...ys.map((c, i) => {
      const key = html('span', 'tl-key'), mark = html('span', bars ? 'tl-sw' : 'tl-ln');
      mark.style[bars ? 'background' : 'borderColor'] = dash.colors[i];
      key.append(mark, String(c));
      return key;
    })));
    const plot = html('div', '');
    plot.style.position = 'relative';
    const tip = html('div', 'tl-tip');
    tip.hidden = true;
    plot.append(svg.node(), tip);
    el.replaceChildren(...legend, plot); // before the axis: its labels are measured as drawn

    const axis = svg.append('g').call(d3.axisLeft(y).ticks(5));
    const left = Math.ceil(d3.max(axis.selectAll('text').nodes(), (n) => n.getComputedTextLength()) || 24) + 12;
    axis.attr('transform', `translate(${left},0)`).call(d3.axisLeft(y).ticks(5).tickSize(-(width - left - 8))).call((g) => g.select('.domain').remove());
    const pad = bars || spots.length === 1 ? step / 2 : 0;
    const x = scale.make().domain([spots[0] - pad, spots[spots.length - 1] + pad]).range([left, width - 12]);
    svg.append('g').attr('transform', `translate(0,${bottom})`).call(scale.ticks(d3.axisBottom(x), width < 500 ? 4 : 8).tickSizeOuter(0));

    ys.forEach((c, i) => {
      const own = points.filter((p) => Number.isFinite(p.r[c])), color = dash.colors[i];
      if (bars) {
        const slot = Math.max(1, ((x(spots[0] + step) - x(spots[0])) * 0.8) / ys.length), gap = slot > 6 ? 2 : 0;
        svg.append('g').selectAll('rect').data(own).join('rect').attr('x', (p) => x(p.at) + slot * (i - ys.length / 2) + gap / 2).attr('width', slot - gap)
          .attr('y', (p) => y(Math.max(0, p.r[c]))).attr('height', (p) => Math.abs(y(p.r[c]) - y(0))).attr('rx', Math.min(2, slot / 4)).style('fill', color);
      } else {
        svg.append('path').attr('d', d3.line().x((p) => x(p.at)).y((p) => y(p.r[c]))(own)).style('fill', 'none').style('stroke', color).style('stroke-width', 2);
        if (own.length <= 40) svg.append('g').selectAll('circle').data(own).join('circle').attr('cx', (p) => x(p.at)).attr('cy', (p) => y(p.r[c])).attr('r', 3).style('fill', color);
      }
    });

    const mark = svg.append('line').attr('y1', 8).attr('y2', bottom).style('stroke', 'var(--cds-chart-reference)').style('display', 'none');
    svg.append('rect').attr('x', left).attr('width', width - left - 8).attr('height', bottom).style('fill', 'transparent')
      .on('pointermove', (ev) => {
        const p = points[d3.leastIndex(points, (q) => Math.abs(x(q.at) - d3.pointer(ev)[0]))];
        mark.style('display', null).attr('x1', x(p.at)).attr('x2', x(p.at));
        tip.replaceChildren(html('div', 'tl-tip-h', scale.label(p.r[item.x])), ...ys.map((c) => html('div', '', `${c}: ${show(p.r[c]) || '-'}`)));
        tip.hidden = false;
        const k = plot.clientWidth / width, at = x(p.at) * k;
        tip.style.left = `${Math.max(0, at + 10 + tip.offsetWidth > plot.clientWidth ? at - tip.offsetWidth - 10 : at + 10)}px`;
        tip.style.top = '8px';
      })
      .on('pointerleave', () => { tip.hidden = true; mark.style('display', 'none'); });
  }

  // --- the layout -----------------------------------------------------------------------------

  let laidOut = null, added = [];

  function layOut(layout) {
    added.forEach((el) => el.remove());
    added = [];
    const order = [];
    (layout || [...builtIn.keys()]).forEach((item, i) => {
      if (typeof item === 'string') {
        if (builtIn.has(item) && !order.includes(builtIn.get(item))) order.push(builtIn.get(item));
      } else if (typeof item === 'object' && item !== null) {
        const el = makeView(item, i);
        if (el) { added.push(el); order.push(el); }
      }
    });
    builtIn.forEach((el) => { el.dataset.listed = order.includes(el); });
    box.append(...order);
  }

  const ids = (list) => list.split(' ');

  dash.onData(() => {
    const { layout, sections } = dash.state();
    const key = JSON.stringify(layout);
    if (key !== laidOut) { laidOut = key; layOut(layout); }
    document.querySelectorAll('[data-needs]').forEach((el) => {
      el.hidden = el.dataset.listed === 'false' || ids(el.dataset.needs).every((id) => dash.rows(id).status === 'missing');
    });
    document.querySelectorAll('[data-stale]').forEach((el) => {
      const metas = ids(el.dataset.stale).map((id) => (sections || {})[id]); // the first is the one the part is about
      const old = oldest(metas.filter((m) => m && m.stale)), none = !old && metas[0] && metas[0].stale && metas[0].empty;
      el.hidden = !old && !none;
      if (!el.hidden) el.textContent = old ? 'Data from ' + dayAndTime(old) : 'No data';
    });
  });
})();
