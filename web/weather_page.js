// The maps, day chart, column charts and controls shared by the Sun and Drops (sun.html) and Rain and Wind (rain.html) pages.
// A page sets PAGE (route, lanes, charts, what to mark on a day), defines draw(), drawMaps() and readings(), and calls wire().
let data = null, days = [], measure = 'drops', chosen = null, request = 0;
const API = `${window.location.protocol}//${window.location.hostname}:${window.NETMON.apiPort}`;
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const $ = id => document.getElementById(id);
const hourName = h => `${h % 12 || 12} ${h % 24 < 12 ? 'AM' : 'PM'}`;
const NONE = 'not recorded';
// Fixed steps, so a square means the same whatever range is chosen: [from, label, strength]. A value belongs to the last step it reaches.
const M = {
  drops: { name: 'Short drops', rate: 'short drops per hour', more: 'came', often: 'as often', unit: '', digits: 1, sum: true,
           one: v => `${v} short drop${v === 1 ? '' : 's'}`, steps: [[1, '1 to 9', 0.25], [10, '10 to 29', 0.45], [30, '30 to 79', 0.7], [80, '80 or more', 1]] },
  outages: { name: 'Outages', rate: 'outages per hour', more: 'came', often: 'as often', unit: '', digits: 2, sum: true,
             one: v => `${v} outage${v === 1 ? '' : 's'}`, steps: [[1, '1', 0.25], [2, '2 or 3', 0.45], [4, '4 to 6', 0.7], [7, '7 or more', 1]] },
  loss: { name: 'Packet loss', rate: 'average packet loss', more: 'was', often: 'as high', unit: '%', digits: 1, sum: false,
          one: v => `${+v.toFixed(1)}% packet loss`, steps: [[0.01, 'under 2%', 0.25], [2, '2 to 10%', 0.45], [10, '10 to 25%', 0.7], [25, '25% or more', 1]] }
};
const inches = v => v < 0.005 ? 'under 0.01 in' : `${v.toFixed(2)} in`;
const RAIN = { name: 'Rain', sum: true, one: v => v > 0 ? `${inches(v)} of rain` : 'No rain' };
const WIND = { name: 'Wind', one: v => `${Math.round(v)} mph wind` };
const show = (v, m = M[measure]) => v == null ? '–' : v.toFixed(m.digits) + m.unit;
const widthOf = (id, most = 1360) => Math.max(280, Math.min(most, $(id).clientWidth || 700));
const dayKey = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
function byDay() {                                       // the quarter hours, grouped into local days and hours
  const s = data.slots, map = new Map();
  s.t.forEach((t, i) => {
    const d = new Date(t * 1000), key = dayKey(d);
    if (!map.has(key)) map.set(key, { key, label: d.toLocaleDateString([], { month: 'short', day: 'numeric' }), long: d.toLocaleDateString([], { weekday: 'long', month: 'long', day: 'numeric' }), slots: [], hours: Array.from({ length: 24 }, () => []) });
    const slot = { q: d.getHours() * 4 + Math.floor(d.getMinutes() / 15), ...Object.fromEntries(Object.keys(s).map(k => [k, s[k][i]])),
      rain: s.rain[i] == null ? null : s.rain[i] / 25.4, wind: s.wind[i] == null ? null : s.wind[i] * 0.6214, gust: s.gust?.[i] == null ? null : s.gust[i] * 0.6214 };      // inches, mph
    map.get(key).slots.push(slot); map.get(key).hours[d.getHours()].push(slot);
  });
  return [...map.values()];
}
function hourValue(slots, key, sum) {
  const v = slots.map(s => s[key]).filter(x => x != null);
  return v.length ? v.reduce((a, b) => a + b, 0) / (sum ? 1 : v.length) : null;
}
const step = (kind, v) => { let hit = null; for (const s of kind.steps) if (v >= s[0]) hit = s; return hit; };
function heatmap(kind, key, colour) {
  const box = Math.max(280, $('maps').clientWidth || 1000), cols = Math.max(1, Math.min(3, Math.floor((box + 18) / 348)));
  const W = Math.floor((box - (cols - 1) * 18) / cols), L = 46, T = 16, RH = days.length > 45 ? 11 : 17, cw = (W - L) / 24;
  const switched = data.earlier_included ? dayKey(new Date(data.earlier_until * 1000)) : null;
  let s = `<svg viewBox="0 0 ${W} ${T + days.length * RH + 2}" role="img" aria-label="${kind.name} by day and hour"><g>`;
  for (let h = 0; h < 24; h += 6) s += `<text x="${L + h * cw}" y="11">${hourName(h)}</text>`;
  [...days].reverse().forEach((d, i) => {
    const y = T + i * RH;
    if (RH > 12 || i % 2 === 0) s += `<text x="${L - 6}" y="${y + RH - 4}" text-anchor="end">${esc(d.label)}</text>`;
    d.hours.forEach((slots, h) => {
      const v = hourValue(slots, key, kind.sum);
      if (v == null) return;
      const st = step(kind, v);
      s += `<rect class="cell${st ? '' : ' none'}" data-d="${d.key}" data-h="${h}" ${st ? `style="fill:${colour}" fill-opacity="${st[2]}"` : ''} x="${(L + h * cw + 0.75).toFixed(1)}" y="${y + 1}" width="${(cw - 1.5).toFixed(1)}" height="${RH - 2}" rx="2"/>`;
      if (kind.flag && slots.some(kind.flag)) s += `<circle class="flag" cx="${(L + (h + 0.5) * cw).toFixed(1)}" cy="${y + RH / 2}" r="${RH > 12 ? 2 : 1.6}"/>`;
    });
    if (d.key === switched) s += `<line class="switch" x1="0" x2="${W}" y1="${y + RH}" y2="${y + RH}"/>`;
    if (d.key === chosen) s += `<rect class="mark" x="${L - 1}" y="${y}" width="${W - L}" height="${RH}" rx="3"/>`;
  });
  const none = kind.steps[0][0] === 0 ? '' : `<span><i style="background:var(--gridline)"></i>none</span>`;
  return `<div><h3>${kind.name}</h3>${s}</g><rect class="mark at" width="${cw.toFixed(1)}" height="${RH}" rx="3" data-l="${L}" data-t="${T}" data-cw="${cw}" data-rh="${RH}" visibility="hidden"/></svg>
    <div class="key">${none}${kind.steps.map(x => `<span><i style="background:${colour};opacity:${x[2]}"></i>${x[1]}</span>`).join('')}${kind.flag && days.some(d => d.slots.some(kind.flag)) ? '<span><svg viewBox="0 0 10 10" aria-hidden="true"><circle class="flag" cx="5" cy="5" r="2.5"/></svg>' + kind.flagName + '</span>' : ''}</div></div>`;
}
function pointAt(day, h) {                               // the same square is outlined on all three maps
  const row = days.length - 1 - days.findIndex(d => d.key === day);
  document.querySelectorAll('#maps .at').forEach(r => {
    if (day == null) return r.setAttribute('visibility', 'hidden');
    r.setAttribute('x', +r.dataset.l + h * r.dataset.cw); r.setAttribute('y', +r.dataset.t + row * r.dataset.rh); r.setAttribute('visibility', 'visible');
  });
}
function tip(e, title, lines) {
  const t = $('tip');
  t.innerHTML = `<strong>${esc(title)}</strong>${lines.map(l => `<div>${esc(l)}</div>`).join('')}`;
  t.hidden = false;
  const r = t.getBoundingClientRect();
  t.style.left = `${Math.max(6, Math.min(e.clientX + 14, innerWidth - r.width - 6))}px`;
  t.style.top = `${e.clientY + 18 + r.height > innerHeight ? Math.max(6, e.clientY - r.height - 12) : e.clientY + 18}px`;
}
function niceTop(v) { if (!(v > 0)) return 1; const p = 10 ** Math.floor(Math.log10(v)); return [1, 1.2, 1.5, 2, 3, 4, 5, 6, 8, 10].find(x => x * p >= v * 0.999) * p; }
const short = v => +v.toPrecision(3);

