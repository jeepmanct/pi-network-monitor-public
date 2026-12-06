// Pi Network Monitor: iPhone home screen widget for the Scriptable app.
// Copy it from widget.html on the monitor, which fills in the address below. It only reads.
const HOST = "__NETMON_HOST__";                 // the monitor's Tailscale name
const API = `https://${HOST}:8443`;
const DASHBOARD = `https://${HOST}/glance.html`;
const HOURS = 6;                                // length of the strip
const STALE_MIN = 15;                           // readings older than this are not shown as the present state

const GREEN = new Color("#2fbf4a"), RED = new Color("#ff5c5c"), AMBER = new Color("#f0a81e"), GREY = new Color("#55606e");
const WHITE = new Color("#ffffff"), SOFT = new Color("#aab4c0"), BACK = new Color("#0d1b2a");

async function get(path) {
  const r = new Request(API + path);
  r.timeoutInterval = 15;
  const body = await r.loadJSON();
  if (r.response.statusCode !== 200) throw new Error(`HTTP ${r.response.statusCode}`);
  return body;
}

const files = FileManager.local();
const saved = files.joinPath(files.documentsDirectory(), "netmon-widget.json");

async function read() {
  const [status, day, outages, conn] = await Promise.all([
    get("/report/status"), get("/integrations/homeassistant"), get("/report/outages?days=1"), get(`/report/connectivity?days=${HOURS / 24}`)]);
  return {
    at: Date.now(), up: status.up, latency: status.latency_ms, downSince: status.down_since || null,
    cause: (status.diagnosis && status.diagnosis.label) || null, place: day.location || "Network",
    outages: outages.outages.length, downSeconds: outages.outages.reduce((a, o) => a + o.duration_seconds, 0),
    step: conn.step_min, buckets: conn.buckets,
  };
}

function span(seconds) {
  const m = Math.round(seconds / 60);
  if (seconds < 60) return `${Math.round(seconds)} s`;
  return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
}

// When the Pi last recorded anything (the start of its newest bucket), or null if the whole strip is empty.
const newest = d => d.buckets.length ? Date.parse(d.buckets[d.buckets.length - 1].t) : null;

function headline(d, reachable) {
  if (!reachable) return { text: "Can't reach monitor", color: GREY, detail: d ? `Last seen ${d.up === false ? "DOWN" : "up"}, ${span((Date.now() - d.at) / 1000)} ago` : "Is Tailscale on?" };
  const last = newest(d);
  if (d.up == null || last == null || Date.now() - last > STALE_MIN * 60000) return { text: "No recent readings", color: GREY, detail: "The monitor answers but is not recording" };
  if (d.up === false) {
    const how = d.downSince ? `for ${span((Date.now() - Date.parse(d.downSince)) / 1000)}` : "";
    return { text: "Internet DOWN", color: RED, detail: [how, d.cause].filter(Boolean).join(" · ") };
  }
  return { text: "Internet up", color: GREEN, detail: d.latency == null ? "" : `${Math.round(d.latency)} ms latency` };
}

function strip(d) {
  const width = 600, height = 36, count = Math.round(HOURS * 60 / d.step), step = d.step * 60000;
  const draw = new DrawContext();
  draw.size = new Size(width, height);
  draw.opaque = false;
  draw.respectScreenScale = true;
  const end = Math.floor(Date.now() / step) * step;
  const byTime = new Map(d.buckets.map(b => [Math.floor(Date.parse(b.t) / step) * step, b]));
  for (let i = 0; i < count; i++) {
    const b = byTime.get(end - (count - 1 - i) * step);
    draw.setFillColor(!b || b.up == null ? GREY : b.up < 1 ? RED : b.loss > 2 ? AMBER : GREEN);
    draw.fillRect(new Rect(i * width / count, 0, Math.max(1, width / count - 1), height));
  }
  return draw.getImage();
}

function text(stack, value, size, color, bold) {
  const t = stack.addText(value);
  t.font = bold ? Font.boldSystemFont(size) : Font.systemFont(size);
  t.textColor = color;
  t.lineLimit = 1;
  t.minimumScaleFactor = 0.6;
  return t;
}

function build(d, reachable, small) {
  const w = new ListWidget(), h = headline(d, reachable);
  w.backgroundColor = BACK;
  w.url = DASHBOARD;
  w.refreshAfterDate = new Date(Date.now() + 5 * 60000);     // a request: iOS decides when it really refreshes
  w.setPadding(12, 14, 12, 14);
  text(w, d ? d.place : "Network monitor", 11, SOFT);
  text(w, h.text, small ? 18 : 24, h.color, true);
  if (h.detail) text(w, h.detail, 12, WHITE);
  w.addSpacer();
  if (d) {
    const count = `${d.outages} outage${d.outages === 1 ? "" : "s"}`;
    text(w, `${count}${d.outages ? `, ${span(d.downSeconds)}` : ""} (24 h)`, 12, WHITE);
    if (reachable && !small) {
      w.addSpacer(5);
      const image = w.addImage(strip(d));
      image.imageSize = new Size(300, 18);
      text(w, `Last ${HOURS} hours`, 9, SOFT);
    }
  }
  w.addSpacer(3);
  const when = new Date(d ? d.at : Date.now());
  text(w, `${reachable ? "Updated" : d ? "Last reading" : "Tried"} ${when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`, 9, SOFT);
  return w;
}

let data = null, reachable = false;
try {
  data = await read();
  reachable = true;
  files.writeString(saved, JSON.stringify(data));
} catch (e) {
  console.log(`Could not read the monitor: ${e.message}`);
  try { if (files.fileExists(saved)) data = JSON.parse(files.readString(saved)); } catch (bad) {}
}

const widget = build(data, reachable, config.widgetFamily === "small");
if (config.runsInWidget) Script.setWidget(widget);
else await widget.presentMedium();
Script.complete();