// "8 to 10 AM, 4 PM": the hours that hold any of these quarter hours
function hourList(slots) {
  const runs = [];
  [...new Set(slots.map(o => Math.floor(o.q / 4)))].forEach(h => { const r = runs[runs.length - 1]; if (r && h === r[1]) r[1]++; else runs.push([h, h + 1]); });
  return runs.map(([a, b]) => `${hourName(a)} to ${hourName(b)}`).join(', ');
}
function weatherNote(d) {
  const wet = d.slots.filter(o => o.rain > 0), wind = d.slots.filter(o => o.wind != null), parts = [];
  if (d.slots.some(o => o.rain != null)) parts.push(wet.length ? `${inches(hourValue(d.slots, 'rain', true))} of rain (${hourList(wet)})` : 'no rain');
  if (wind.length) { const top = wind.reduce((a, b) => b.wind > a.wind ? b : a); parts.push(`wind up to ${Math.round(top.wind)} mph (around ${hourName(Math.floor(top.q / 4))})`); }
  return parts.join('; ');
}
const wetMark = d => { const v = hourValue(d.slots, 'rain', true); return v >= 0.1 ? ` · rain ${inches(v)}` : ''; };
function drawDay() {
  const i = days.findIndex(d => d.key === chosen), d = days[i];
  if (!d) return;
  $('dayName').textContent = d.long; $('prev').disabled = i <= 0; $('next').disabled = i >= days.length - 1;
  const W = widthOf('dayChart'), L = 44, R = 6, qw = (W - L - R) / 96, x = q => L + q * qw;
  const lanes = PAGE.lanes;
  let y = 0, s = '';
  const total = lanes.reduce((a, l) => a + l[2] + 24, 0) + 16;
  const dark = [];
  d.slots.filter(o => o.state === 'night').forEach(o => { const last = dark[dark.length - 1]; if (last && last[1] === o.q) last[1]++; else dark.push([o.q, o.q + 1]); });
  dark.forEach(([a, b]) => { s += `<rect x="${x(a).toFixed(1)}" y="0" width="${((b - a) * qw).toFixed(1)}" height="${total - 16}" style="fill:var(--dark)"/>`; });
  if (PAGE.dots) d.slots.filter(PAGE.dots).forEach(o => { s += `<circle class="flag" cx="${(x(o.q) + qw / 2).toFixed(1)}" cy="14" r="2"/>`; });
  $('dayNote').textContent = `Every 15 minutes. Shaded: night.${PAGE.dayNote(d)}`;
  PAGE.dayExtra(d);
  const wx = weatherNote(d); $('wxNote').hidden = !wx; $('wxNote').innerHTML = wx ? `<b>Rain and wind that day:</b> ${esc(wx)}.` : '';
  $('dayPick').innerHTML = [...days].reverse().map(z => `<option value="${z.key}"${z.key === chosen ? ' selected' : ''}>${esc(z.label)}${PAGE.dayMark(z)}</option>`).join('');
  for (const [name, key, h, colour, kind, least = 1] of lanes) {
    const top = y + 18, base = top + h, seen = d.slots.filter(o => o[key] != null);
    // the scale comes from every day shown, so that days can be compared by stepping through them
    const max = key === 'cloud' ? 100 : niceTop(Math.max(...days.flatMap(z => z.slots.map(o => o[key] ?? 0)), least));
    const yy = v => base - h * v / max;
    s += `<text x="${L}" y="${y + 12}" class="val">${name}</text><line class="gl" x1="${L}" x2="${W - R}" y1="${base}" y2="${base}"/><line class="gl" x1="${L}" x2="${W - R}" y1="${top}" y2="${top}"/>
      <text x="${L - 6}" y="${base + 3}" text-anchor="end">0</text><text x="${L - 6}" y="${top + 5}" text-anchor="end">${short(max)}</text>`;
    if (kind === 'area') {
      const runs = [];
      seen.forEach(o => { const last = runs[runs.length - 1]; if (last && o.q - last[last.length - 1].q === 1) last.push(o); else runs.push([o]); });
      runs.forEach(r => {
        const line = r.map(o => `${(x(o.q) + qw / 2).toFixed(1)},${yy(o[key]).toFixed(1)}`);
        s += `<path d="M${(x(r[0].q) + qw / 2).toFixed(1)},${base}L${line.join('L')}L${(x(r[r.length - 1].q) + qw / 2).toFixed(1)},${base}Z" style="fill:${colour}" fill-opacity="0.18"/><path d="M${line.join('L')}" fill="none" style="stroke:${colour}" stroke-width="2" stroke-linejoin="round"/>`;
      });
    } else seen.forEach(o => { if (o[key]) s += `<rect x="${(x(o.q) + 0.5).toFixed(1)}" y="${yy(o[key]).toFixed(1)}" width="${Math.max(1.5, qw - 1).toFixed(1)}" height="${(base - yy(o[key])).toFixed(1)}" style="fill:${colour}" rx="1"/>`; });
    if (key === PAGE.ringsOn) d.slots.filter(PAGE.ring).forEach(o => { s += `<circle class="ring" cx="${(x(o.q) + qw / 2).toFixed(1)}" cy="${yy(o[key]).toFixed(1)}" r="2.6"/>`; });
    y = base + 6;
  }
  for (let h = 0; h <= 24; h += W < 560 ? 6 : 3) s += `<text x="${x(h * 4)}" y="${y + 10}" text-anchor="${h === 0 ? 'start' : h === 24 ? 'end' : 'middle'}">${hourName(h % 24)}</text>`;
  $('dayChart').innerHTML = `<svg viewBox="0 0 ${W} ${y + 16}" role="img" aria-label="${esc(lanes.map(l => l[0]).join(', '))} on ${esc(d.long)}">${s}<line class="cross" id="cross" y1="0" y2="${y}" visibility="hidden"/></svg>`;
  $('dayChart').onpointermove = e => {
    const box = $('dayChart').firstChild.getBoundingClientRect(), q = Math.floor(((e.clientX - box.left) * W / box.width - L) / qw), o = d.slots.find(z => z.q === q);
    $('cross').setAttribute('visibility', o ? 'visible' : 'hidden');
    if (!o) { $('tip').hidden = true; return; }
    $('cross').setAttribute('x1', x(q) + qw / 2); $('cross').setAttribute('x2', x(q) + qw / 2);
    tip(e, new Date(2000, 0, 1, 0, q * 15).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }), readings([o]));
  };
  $('dayChart').onpointerleave = () => { $('cross').setAttribute('visibility', 'hidden'); $('tip').hidden = true; };
}
// groups: [{title, bars: [{label, colour, f: figures}]}]; one scale for all of them, a value on every column
function columns(id, groups, H, values = true) {
  const W = widthOf(id), L = 40, T = 20, gap = 18, n = groups.reduce((a, g) => a + g.bars.length, 0), m = M[measure];
  const max = niceTop(Math.max(...groups.flatMap(g => g.bars.map(b => b.f[measure] ?? 0)))), slot = (W - L - gap * (groups.length - 1)) / n;
  const titled = groups.some(g => g.title && values), base = T + (titled ? 16 : 0) + H, y = v => base - H * v / max;
  let s = '', x = L;
  for (const v of [0, max / 2, max]) s += `<line class="gl" x1="${L}" x2="${W}" y1="${y(v)}" y2="${y(v)}"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${short(v)}${m.unit}</text>`;
  let lines = 1;
  for (const g of groups) {
    const wide = slot * g.bars.length;
    if (values && g.title) s += `<text class="val" x="${x + wide / 2}" y="12" text-anchor="middle">${esc(g.title)}</text>`;
    if (!values) s += `<text x="${x + wide / 2}" y="${base + 14}" text-anchor="middle">${esc(g.title)}</text>`;
    g.bars.forEach((b, i) => {
      const v = b.f[measure], bw = Math.min(values ? 24 : 18, slot - 2), cx = values ? x + slot * (i + 0.5) : x + wide / 2 + (i ? bw / 2 + 1 : -bw / 2 - 1);
      if (v != null) {
        const h = Math.max(base - y(v), v ? 2 : 0), r = Math.min(4, h);
        s += `<path data-tip="${esc(JSON.stringify([`${g.title ? g.title + ', ' : ''}${b.label}`, `${show(v)} ${measure === 'loss' ? 'average loss' : 'per hour'}`, `Over ${b.f.hours} hours${b.f.little_data ? ', too few to rely on' : ''}`]))}" d="M${cx - bw / 2},${base}v${-(h - r)}q0,${-r} ${r},${-r}h${bw - 2 * r}q${r},0 ${r},${r}v${h - r}z" style="fill:${b.colour}" fill-opacity="${b.f.little_data ? 0.4 : 1}"/>`;
        if (values) s += `<text class="val" x="${cx}" y="${y(v) - 5}" text-anchor="middle">${show(v)}</text>`;
      } else if (values) s += `<text x="${cx}" y="${base - 5}" text-anchor="middle">–</text>`;
      if (values) { const words = b.short; lines = Math.max(lines, words.length); words.forEach((w, k) => { s += `<text x="${cx}" y="${base + 14 + k * 13}" text-anchor="middle">${esc(w)}</text>`; }); }
    });
    x += wide + gap;
  }
  $(id).innerHTML = `<svg viewBox="0 0 ${W} ${base + 8 + lines * 13}" role="img" aria-label="${esc(m.rate)}">${s}</svg>`;
}
function wire() {
  $('tiles').onclick = e => { const b = e.target.closest('.tile'); if (!b) return; measure = b.dataset.m; draw(); document.querySelector(`.tile[data-m="${measure}"]`).focus(); };
  const pick = key => { chosen = key; drawMaps(); drawDay(); };
  $('maps').onclick = e => { const c = e.target.closest('.cell'); if (c) { pick(c.dataset.d); $('tip').hidden = true; $('dayCard').scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } };
  $('maps').onpointermove = e => {
    const c = e.target.closest('.cell');
    if (!c) { pointAt(null); $('tip').hidden = true; return; }
    const d = days.find(x => x.key === c.dataset.d), h = +c.dataset.h;
    pointAt(d.key, h); tip(e, `${d.label}, ${hourName(h)}`, readings(d.hours[h]));
  };
  $('maps').onpointerleave = () => { pointAt(null); $('tip').hidden = true; };
  PAGE.charts.forEach(id => {
    $(id).onpointermove = e => { const p = e.target.closest('[data-tip]'); if (!p) { $('tip').hidden = true; return; } const [a, ...b] = JSON.parse(p.dataset.tip); tip(e, a, b); };
    $(id).onpointerleave = () => { $('tip').hidden = true; };
  });
  const move = by => { const d = days[days.findIndex(x => x.key === chosen) + by]; if (d) pick(d.key); };
  $('dayPick').onchange = e => pick(e.target.value); $('prev').onclick = () => move(-1); $('next').onclick = () => move(1);
  $('days').onchange = load; $('conn').onchange = load; $('refresh').onclick = load;
  let timer, was = innerWidth;
  addEventListener('resize', () => { if (innerWidth === was) return; was = innerWidth; clearTimeout(timer); timer = setTimeout(() => { if (data && !$('body').hidden) draw(); }, 150); });
  load();
}
async function load() {
  const mine = ++request;
  $('body').classList.add('busy');
  try {
    const r = await fetch(`${API}/insights/${PAGE.route}?days=${$('days').value}&earlier=${$('conn').value}`), d = await r.json();
    if (mine !== request) return;
    if (!r.ok || !d.slots) throw new Error(d.error || `error ${r.status}`);
    data = d; days = byDay(); $('conn').hidden = !d.earlier_until;
    if (!days.length) { $('msg').textContent = 'No weather readings in this period yet. They are logged every 15 minutes.'; $('body').hidden = true; return; }
    if (!days.some(x => x.key === chosen)) chosen = PAGE.firstDay();
    $('msg').textContent = ''; $('msg').className = ''; $('body').hidden = false;
    draw();
  } catch (e) {
    if (mine === request) { $('msg').textContent = `Could not load: ${e.message}`; $('msg').className = 'err'; }
  } finally { if (mine === request) $('body').classList.remove('busy'); }
}
