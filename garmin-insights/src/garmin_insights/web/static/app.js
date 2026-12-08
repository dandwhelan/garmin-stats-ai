/* =========================================================
   Garmin Health Insights — Frontend app
   ========================================================= */

// Neutralise GFM strikethrough — the model occasionally emits `~~text~~`
// when self-correcting, and a crossed-out span in the chat is confusing.
// Render <del> tokens as plain text instead.
if (typeof marked !== 'undefined' && typeof marked.use === 'function') {
  marked.use({ renderer: { del(text) { return text; } } });
}

// Render model/markdown output safely: the model's text is influenced by
// data it reads (journal notes, activity names), so always sanitize the
// generated HTML before it reaches innerHTML.
function renderMarkdown(md) {
  // Fail closed. If the sanitizer did not load (blocked or cached-out CDN)
  // the old fallback handed raw generated HTML straight to innerHTML —
  // exactly what the comment above says must never happen. Escape instead:
  // the text stays readable, it just loses its formatting.
  if (typeof DOMPurify === 'undefined' || typeof marked === 'undefined') {
    return `<pre class="md-fallback">${escapeHtml(String(md ?? ''))}</pre>`;
  }
  return DOMPurify.sanitize(marked.parse(md));
}

// ---- Theme ----
// The light theme is the default; the island nav's theme button cycles
// light / dark / auto (stored under THEME_KEY, applied to <html data-theme>
// by an inline script in index.html before first paint).
//
// Chart colours throughout this file are written as the original dark-palette
// literals and passed through tc(). Dark theme: returned untouched. Light
// theme: chrome colours (ticks, grid, tooltip, empty cells) map to the light
// tokens and series hues are deepened so lines and fills stay legible on
// white. Hex in -> 6-digit hex out, so callers that append an alpha suffix
// (`color + '22'`) or interpolate gradient stops keep working.
const THEME_KEY = 'garmin-theme';
const isDarkTheme = () => document.documentElement.dataset.theme === 'dark';
const LIGHT_CHROME = {
  '#8892a4': '#5f6877',  // muted text, ticks, legends
  '#2e3350': '#e2e5ea',  // grid lines, tooltip border
  '#e2e8f0': '#14181e',  // primary text, composite line
  '#22263a': '#ffffff',  // tooltip background
  '#1a1d27': '#eceef1',  // empty heatmap / calendar cell
  '#0f1117': '#eceef1',
  '#3b3f4d': '#d6dae0',  // "rest" stress band
  '#3a3f5a': '#cdd2da',
  '#2a2d37': '#e3e6ea',
  '#ffffff': '#14181e',
  '#888888': '#7d8694',
};
const _tcCache = new Map();
function _hex6(h) {
  h = h.slice(1).toLowerCase();
  return '#' + (h.length === 3 ? h.split('').map(c => c + c).join('') : h);
}
function _deepenRgb(r, g, b) {
  r /= 255; g /= 255; b /= 255;
  const mx = Math.max(r, g, b), mn = Math.min(r, g, b);
  let h = 0, sat = 0, l = (mx + mn) / 2;
  if (mx !== mn) {
    const d = mx - mn;
    sat = l > 0.5 ? d / (2 - mx - mn) : d / (mx + mn);
    h = mx === r ? (g - b) / d + (g < b ? 6 : 0) : mx === g ? (b - r) / d + 2 : (r - g) / d + 4;
    h /= 6;
  }
  if (l > 0.46) l = 0.46 - (l - 0.46) * 0.35;  // pull light hues down, keep their order
  const q = l < 0.5 ? l * (1 + sat) : l + sat - l * sat, p = 2 * l - q;
  const ch = t => {
    t = (t + 1) % 1;
    if (t < 1 / 6) return p + (q - p) * 6 * t;
    if (t < 1 / 2) return q;
    if (t < 2 / 3) return p + (q - p) * (2 / 3 - t) * 6;
    return p;
  };
  return [ch(h + 1 / 3), ch(h), ch(h - 1 / 3)].map(v => Math.round(v * 255));
}
function tc(color) {
  if (isDarkTheme()) return color;
  if (_tcCache.has(color)) return _tcCache.get(color);
  let out = color;
  if (color[0] === '#') {
    const hex = _hex6(color);
    if (LIGHT_CHROME[hex]) out = LIGHT_CHROME[hex];
    else {
      const n = parseInt(hex.slice(1), 16);
      out = '#' + _deepenRgb(n >> 16, (n >> 8) & 255, n & 255).map(v => v.toString(16).padStart(2, '0')).join('');
    }
  } else {
    const m = color.match(/rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([\d.]+)\s*)?\)/);
    if (m) {
      const [r, g, b] = [+m[1], +m[2], +m[3]], a = m[4] ?? '1';
      const rgb = (r > 200 && g > 200 && b > 200) ? [20, 28, 44]   // white/near-white overlay -> ink overlay
        : (r === 120 && g === 130 && b === 150) ? [r, g, b]
        : _deepenRgb(r, g, b);
      out = `rgba(${rgb.join(',')},${a})`;
    }
  }
  _tcCache.set(color, out);
  return out;
}

const themeBtn = document.getElementById('theme-btn');
const THEME_LABELS = { light: 'Theme: light', dark: 'Theme: dark', auto: 'Theme: follows your device' };
function syncThemeButton() {
  const pref = document.documentElement.dataset.themePref || 'light';
  if (themeBtn) { themeBtn.title = THEME_LABELS[pref]; themeBtn.setAttribute('aria-label', THEME_LABELS[pref]); }
}
themeBtn?.addEventListener('click', () => {
  const order = ['light', 'dark', 'auto'];
  const cur = document.documentElement.dataset.themePref || 'light';
  const next = order[(order.indexOf(cur) + 1) % order.length];
  try { localStorage.setItem(THEME_KEY, next); } catch (e) {}
  location.reload();
});
syncThemeButton();

// ---- Active user ----
const USER_KEY = 'garmin-active-user';
let activeUser = localStorage.getItem(USER_KEY) || 'default';

function addUserParam(params) {
  params.set('user', activeUser);
  return params;
}

function withUser(path) {
  const sep = path.includes('?') ? '&' : '?';
  return `${path}${sep}user=${encodeURIComponent(activeUser)}`;
}

async function initUserPicker() {
  const sel = document.getElementById('user-select');
  if (!sel) return;
  try {
    const res = await fetch('/api/users');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const { users } = await res.json();
    sel.innerHTML = '';
    users.forEach(u => {
      const opt = document.createElement('option');
      opt.value = u.id;
      opt.textContent = u.id;
      sel.appendChild(opt);
    });
    const ids = users.map(u => u.id);
    if (!ids.includes(activeUser)) {
      activeUser = ids[0] || 'default';
      localStorage.setItem(USER_KEY, activeUser);
      // The initial loadDashboard() at script load raced with the stale
      // stored user and 404'd — redo it for the corrected user, mirroring
      // the picker change handler (incl. dropping the stale chat session).
      sessionId = null;
      localStorage.removeItem(SESSION_KEY);
      loadDashboard().then(populateEntityMetrics);
    }
    sel.value = activeUser;
    // Hide the picker entirely when there's only one user (single-user mode)
    if (users.length <= 1) {
      const label = document.querySelector('.user-label');
      sel.style.display = 'none';
      if (label) label.style.display = 'none';
    }
  } catch (e) {
    console.error('Failed to load users:', e);
  }

  sel.addEventListener('change', () => {
    activeUser = sel.value;
    localStorage.setItem(USER_KEY, activeUser);
    // New user = new chat session, no cross-contamination
    sessionId = null;
    localStorage.removeItem(SESSION_KEY);
    if (typeof chatMessages !== 'undefined' && chatMessages) {
      chatMessages.innerHTML = '';
    }
    checkHealth();
    loadDashboard();
    // The Journal panels (notes, calendar, My Day, Food) hold per-user data
    // and only reload when their tab opens — refresh them for the new user.
    if (typeof _mydayCal !== 'undefined') { _mydayCal.year = null; _mydayData = null; }
    if (document.getElementById('tab-journal')?.classList.contains('active')) ensureJournalTab();
  });
}

// ---- Tab navigation ----
document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    const target = btn.dataset.tab;
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    document.getElementById(`tab-${target}`).classList.add('active');
  });
});

// ---- Floating chat drawer (launcher + slide-up panel) ----
const chatLauncher = document.getElementById('chat-launcher');
const chatDrawer = document.getElementById('chat-drawer');
const chatDrawerClose = document.getElementById('chat-drawer-close');

function openChatDrawer() {
  if (!chatDrawer) return;
  chatDrawer.classList.add('open');
  chatDrawer.setAttribute('aria-hidden', 'false');
  chatLauncher?.classList.add('hidden');
  const msgs = document.getElementById('chat-messages');
  if (msgs) msgs.scrollTop = msgs.scrollHeight;
  setTimeout(() => document.getElementById('chat-input')?.focus(), 60);
}
function closeChatDrawer() {
  if (!chatDrawer) return;
  chatDrawer.classList.remove('open');
  chatDrawer.setAttribute('aria-hidden', 'true');
  chatLauncher?.classList.remove('hidden');
}
chatLauncher?.addEventListener('click', openChatDrawer);
// The bento's own "Ask" card does the launcher's job while it's on screen,
// and the fixed launcher would sit on top of it.
const bentoAsk = document.querySelector('.bento-ask');
if (bentoAsk && chatLauncher && 'IntersectionObserver' in window) {
  new IntersectionObserver(([entry]) => {
    chatLauncher.classList.toggle('launcher-yield', entry.isIntersecting);
  }, { threshold: 0.25 }).observe(bentoAsk);
}
chatDrawerClose?.addEventListener('click', closeChatDrawer);
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && chatDrawer?.classList.contains('open')) closeChatDrawer();
});

// ---- Health check / status dot + user badge + last-sync badge ----
const statusDot = document.getElementById('status-dot');
const userBadge = document.getElementById('user-badge');
const syncBadge = document.getElementById('sync-badge');

function renderUserBadge(user) {
  if (!user || (!user.name && !user.email)) {
    userBadge.innerHTML = '';
    userBadge.title = '';
    return;
  }
  const name = user.name || 'User';
  const email = user.email || '';
  userBadge.innerHTML = `<span class="badge-name">${escapeHtml(name)}</span>` +
    (email ? `<span class="badge-email">${escapeHtml(email)}</span>` : '');
  userBadge.title = email ? `Logged in as ${email}` : name;
  // Also reflect the user in the document title so multi-tab browsing is clear
  document.title = `${name} · Garmin Health Insights`;
  // The greeting names the user; the dashboard may have rendered first.
  if (typeof dashboardData !== 'undefined' && dashboardData) renderTodayHero(dashboardData.summaries, dashboardData.baselines);
}

function formatRelativeTime(date) {
  const sec = Math.max(0, (Date.now() - date.getTime()) / 1000);
  if (sec < 60)      return 'just now';
  if (sec < 3600)    return `${Math.floor(sec / 60)}m ago`;
  if (sec < 86400)   return `${Math.floor(sec / 3600)}h ago`;
  return `${Math.floor(sec / 86400)}d ago`;
}

// Track the last sync time so the relative label refreshes every 30s without
// needing another fetch.
let lastSyncDate = null;

function renderSyncBadge(iso) {
  if (!iso) {
    lastSyncDate = null;
    syncBadge.innerHTML = '';
    syncBadge.title = '';
    return;
  }
  lastSyncDate = new Date(iso);
  refreshSyncBadge();
}

function refreshSyncBadge() {
  if (!lastSyncDate) return;
  const ageMin = (Date.now() - lastSyncDate.getTime()) / 60000;
  // <15min = fresh, <2h = ok, else stale
  let cls = '';
  if (ageMin < 15)      cls = 'fresh';
  else if (ageMin > 120) cls = 'stale';
  syncBadge.className = `sync-badge ${cls}`.trim();
  syncBadge.innerHTML =
    `<span class="sync-dot"></span>Synced ${escapeHtml(formatRelativeTime(lastSyncDate))}`;
  syncBadge.title = `Last DB write: ${lastSyncDate.toLocaleString()}`;
}

let userBiologicalSex = ''; // 'male' / 'female' from /api/health, prefills the scan profile
let userProfileHeight = ''; // HEIGHT_CM from users/<id>.env via /api/health
let userProfileAge = null;  // derived server-side from BIRTH_DATE
let _weighInProfileUser = null; // which user the scan-profile fields are keyed to

// Monotonic id for dashboard loads. Bumped whenever a fresh load starts (user
// switch, range change, auto-refresh). Every async loader captures it at entry
// and discards its response if a newer load started while the fetch was in
// flight — without this, a slow response for user A overwrites user B's charts
// after switching (each request bakes the user into its URL at build time).
// Declared before its first reader (checkHealth) to stay clear of the `let` TDZ.
let loadEpoch = 0;

async function checkHealth() {
  const epoch = loadEpoch;
  try {
    const res = await fetch(withUser('/api/health'));
    if (res.ok) {
      statusDot.className = 'status-dot ok';
      statusDot.title = 'Connected';
      try {
        const data = await res.json();
        if (epoch !== loadEpoch) return; // stale — user switched mid-flight
        renderUserBadge(data.user);
        renderSyncBadge(data.last_sync);
        userBiologicalSex = (data.user?.biological_sex || '').toLowerCase();
        userProfileHeight = data.user?.height_cm || '';
        userProfileAge = data.user?.age ?? null;
        if (_weighInProfileUser !== activeUser) {
          // First health response for this user (page load or picker switch):
          // re-key the whole scan profile — stale height/age/sex from the
          // previous user would compute wrong body composition and upload it
          // to the NEW user's Garmin account. Runs here (not in the picker
          // handler) so the new user's server profile has already landed.
          _weighInProfileUser = activeUser;
          loadWeighInProfileFields();
        } else {
          prefillWeighInProfile(); // fill empty scan-profile fields once known
        }
      } catch { /* ignore */ }
    } else {
      statusDot.className = 'status-dot error';
      statusDot.title = 'Service error';
    }
  } catch {
    statusDot.className = 'status-dot error';
    statusDot.title = 'Unreachable';
  }
}
// Initialise user picker, then check health for the (possibly corrected)
// active user. The dashboard itself loads at script bottom; initUserPicker
// re-triggers it only when the stored user turned out to be invalid.
initUserPicker().then(() => {
  checkHealth();
});
setInterval(checkHealth, 30_000);
// Refresh the relative-time label every 30s even between server polls
setInterval(refreshSyncBadge, 30_000);

// ---- Dashboard ----
let chartInstance = null;
let dashboardData = null;
let activeMetric = 'sleepScore';

// Date range state — null means "use default" (30d)
let selectedStart = null;
let selectedEnd = null;
// The highlighted preset, in days, or null for a custom range. While a preset
// is active its window is recomputed from today on every load, so the first
// load matches the highlighted 30d (the backend's own default is end − 30,
// i.e. 31 days) and the 5-minute refresh rolls over at midnight.
let activePresetDays = 30;

function presetRange(days) {
  const end = new Date();
  const start = new Date();
  start.setDate(start.getDate() - (days - 1));
  return [localDateStr(start), localDateStr(end)];
}

const METRIC_CONFIG = {
  sleepScore:            { label: 'Sleep Score',        unit: '',    decimals: 0, dir: 1, good: v => v >= 80, warn: v => v >= 60 },
  restingHeartRate:      { label: 'Resting HR',         unit: ' bpm', decimals: 0, dir: -1, poor: 'elevated', good: v => v <= 58, warn: v => v <= 65 },
  avgOvernightHrv:       { label: 'Overnight HRV',      unit: ' ms',  decimals: 0, dir: 1, good: v => v >= 50, warn: v => v >= 35 },
  bodyBatteryAtWakeTime: { label: 'Battery (wake)',      unit: '',    decimals: 0, dir: 1, good: v => v >= 70, warn: v => v >= 50 },
  totalSteps:            { label: 'Steps',              unit: '',    decimals: 0, dir: 1, format: v => v >= 1000 ? `${(v/1000).toFixed(1)}k` : String(Math.round(v)), good: v => v >= 10000, warn: v => v >= 7000 },
  stressPercentage:      { label: 'Stress %',           unit: '%',   decimals: 0, dir: -1, poor: 'high', good: v => v <= 20, warn: v => v <= 35 },
};

function colorClass(metric, value) {
  const cfg = METRIC_CONFIG[metric];
  if (!cfg || value == null) return '';
  if (cfg.good && cfg.good(value)) return 'good';
  if (cfg.warn && cfg.warn(value)) return 'warn';
  return 'bad';
}

function formatValue(metric, value) {
  if (value == null) return '—';
  const cfg = METRIC_CONFIG[metric] || {};
  if (cfg.format) return cfg.format(value) + (cfg.unit || '');
  const v = parseFloat(value);
  if (isNaN(v)) return '—';
  return v.toFixed(cfg.decimals ?? 1) + (cfg.unit || '');
}

function getLocalToday() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}

function getLatestAndPrev(summaries, key) {
  const sorted = [...summaries].sort((a, b) => b.date.localeCompare(a.date));
  // For cumulative metrics, filter out today's incomplete data using the local calendar date
  // (avoids timezone bugs where today's partial data appears under yesterday's date)
  const cumulativeMetrics = ['totalSteps', 'stressPercentage'];
  const pool = cumulativeMetrics.includes(key)
    ? sorted.filter(s => s.date < getLocalToday())
    : sorted;
  return {
    value: pool[0]?.[key] ?? null,
    prevValue: pool[1]?.[key] ?? null,
    date: pool[0]?.date,
  };
}

// Delta vs the 7-day average, classed by the metric's concern direction:
// 'good' / 'bad' only once it moves more than half a 30-day sd, so ordinary
// day-to-day noise stays neutral.
function deltaVs7d(key, value, baseline) {
  if (baseline?.avg_7d == null || value == null) return null;
  const diff = value - baseline.avg_7d;
  const spread = baseline.std_30d || baseline.std_7d;
  const dir = METRIC_CONFIG[key]?.dir || 1;
  const z = spread ? diff / spread : 0;
  const cls = Math.abs(z) < 0.5 ? '' : (Math.sign(diff) === dir ? 'good' : 'bad');
  // Whole units for counts: a steps delta read "-868.9".
  const mag = Math.abs(diff) >= 100 ? Math.round(Math.abs(diff)).toLocaleString() : Math.abs(diff).toFixed(1);
  return { diff, cls, text: `${diff >= 0 ? '+' : '−'}${mag} vs 7d avg` };
}

const THRESHOLD_WORDS = { good: 'good', warn: 'fair' };

function renderCards(summaries, baselines) {
  Object.keys(METRIC_CONFIG).forEach(key => {
    const card = document.getElementById(`card-${key}`);
    const valEl = document.getElementById(`val-${key}`);
    const subEl = document.getElementById(`sub-${key}`);
    if (!card || !valEl || !subEl) return;

    card.classList.remove('skeleton');
    const cfg = METRIC_CONFIG[key];
    const { value, date } = getLatestAndPrev(summaries, key);

    const text = formatValue(key, value);
    const unit = (cfg.unit || '').trim();
    valEl.innerHTML = unit && text.endsWith(cfg.unit)
      ? `${escapeHtml(text.slice(0, -cfg.unit.length))}<small>${escapeHtml(unit)}</small>`
      : escapeHtml(text);
    const level = colorClass(key, value);
    valEl.className = `metric-value ${level}`;

    const chips = [];
    const delta = deltaVs7d(key, value, baselines?.[key]);
    if (delta) chips.push(`<span class="chip ${delta.cls}">${delta.text}</span>`);
    if (level) chips.push(`<span class="chip level-${level}">${THRESHOLD_WORDS[level] || cfg.poor || 'low'}</span>`);
    subEl.innerHTML = chips.join('') + (date ? `<span class="metric-when">${fmtShortDate(date)}</span>` : '');
  });
  renderTodayExtras(summaries, baselines);
  renderTodayHero(summaries, baselines);
}

function fmtShortDate(iso) {
  return new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
}

// Sleep-stage fills come from the --st-* tokens so the stage charts match the
// bento's stage bar in both themes (an ordered ramp: deep strongest, then
// REM, then light; awake in amber).
function sleepStageColors() {
  const v = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
  return { deep: v('--st-deep'), rem: v('--st-rem'), light: v('--st-light'), awake: v('--st-awake') };
}

// Inline SVG sparkline of the last n values, endpoint emphasised.
function sparklineSvg(values, n = 14) {
  const pts = values.filter(v => v != null && isFinite(v)).slice(-n);
  if (pts.length < 2) return '';
  const lo = Math.min(...pts), hi = Math.max(...pts), w = 200, h = 44;
  const xy = pts.map((p, i) => [i * w / (pts.length - 1), h - 6 - (p - lo) / ((hi - lo) || 1) * (h - 12)]);
  const d = xy.map((p, i) => `${i ? 'L' : 'M'}${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join(' ');
  const [ex, ey] = xy[xy.length - 1];
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true">` +
    `<path d="${d} L ${w} ${h} L 0 ${h} Z" class="spark-fill"/>` +
    `<path d="${d}" class="spark-line" vector-effect="non-scaling-stroke"/>` +
    `<circle cx="${ex}" cy="${ey}" r="3.5" class="spark-dot"/></svg>`;
}

function fmtHM(seconds) {
  const m = Math.round((seconds || 0) / 60);
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
}

// The bento's per-card visuals: stage bar + 14-night bars on the sleep card,
// sparklines on HRV / RHR / stress, a gauge for Body Battery, a reference
// meter for steps. All drawn from the same summaries the numbers come from.
function renderTodayExtras(summaries) {
  const asc = [...summaries].sort((a, b) => a.date.localeCompare(b.date));
  const today = getLocalToday();
  const complete = asc.filter(s => s.date < today);
  const set = (key, html) => { const el = document.getElementById(`extra-${key}`); if (el) el.innerHTML = html; };

  const night = [...asc].reverse().find(s => s.deepSleepSeconds != null || s.sleepTimeSeconds != null);
  if (night) {
    const parts = [
      ['Deep', night.deepSleepSeconds, 'deep'], ['REM', night.remSleepSeconds, 'rem'],
      ['Light', night.lightSleepSeconds, 'light'], ['Awake', night.awakeSleepSeconds, 'awake'],
    ].filter(p => p[1] > 0);
    const scores = asc.map(s => s.sleepScore).filter(v => v != null).slice(-14);
    const lo = Math.min(...scores), hi = Math.max(...scores);
    set('sleepScore',
      (night.sleepTimeSeconds ? `<div class="sleep-asleep">${fmtHM(night.sleepTimeSeconds)} asleep</div>` : '') +
      (parts.length ? `<div class="stage-bar" role="img" aria-label="Sleep stages">${parts.map(p =>
          `<i class="st-${p[2]}" style="flex:${p[1]}" title="${p[0]} ${fmtHM(p[1])}"></i>`).join('')}</div>
        <div class="stage-key">${parts.map(p => `<span class="st-${p[2]}">${p[0]} ${fmtHM(p[1])}</span>`).join('')}</div>` : '') +
      (scores.length > 1 ? `<div class="nights-label"><span>Sleep score, last ${scores.length} nights</span><span>${lo} to ${hi}</span></div>
        <div class="nights">${scores.map((v, i) =>
          `<i class="${i === scores.length - 1 ? 'last' : ''}" style="height:${Math.max(8, (v - 40) / 60 * 100).toFixed(0)}%" title="${v}"></i>`).join('')}</div>` : ''));
  }

  set('avgOvernightHrv', sparklineSvg(asc.map(s => s.avgOvernightHrv)));
  set('restingHeartRate', sparklineSvg(asc.map(s => s.restingHeartRate)));
  set('stressPercentage', sparklineSvg(complete.map(s => s.stressPercentage)));

  const bb = getLatestAndPrev(summaries, 'bodyBatteryAtWakeTime').value;
  if (bb != null) {
    const a = Math.PI * (1 - Math.max(0, Math.min(100, bb)) / 100);
    const x = (110 + 90 * Math.cos(a)).toFixed(1), y = (110 - 90 * Math.sin(a)).toFixed(1);
    set('bodyBatteryAtWakeTime', `<svg class="gauge" viewBox="0 0 220 124" role="img" aria-label="Body Battery ${bb} of 100">
      <path d="M20 110 A90 90 0 0 1 200 110" class="gauge-track"/>
      <path d="M20 110 A90 90 0 0 1 ${x} ${y}" class="gauge-fill"/>
      <text x="20" y="124" class="gauge-tick">0</text><text x="200" y="124" text-anchor="end" class="gauge-tick">100</text></svg>`);
  }

  const steps = getLatestAndPrev(summaries, 'totalSteps').value;
  if (steps != null) {
    const scale = Math.max(12000, steps * 1.1), ref = 7500;
    set('totalSteps', `<div class="meter" title="Marker at 7,500/day"><i style="width:${(steps / scale * 100).toFixed(1)}%"></i><b style="left:${(ref / scale * 100).toFixed(1)}%"></b></div>
      <div class="meter-note">Marker at 7,500/day, a commonly used mortality-benefit reference.</div>`);
  }
}

// "Good morning, Dan." plus one plain sentence written from the numbers.
function renderTodayHero(summaries, baselines) {
  const dateEl = document.getElementById('today-date');
  const greetEl = document.getElementById('today-greeting');
  const ledeEl = document.getElementById('today-lede');
  if (!greetEl || !ledeEl) return;
  const now = new Date();
  if (dateEl) dateEl.textContent = now.toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'long' });
  const hr = now.getHours();
  const name = document.querySelector('#user-badge .badge-name')?.textContent?.trim();
  greetEl.textContent = `Good ${hr < 12 ? 'morning' : hr < 18 ? 'afternoon' : 'evening'}${name ? `, ${name}` : ''}.`;

  const asc = [...summaries].sort((a, b) => a.date.localeCompare(b.date));
  const night = [...asc].reverse().find(s => s.sleepScore != null);
  const parts = [];
  if (night) {
    const hrs = night.sleepTimeSeconds ? `${(night.sleepTimeSeconds / 3600).toFixed(1)} hours` : null;
    const when = night.date === getLocalToday() ? 'Last night you slept' : `On the night to ${fmtShortDate(night.date)} you slept`;
    parts.push(hrs ? `${when} <b>${hrs}</b> for a sleep score of <b>${night.sleepScore}</b>.`
                   : `Your latest sleep score is <b>${night.sleepScore}</b>.`);
  }
  const hrv = getLatestAndPrev(summaries, 'avgOvernightHrv').value;
  const dh = deltaVs7d('avgOvernightHrv', hrv, baselines?.avgOvernightHrv);
  const steps = getLatestAndPrev(summaries, 'totalSteps').value;
  const ds = deltaVs7d('totalSteps', steps, baselines?.totalSteps);
  const clauses = [];
  if (dh) clauses.push(`overnight HRV is <b>${dh.cls === 'good' ? 'better than usual' : dh.cls === 'bad' ? 'lower than usual' : 'about usual'}</b> at ${Math.round(hrv)} ms`);
  if (ds) clauses.push(`yesterday's steps came in <b>${Math.round(Math.abs(ds.diff)).toLocaleString()} ${ds.diff < 0 ? 'under' : 'over'}</b> your 7-day average`);
  if (clauses.length) {
    const sentence = clauses.join(', and ');
    parts.push(sentence[0].toUpperCase() + sentence.slice(1) + '.');
  }
  ledeEl.innerHTML = parts.join(' ');
}

function getMetricSeries(summaries, key) {
  return [...summaries]
    .sort((a, b) => a.date.localeCompare(b.date))
    .map(s => ({ x: s.date, y: s[key] ?? null }));
}

function renderChart(summaries, metric) {
  const data = getMetricSeries(summaries, metric);
  const cfg = METRIC_CONFIG[metric] || {};
  const ctx = document.getElementById('trend-chart').getContext('2d');

  if (chartInstance) chartInstance.destroy();

  chartInstance = new Chart(ctx, {
    type: 'line',
    data: {
      datasets: [{
        label: cfg.label || metric,
        data,
        borderColor: tc('#4f9cf9'),
        backgroundColor: tc('rgba(79,156,249,0.08)'),
        borderWidth: 2,
        pointBackgroundColor: tc('#4f9cf9'),
        pointRadius: 4,
        pointHoverRadius: 6,
        tension: 0.3,
        fill: true,
        spanGaps: true,
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      parsing: { xAxisKey: 'x', yAxisKey: 'y' },
      scales: {
        x: {
          type: 'category',
          ticks: { color: tc('#8892a4'), maxTicksLimit: 7, maxRotation: 0 },
          grid: { color: tc('#2e3350') },
        },
        y: {
          ticks: { color: tc('#8892a4') },
          grid: { color: tc('#2e3350') },
        },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: tc('#22263a'),
          borderColor: tc('#2e3350'),
          borderWidth: 1,
          titleColor: tc('#e2e8f0'),
          bodyColor: tc('#8892a4'),
          callbacks: {
            label: ctx => `${cfg.label || metric}: ${formatValue(metric, ctx.parsed.y)}`,
          },
        },
      },
    },
  });
}

// ---- Auxiliary charts ----
const auxCharts = {};

function destroyAux(key) {
  if (auxCharts[key]) {
    auxCharts[key].destroy();
    delete auxCharts[key];
  }
}

// Show a friendly "no data" note in place of a chart canvas when its source
// table has nothing for the selected window (e.g. a device that doesn't report
// training status, or body-comp readings older than the range). Without this,
// the canvas renders an empty axes frame (or a blank card) that looks broken.
// Returns `isEmpty` so callers can `if (setChartEmpty(...)) return;`.
function setChartEmpty(canvasId, isEmpty, msg) {
  const canvas = document.getElementById(canvasId);
  if (!canvas) return isEmpty;
  const parent = canvas.parentElement;
  let note = parent.querySelector('.no-data-msg');
  if (isEmpty) {
    canvas.style.display = 'none';
    if (!note) {
      note = document.createElement('div');
      note.className = 'no-data-msg';
      parent.appendChild(note);
    }
    note.textContent = msg || 'No data in this window.';
    note.style.display = '';
  } else {
    canvas.style.display = '';
    if (note) note.style.display = 'none';
  }
  return isEmpty;
}

function lastNDays(summaries, n) {
  return [...summaries]
    .sort((a, b) => a.date.localeCompare(b.date))
    .slice(-n);
}

function commonScales(yLabel = '') {
  return {
    x: {
      ticks: { color: tc('#8892a4'), maxTicksLimit: 7, maxRotation: 0 },
      grid: { color: tc('#2e3350') },
    },
    y: {
      ticks: { color: tc('#8892a4') },
      grid: { color: tc('#2e3350') },
      title: yLabel ? { display: true, text: yLabel, color: tc('#8892a4') } : { display: false },
    },
  };
}

function commonPlugins(extra = {}) {
  return {
    legend: { labels: { color: tc('#8892a4'), boxWidth: 12, padding: 10 } },
    tooltip: {
      backgroundColor: tc('#22263a'),
      borderColor: tc('#2e3350'),
      borderWidth: 1,
      titleColor: tc('#e2e8f0'),
      bodyColor: tc('#8892a4'),
    },
    ...extra,
  };
}

function renderSleepArchitecture(summaries) {
  const recent = [...summaries].sort((a, b) => a.date.localeCompare(b.date));
  const labels = recent.map(s => s.date.slice(5));
  const toHours = secs => secs == null ? null : +(secs / 3600).toFixed(2);
  const stage = sleepStageColors();

  destroyAux('sleep');
  auxCharts.sleep = new Chart(document.getElementById('sleep-architecture-chart'), {
    type: 'bar',
    data: {
      labels,
      datasets: [
        { label: 'Deep',  data: recent.map(s => toHours(s.deepSleepSeconds)),  backgroundColor: stage.deep },
        { label: 'REM',   data: recent.map(s => toHours(s.remSleepSeconds)),   backgroundColor: stage.rem },
        { label: 'Light', data: recent.map(s => toHours(s.lightSleepSeconds)), backgroundColor: stage.light },
        { label: 'Awake', data: recent.map(s => toHours(s.awakeSleepSeconds)), backgroundColor: stage.awake },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { stacked: true, ...commonScales().x },
        y: { stacked: true, ...commonScales('hours').y },
      },
      plugins: commonPlugins(),
    },
  });
}

function renderRecoveryChart(summaries, baselines) {
  const recent = [...summaries].sort((a, b) => a.date.localeCompare(b.date));
  const labels = recent.map(s => s.date.slice(5));

  // Normalize each metric to % of 7-day baseline so they share a Y scale
  function normalized(metric) {
    const base = baselines?.[metric]?.avg_7d;
    if (!base) return recent.map(() => null);
    return recent.map(s => s[metric] != null ? +((s[metric] / base) * 100).toFixed(1) : null);
  }

  destroyAux('recovery');
  auxCharts.recovery = new Chart(document.getElementById('recovery-chart'), {
    type: 'line',
    data: {
      labels,
      datasets: [
        { label: 'Sleep score', data: normalized('sleepScore'),       borderColor: tc('#4f9cf9'), backgroundColor: 'transparent', tension: 0.3, spanGaps: true },
        { label: 'HRV',         data: normalized('avgOvernightHrv'),  borderColor: tc('#34d399'), backgroundColor: 'transparent', tension: 0.3, spanGaps: true },
        { label: 'RHR (inv)',   data: normalized('restingHeartRate').map(v => v == null ? null : 200 - v), borderColor: tc('#fbbf24'), backgroundColor: 'transparent', tension: 0.3, spanGaps: true, borderDash: [4, 4] },
        { label: 'Body Battery',data: normalized('bodyBatteryAtWakeTime'), borderColor: tc('#7c6af7'), backgroundColor: 'transparent', tension: 0.3, spanGaps: true },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: commonScales('% of baseline'),
      plugins: commonPlugins({
        tooltip: {
          backgroundColor: tc('#22263a'),
          borderColor: tc('#2e3350'),
          borderWidth: 1,
          titleColor: tc('#e2e8f0'),
          bodyColor: tc('#8892a4'),
          callbacks: {
            label: ctx => `${ctx.dataset.label}: ${ctx.parsed.y == null ? '—' : ctx.parsed.y + '%'}`,
          },
        },
      }),
    },
  });
}

function renderActivityChart(summaries) {
  const recent = [...summaries].sort((a, b) => a.date.localeCompare(b.date));
  const labels = recent.map(s => s.date.slice(5));

  destroyAux('activity');
  auxCharts.activity = new Chart(document.getElementById('activity-chart'), {
    type: 'bar',
    data: {
      labels,
      datasets: [
        { label: 'Moderate', data: recent.map(s => s.moderateIntensityMinutes ?? 0), backgroundColor: tc('#34d399') },
        { label: 'Vigorous', data: recent.map(s => s.vigorousIntensityMinutes ?? 0), backgroundColor: tc('#f87171') },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { stacked: true, ...commonScales().x },
        y: { stacked: true, ...commonScales('minutes').y },
      },
      plugins: commonPlugins(),
    },
  });
}

function renderStressChart(summaries) {
  const recent = [...summaries].sort((a, b) => a.date.localeCompare(b.date));
  const labels = recent.map(s => s.date.slice(5));

  destroyAux('stress');
  auxCharts.stress = new Chart(document.getElementById('stress-chart'), {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: 'Stress %',
          data: recent.map(s => s.stressPercentage ?? null),
          borderColor: tc('#f87171'),
          backgroundColor: tc('rgba(248,113,113,0.1)'),
          tension: 0.3,
          yAxisID: 'y',
          spanGaps: true,
        },
        {
          label: 'Body Battery (peak)',
          data: recent.map(s => s.bodyBatteryHighestValue ?? null),
          borderColor: tc('#34d399'),
          backgroundColor: tc('rgba(52,211,153,0.1)'),
          tension: 0.3,
          yAxisID: 'y1',
          spanGaps: true,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: commonScales().x,
        y: { ...commonScales('stress %').y, position: 'left', min: 0, max: 100 },
        y1: { ...commonScales('battery').y, position: 'right', min: 0, max: 100, grid: { drawOnChartArea: false } },
      },
      plugins: commonPlugins(),
    },
  });
}

function buildDashboardUrl() {
  const params = new URLSearchParams();
  const [start, end] = activePresetDays ? presetRange(activePresetDays) : [selectedStart, selectedEnd];
  if (start) params.set('start', start);
  if (end) params.set('end', end);
  addUserParam(params);
  return `/api/dashboard?${params.toString()}`;
}

function updateChartTitles(dateRange) {
  const { start, end } = dateRange;
  const days = Math.round((new Date(end) - new Date(start)) / 86400000) + 1;
  const label = activePresetDays ? `${days}-Day` : `${start} → ${end}`;
  const title = document.getElementById('trend-chart-title');
  if (title) title.textContent = `${label} Trend`;
  const sleepTitle = document.getElementById('sleep-chart-title');
  if (sleepTitle) sleepTitle.textContent = `Sleep Architecture (${label})`;
}

// Module-scope toggle state. Without these, reads inside loadDashboard /
// loadVisualizations throw ReferenceError on first load (the toggle handlers
// only initialise them on click).
let activeHeatmapMetric = 'stress';
let activeBehaviorMetric = 'sleep';

async function loadDashboard() {
  const epoch = ++loadEpoch;
  try {
    const res = await fetch(buildDashboardUrl());
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    dashboardData = data;
    const { summaries, baselines, date_range } = dashboardData;
    updateChartTitles(date_range);
    renderCards(summaries, baselines);
    renderChart(summaries, activeMetric);
    renderSleepArchitecture(summaries);
    renderRecoveryChart(summaries, baselines);
    renderActivityChart(summaries);
    renderStressChart(summaries);
    loadVisualizations(date_range.start, date_range.end);
    loadIntradayHeatmap(activeHeatmapMetric);
    loadLifestyle(date_range.start, date_range.end);
    loadMenstrual(date_range.start, date_range.end);
    loadEnvironment(date_range.start, date_range.end);
    loadEnvironmentRecovery(date_range.start, date_range.end);
    loadHABedroom(date_range.start, date_range.end);
    loadBedroomSleep(date_range.start, date_range.end);
    loadBehaviorEnvironment(
      'allergy', 'Allergy Symptoms',
      ['pollen_grass','pollen_birch','pollen_ragweed','pollen_alder','pollen_olive','pollen_mugwort'],
      date_range.start, date_range.end,
    );
    loadBehaviorEnvironment(
      'asthma', 'Asthma symptoms',
      ['pm25','european_aqi','o3','no2','pm10'],
      date_range.start, date_range.end,
    );
    loadBehaviorRootCause('migraine', 'Migraines', 48, date_range.start, date_range.end);
    loadActivityMap(date_range.start, date_range.end);
    loadPeakTime(date_range.start, date_range.end);
    loadScaleDetail(date_range.start, date_range.end);
    loadGlucose(date_range.start, date_range.end);
    loadMealLog();
    loadCheckins();
    loadOvernight(date_range.start, date_range.end);
    loadFitnessGuidelines();
  } catch (e) {
    console.error('Dashboard load failed:', e);
  }
}

// Chart metric toggles
document.querySelectorAll('.chart-toggle').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.chart-toggle').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    activeMetric = btn.dataset.metric;
    if (dashboardData) renderChart(dashboardData.summaries, activeMetric);
  });
});

loadDashboard().then(populateEntityMetrics);
setInterval(loadDashboard, 5 * 60_000); // refresh every 5 min

// ---- Entities tab ----
// Lets the user pick any numeric metric(s) from the daily summaries and
// render a custom Chart.js chart over a chosen day range.
let entitiesChart = null;

// Pretty-printable labels for known metrics; unknown ones fall through to
// their raw camelCase key.
const ENTITY_LABELS = {
  sleepScore: 'Sleep score',
  restingHeartRate: 'Resting HR (bpm)',
  avgOvernightHrv: 'Overnight HRV (ms)',
  bodyBatteryAtWakeTime: 'Body battery (wake)',
  bodyBatteryHighestValue: 'Body battery (peak)',
  bodyBatteryLowestValue: 'Body battery (low)',
  bodyBatteryChange: 'Body battery delta',
  totalSteps: 'Steps',
  stressPercentage: 'Stress %',
  highStressPercentage: 'High-stress %',
  averageSpo2: 'SpO2 avg (%)',
  averageRespirationValue: 'Respiration (rpm)',
  deepSleepSeconds: 'Deep sleep (s)',
  remSleepSeconds: 'REM sleep (s)',
  lightSleepSeconds: 'Light sleep (s)',
  awakeSleepSeconds: 'Awake (s)',
  sleepTimeSeconds: 'Total sleep (s)',
  awakeCount: 'Awakenings',
  restlessMomentsCount: 'Restless moments',
  avgSleepStress: 'Sleep stress avg',
  moderateIntensityMinutes: 'Moderate-intensity min',
  vigorousIntensityMinutes: 'Vigorous-intensity min',
  cycleDay: 'Cycle day (1–40)',
  cycleLength: 'Cycle length (days)',
  cycleFlowIntensity: 'Flow intensity (0–3)',
  cyclePhaseMenstrual: 'Phase: Menstrual (0/1)',
  cyclePhaseFollicular: 'Phase: Follicular (0/1)',
  cyclePhaseOvulatory: 'Phase: Ovulatory (0/1)',
  cyclePhaseLuteal: 'Phase: Luteal (0/1)',
  env_temp_min_c: 'Outside temp — min (°C)',
  env_temp_mean_c: 'Outside temp — mean (°C)',
  env_temp_max_c: 'Outside temp — max (°C)',
  env_apparent_temp_max_c: 'Apparent temp — max (°C)',
  env_precipitation_mm: 'Precipitation (mm)',
  env_wind_max_kmh: 'Wind — max (km/h)',
  env_humidity_mean: 'Humidity — mean (%)',
  env_uv_index_max: 'UV index — max',
  env_european_aqi: 'European AQI',
  env_pm25: 'PM2.5 (µg/m³)',
  env_pm10: 'PM10 (µg/m³)',
  env_o3: 'Ozone (µg/m³)',
  env_no2: 'NO₂ (µg/m³)',
  env_pollen_alder: 'Pollen — alder',
  env_pollen_birch: 'Pollen — birch',
  env_pollen_grass: 'Pollen — grass',
  env_pollen_mugwort: 'Pollen — mugwort',
  env_pollen_olive: 'Pollen — olive',
  env_pollen_ragweed: 'Pollen — ragweed',
  env_bedroom_temp_mean_c: 'Bedroom temp — mean (°C)',
  env_bedroom_temp_min_c: 'Bedroom temp — min (°C)',
  env_bedroom_temp_max_c: 'Bedroom temp — max (°C)',
  env_bedroom_temp_overnight_c: 'Bedroom temp — overnight (°C)',
};

// Excluded from the picker: non-numeric, identifier, or metadata fields.
const ENTITY_EXCLUDE = new Set(['date', 'is_complete', 'lifestyle']);

const ENTITY_COLORS = [
  tc('#4f9cf9'), tc('#34d399'), tc('#fbbf24'), tc('#f87171'),
  tc('#7c6af7'), tc('#22d3ee'), tc('#f472b6'), tc('#a78bfa'),
];

function entityLabel(key) {
  return ENTITY_LABELS[key] || key;
}

function isNumericMetric(value) {
  return typeof value === 'number' && Number.isFinite(value);
}

function collectAvailableMetrics(summaries) {
  // Union of numeric keys across all summaries — handles fields that only
  // appear on some days (e.g. activity metrics on workout days).
  const keys = new Set();
  for (const s of summaries) {
    for (const [k, v] of Object.entries(s)) {
      if (ENTITY_EXCLUDE.has(k)) continue;
      if (isNumericMetric(v)) keys.add(k);
    }
  }
  return [...keys].sort((a, b) => entityLabel(a).localeCompare(entityLabel(b)));
}

function populateEntityMetrics() {
  const container = document.getElementById('entities-metrics');
  if (!container) return;
  if (!dashboardData || !dashboardData.summaries?.length) {
    container.innerHTML = '<em>No cached daily summaries yet — run the fetcher first.</em>';
    return;
  }
  const metrics = collectAvailableMetrics(dashboardData.summaries);
  if (!metrics.length) {
    container.innerHTML = '<em>No numeric metrics found in the cache.</em>';
    return;
  }
  // Preserve any existing selections across re-populations
  const previouslyChecked = new Set(
    [...container.querySelectorAll('input[type=checkbox]:checked')].map(el => el.value)
  );
  container.innerHTML = metrics.map(k => {
    const checked = previouslyChecked.has(k) ? 'checked' : '';
    return `<label><input type="checkbox" value="${escapeHtml(k)}" ${checked}> ${escapeHtml(entityLabel(k))}</label>`;
  }).join('');
}

function selectedEntityMetrics() {
  return [...document.querySelectorAll('#entities-metrics input[type=checkbox]:checked')]
    .map(el => el.value);
}

function renderEntitiesChart() {
  const container = document.getElementById('entities-chart-container');
  const emptyMsg = document.getElementById('entities-empty');
  try {
    const metrics = selectedEntityMetrics();
    const days = parseInt(document.getElementById('entities-days').value, 10);
    const type = document.getElementById('entities-type').value;

    if (!metrics.length || !dashboardData?.summaries) {
      container.classList.remove('active');
      emptyMsg.textContent = 'Pick at least one metric, then click Build.';
      emptyMsg.style.display = '';
      return;
    }

    const sorted = [...dashboardData.summaries]
      .sort((a, b) => a.date.localeCompare(b.date))
      .slice(-days);
    const labels = sorted.map(s => s.date.slice(5));

    const datasets = metrics.map((key, i) => {
      const color = ENTITY_COLORS[i % ENTITY_COLORS.length];
      return {
        label: entityLabel(key),
        data: sorted.map(s => (s[key] != null ? s[key] : null)),
        borderColor: color,
        backgroundColor: type === 'bar' ? color : color + '22',
        tension: 0.3,
        spanGaps: true,
        pointRadius: type === 'line' ? 3 : 0,
        borderWidth: 2,
      };
    });

    // Show the container BEFORE instantiating so Chart.js can measure the canvas.
    container.classList.add('active');
    emptyMsg.style.display = 'none';

    // Bulletproof rebuild: tear down the tracked chart, then REPLACE the canvas
    // element with a brand-new one. A fresh <canvas> can never be "already in
    // use" and carries no stale Chart.js / context state — this sidesteps every
    // canvas-reuse failure on the 2nd+ build.
    if (entitiesChart) {
      try { entitiesChart.destroy(); } catch (e) { console.warn('destroy failed', e); }
      entitiesChart = null;
    }
    let canvas = document.getElementById('entities-chart');
    if (canvas) {
      const fresh = canvas.cloneNode(false); // same id/attrs, no chart bound
      canvas.replaceWith(fresh);
      canvas = fresh;
    }
    const stuck = Chart.getChart(canvas); // paranoia: nothing should be bound
    if (stuck) { try { stuck.destroy(); } catch (e) { /* ignore */ } }

    entitiesChart = new Chart(canvas, {
      type,
      data: { labels, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        scales: commonScales(),
        plugins: commonPlugins(),
      },
    });
  } catch (err) {
    // Surface ANY failure on the page so it's visible without DevTools.
    console.error('entities chart build failed', err);
    if (container) container.classList.remove('active');
    if (emptyMsg) {
      emptyMsg.textContent = 'Chart build error: ' + (err && err.message ? err.message : String(err));
      emptyMsg.style.display = '';
    }
  }
}

// Wire up Entities controls (deferred so DOM exists)
document.getElementById('entities-build')?.addEventListener('click', renderEntitiesChart);
document.getElementById('entities-clear')?.addEventListener('click', () => {
  document.querySelectorAll('#entities-metrics input[type=checkbox]')
    .forEach(el => { el.checked = false; });
  const canvas = document.getElementById('entities-chart');
  const existing = entitiesChart || Chart.getChart(canvas);
  if (existing) {
    try { existing.destroy(); } catch (e) { console.warn('entities chart destroy failed', e); }
  }
  entitiesChart = null;
  document.getElementById('entities-chart-container').classList.remove('active');
  const emptyMsg = document.getElementById('entities-empty');
  emptyMsg.textContent = 'No chart yet — pick at least one metric and click Build.';
  emptyMsg.style.display = '';
});

// Re-populate the metric list whenever the tab is opened (handles the case
// where dashboardData loaded after the initial render)
document.querySelector('.tab-btn[data-tab="entities"]')?.addEventListener('click', populateEntityMetrics);

// Wire up the Journal tab the first time it's opened (attaches the Save/Clear
// click handlers inside ensureJournalTab; without this the buttons do nothing)
document.querySelector('.tab-btn[data-tab="journal"]')?.addEventListener('click', ensureJournalTab);

// ---- AI Scan ----

// Keep an open info tooltip inside the viewport: nudge it sideways (via the
// --tt-dx custom property) and flip it below its icon when there's no room
// above. Delegated, so tooltips added by later renders are covered too.
function positionInfoTooltip(icon) {
  const tip = icon.querySelector('.info-tooltip');
  if (!tip) return;
  tip.style.setProperty('--tt-dx', '0px');
  tip.classList.remove('tt-below');
  const margin = 8;
  const r = tip.getBoundingClientRect();
  const vw = document.documentElement.clientWidth;
  let dx = 0;
  if (r.left < margin) dx = margin - r.left;
  else if (r.right > vw - margin) dx = (vw - margin) - r.right;
  if (dx) tip.style.setProperty('--tt-dx', `${Math.round(dx)}px`);
  if (r.top < margin) tip.classList.add('tt-below');
}
['mouseover', 'focusin'].forEach(evt => document.addEventListener(evt, e => {
  const icon = e.target.closest?.('.info-icon');
  if (icon) positionInfoTooltip(icon);
}));

function safeRender(name, fn) {
  try { fn(); }
  catch (e) { console.error(`Renderer "${name}" failed:`, e); }
}

async function loadVisualizations(start, end) {
  const epoch = loadEpoch;
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const res = await fetch(`/api/visualizations?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    vizData = data;
    safeRender('acwr', () => renderAcwrChart(vizData.training));
    safeRender('readiness', () => renderReadinessChart(vizData.training));
    safeRender('heatAcclimation', () => renderHeatAcclimationChart(vizData.training));
    safeRender('sleepTimeline', () => renderSleepTimeline(vizData.sleep_timeline));
    safeRender('sleepWindow',   () => renderSleepWindow(vizData.sleep_timeline));
    safeRender('bodyComp', () => renderBodyComposition(vizData.body_composition));
    safeRender('bodyCompDetail', () => renderBodyCompositionDetail(vizData.body_composition));
    safeRender('behaviorImpact', () => renderBehaviorImpact(vizData.behavior_impact, activeBehaviorMetric));
    safeRender('anomalyCalendar', () => renderAnomalyCalendar(vizData.anomaly_calendar));
    safeRender('hrZones', () => renderHrZones(vizData.hr_zones));
    safeRender('correlationMatrix', () => renderCorrelationMatrix(vizData.correlations));
    safeRender('fitnessTrajectory', () => renderFitnessTrajectory(vizData.fitness_trajectory));
  } catch (e) {
    console.error('Visualizations load failed:', e);
  }
}

async function loadIntradayHeatmap(metric) {
  const epoch = loadEpoch;
  try {
    const res = await fetch(withUser(`/api/intraday/heatmap?metric=${metric}&days=14`));
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    renderIntradayHeatmap(data);
  } catch (e) {
    console.error('Intraday heatmap load failed:', e);
  }
}

function renderAcwrChart(training) {
  const ts = training?.training_status || [];
  const labels = ts.map(r => r.date.slice(5));

  destroyAux('acwr');
  if (setChartEmpty('acwr-chart', ts.length === 0,
    'No training-load data — your device isn’t reporting training status.')) return;
  const ctx = document.getElementById('acwr-chart');
  if (!ctx) return;
  auxCharts.acwr = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: 'Acute load (7d)',
          data: ts.map(r => r.acute_load ?? null),
          borderColor: tc('#f87171'),
          backgroundColor: tc('rgba(248,113,113,0.1)'),
          tension: 0.3, spanGaps: true, yAxisID: 'y',
        },
        {
          label: 'Chronic load (28d)',
          data: ts.map(r => r.chronic_load ?? null),
          borderColor: tc('#4f9cf9'),
          backgroundColor: tc('rgba(79,156,249,0.1)'),
          tension: 0.3, spanGaps: true, yAxisID: 'y',
        },
        {
          label: 'ACWR (%)',
          data: ts.map(r => r.acwr_percent ?? null),
          borderColor: tc('#fbbf24'),
          backgroundColor: 'transparent',
          borderDash: [4, 4],
          tension: 0.3, spanGaps: true, yAxisID: 'y1',
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: commonScales().x,
        y: { ...commonScales('load').y, position: 'left' },
        y1: { ...commonScales('ACWR %').y, position: 'right', grid: { drawOnChartArea: false } },
      },
      plugins: commonPlugins(),
    },
  });
}

function renderReadinessChart(training) {
  const tr = training?.training_readiness || [];
  const labels = tr.map(r => r.date.slice(5));

  destroyAux('readiness');
  if (setChartEmpty('readiness-chart', tr.length === 0,
    'No training-readiness data — your device isn’t reporting it.')) return;
  const ctx = document.getElementById('readiness-chart');
  if (!ctx) return;
  auxCharts.readiness = new Chart(ctx, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        { label: 'Sleep',     data: tr.map(r => r.f_sleep ?? 0),    backgroundColor: tc('#4f9cf9') },
        { label: 'Recovery',  data: tr.map(r => r.f_recovery ?? 0), backgroundColor: tc('#34d399') },
        { label: 'ACWR',      data: tr.map(r => r.f_acwr ?? 0),     backgroundColor: tc('#fbbf24') },
        { label: 'Stress',    data: tr.map(r => r.f_stress ?? 0),   backgroundColor: tc('#f87171') },
        { label: 'HRV',       data: tr.map(r => r.f_hrv ?? 0),      backgroundColor: tc('#7c6af7') },
        {
          label: 'Score',
          type: 'line',
          data: tr.map(r => r.score ?? null),
          borderColor: tc('#e2e8f0'),
          backgroundColor: 'transparent',
          tension: 0.3, spanGaps: true, pointRadius: 3,
          yAxisID: 'y1',
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { stacked: true, ...commonScales().x },
        y: { stacked: true, ...commonScales('factor %').y, beginAtZero: true },
        y1: { ...commonScales('score').y, position: 'right', min: 0, max: 100, grid: { drawOnChartArea: false } },
      },
      plugins: commonPlugins(),
    },
  });
}

function renderHeatAcclimationChart(training) {
  const ts = training?.training_status || [];
  const section = document.getElementById('heat-acclimation-section');
  // Only days where Garmin actually reported an acclimation percentage
  const pts = ts.filter(r => r.heat_acclimation != null || r.altitude_acclimation != null);
  if (!pts.length) {
    if (section) section.style.display = 'none';
    destroyAux('heatAcclimation');
    return;
  }
  if (section) section.style.display = '';

  const labels = pts.map(r => r.date.slice(5));
  const hasAltitude = pts.some(r => r.altitude_acclimation != null);
  const datasets = [
    {
      label: 'Heat acclimation (%)',
      data: pts.map(r => r.heat_acclimation ?? null),
      borderColor: tc('#f97316'),
      backgroundColor: tc('rgba(249,115,22,0.15)'),
      fill: true,
      tension: 0.3, spanGaps: true, pointRadius: 2,
    },
  ];
  if (hasAltitude) {
    datasets.push({
      label: 'Altitude acclimation (%)',
      data: pts.map(r => r.altitude_acclimation ?? null),
      borderColor: tc('#4f9cf9'),
      backgroundColor: 'transparent',
      tension: 0.3, spanGaps: true, pointRadius: 2,
    });
  }

  destroyAux('heatAcclimation');
  const ctx = document.getElementById('heat-acclimation-chart');
  if (!ctx) return;
  auxCharts.heatAcclimation = new Chart(ctx, {
    type: 'line',
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: commonScales().x,
        y: { ...commonScales('% acclimated').y, beginAtZero: true, suggestedMax: 100 },
      },
      plugins: commonPlugins(),
    },
  });
}

function renderSleepTimeline(timeline) {
  const data = timeline || [];
  const labels = data.map(r => r.date.slice(5));

  destroyAux('sleepTimeline');
  const ctx = document.getElementById('sleep-timeline-chart');
  if (!ctx) return;

  // Plot bedtime (hours past noon, e.g. 23:00 = 23) and waketime separately.
  // To get meaningful "sleep band", plot bedtime as start, waketime as end.
  auxCharts.sleepTimeline = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: 'Bedtime',
          data: data.map(r => r.bedtime),
          borderColor: tc('#7c6af7'),
          backgroundColor: 'transparent',
          tension: 0.25,
          pointRadius: 3, spanGaps: true,
        },
        {
          label: 'Waketime',
          data: data.map(r => r.waketime),
          borderColor: tc('#fbbf24'),
          backgroundColor: 'transparent',
          tension: 0.25,
          pointRadius: 3, spanGaps: true,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: commonScales().x,
        y: {
          ...commonScales('hour of day').y,
          ticks: {
            color: tc('#8892a4'),
            callback: v => {
              const h = ((v % 24) + 24) % 24;
              return `${Math.floor(h).toString().padStart(2, '0')}:${Math.round((h % 1) * 60).toString().padStart(2, '0')}`;
            },
          },
          reverse: false,
        },
      },
      plugins: commonPlugins({
        tooltip: {
          backgroundColor: tc('#22263a'),
          borderColor: tc('#2e3350'),
          borderWidth: 1,
          titleColor: tc('#e2e8f0'),
          bodyColor: tc('#8892a4'),
          callbacks: {
            label: ctx => {
              const v = ctx.parsed.y;
              if (v == null) return `${ctx.dataset.label}: —`;
              const h = ((v % 24) + 24) % 24;
              const hh = Math.floor(h).toString().padStart(2, '0');
              const mm = Math.round((h % 1) * 60).toString().padStart(2, '0');
              return `${ctx.dataset.label}: ${hh}:${mm}`;
            },
          },
        },
      }),
    },
  });
}

function renderSleepWindow(timeline) {
  destroyAux('sleepWindow');
  const ctx = document.getElementById('sleep-window-chart');
  if (!ctx || !timeline?.length) return;

  // Newest night at top — reverse so Chart.js (top→bottom) shows most recent first.
  const rows = [...timeline].reverse().slice(0, 30);
  const labels = rows.map(r => r.date.slice(5));

  const fmtH = h => {
    const hh = Math.floor(((h % 24) + 24) % 24);
    const mm = String(Math.round((h % 1) * 60)).padStart(2, '0');
    return hh < 12 ? `${hh || 12}:${mm} AM` : `${hh === 12 ? 12 : hh - 12}:${mm} PM`;
  };

  const barData  = rows.map(r => {
    const bed  = r.bedtime;                              // e.g. 23.2
    const wake = r.waketime < 12 ? r.waketime + 24 : r.waketime; // e.g. 7.3 → 31.3
    return [bed, wake];
  });

  const scoreColor = s => {
    if (s == null) return tc('rgba(120,130,150,0.55)');
    if (s >= 80)   return tc('rgba(34,197,94,0.65)');
    if (s >= 60)   return tc('rgba(234,179,8,0.65)');
    return             tc('rgba(239,68,68,0.65)');
  };
  const colors = rows.map(r => scoreColor(r.score));

  auxCharts.sleepWindow = new Chart(ctx, {
    type: 'bar',
    data: {
      labels,
      datasets: [{
        label: 'Sleep window',
        data: barData,
        backgroundColor: colors,
        borderColor: colors.map(c => c.replace('0.65', '0.9')),
        borderWidth: 1,
        borderSkipped: false,
        borderRadius: 3,
      }],
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: {
          min: 19, max: 33,
          ticks: {
            stepSize: 1,
            color: tc('#8892a4'),
            callback: v => {
              const h = ((v % 24) + 24) % 24;
              if (h === 0)  return 'Midnight';
              if (h === 12) return 'Noon';
              return h < 12 ? `${h}am` : `${h - 12}pm`;
            },
          },
          grid: { color: tc('rgba(255,255,255,0.06)') },
        },
        y: { ticks: { color: tc('#8892a4'), font: { size: 11 } }, grid: { color: tc('rgba(255,255,255,0.04)') } },
      },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: tc('#22263a'),
          borderColor: tc('#2e3350'),
          borderWidth: 1,
          titleColor: tc('#e2e8f0'),
          bodyColor: tc('#8892a4'),
          callbacks: {
            title: items => items[0].label,
            label: item => {
              const [b, w] = item.raw;
              const score  = rows[item.dataIndex]?.score;
              const parts  = [`Bed: ${fmtH(b)}  →  Wake: ${fmtH(w)}`, `Duration: ${(w - b).toFixed(1)} h`];
              if (score != null) parts.push(`Sleep score: ${score}`);
              return parts;
            },
          },
        },
      },
    },
  });
}

// Median of the last `n` non-null values up to each index (null until the
// first value appears). Used to steady noisy bio-impedance readings.
function _rollingMedian(values, n) {
  const seen = [];
  return values.map(v => {
    if (v != null && Number.isFinite(Number(v))) seen.push(Number(v));
    if (!seen.length) return null;
    const win = seen.slice(-n).sort((a, b) => a - b);
    const mid = Math.floor(win.length / 2);
    return win.length % 2 ? win[mid] : (win[mid - 1] + win[mid]) / 2;
  });
}

function renderBodyComposition(records) {
  const data = records || [];
  const labels = data.map(r => r.date.slice(5));

  destroyAux('bodyComp');
  if (setChartEmpty('body-comp-chart', data.length === 0,
    'No body-composition readings in this window — try a longer range.')) return;
  const ctx = document.getElementById('body-comp-chart');
  if (!ctx) return;

  auxCharts.bodyComp = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: 'Weight (kg)',
          data: data.map(r => r.weight ?? null),
          borderColor: tc('#4f9cf9'),
          backgroundColor: tc('rgba(79,156,249,0.1)'),
          tension: 0.3, spanGaps: true, yAxisID: 'y',
        },
        {
          label: 'Body fat % (each scan)',
          data: data.map(r => r.body_fat ?? null),
          borderColor: tc('#f87171') + '66',
          backgroundColor: tc('#f87171'),
          borderWidth: 1, pointRadius: 2,
          tension: 0.3, spanGaps: true, yAxisID: 'y1',
        },
        {
          // Bio-impedance body fat swings ±1-2 points with hydration and time
          // of day, so the trend is the median of the last 3 scans.
          label: 'Body fat % trend (median of last 3)',
          data: _rollingMedian(data.map(r => r.body_fat ?? null), 3),
          borderColor: tc('#f87171'),
          backgroundColor: 'transparent',
          borderWidth: 2.5, pointRadius: 0,
          tension: 0.3, spanGaps: true, yAxisID: 'y1',
        },
        {
          label: 'Muscle mass',
          data: data.map(r => r.muscle_mass ?? null),
          borderColor: tc('#34d399'),
          backgroundColor: 'transparent',
          tension: 0.3, spanGaps: true, yAxisID: 'y',
          borderDash: [4, 4],
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: commonScales().x,
        y: { ...commonScales('kg').y, position: 'left' },
        y1: { ...commonScales('%').y, position: 'right', grid: { drawOnChartArea: false } },
      },
      plugins: commonPlugins(),
    },
  });
}

// Body water / bone mass / visceral fat only arrive from smart-scale weigh-ins
// (watch-entered weights leave them null), so the whole section stays hidden
// until at least one reading carries a detail field.
function renderBodyCompositionDetail(records) {
  const section = document.getElementById('body-comp-detail-section');
  if (!section) return;
  const data = (records || []).filter(r =>
    r.body_water != null || r.bone_mass != null || r.visceral_fat != null);
  destroyAux('bodyCompDetail');
  if (data.length === 0) { section.style.display = 'none'; return; }
  section.style.display = '';

  const ctx = document.getElementById('body-comp-detail-chart');
  if (!ctx) return;
  const labels = data.map(r => r.date.slice(5));

  auxCharts.bodyCompDetail = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: 'Body water %',
          data: data.map(r => r.body_water ?? null),
          borderColor: tc('#38bdf8'),
          backgroundColor: tc('rgba(56,189,248,0.1)'),
          tension: 0.3, spanGaps: true, yAxisID: 'y',
        },
        {
          label: 'Bone mass (kg)',
          data: data.map(r => r.bone_mass ?? null),
          borderColor: tc('#a78bfa'),
          backgroundColor: 'transparent',
          tension: 0.3, spanGaps: true, yAxisID: 'y1',
          borderDash: [4, 4],
        },
        {
          label: 'Visceral fat (rating)',
          data: data.map(r => r.visceral_fat ?? null),
          borderColor: tc('#fbbf24'),
          backgroundColor: 'transparent',
          tension: 0.3, spanGaps: true, yAxisID: 'y1',
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: commonScales().x,
        y: { ...commonScales('%').y, position: 'left' },
        y1: { ...commonScales().y, position: 'right', grid: { drawOnChartArea: false } },
      },
      plugins: commonPlugins(),
    },
  });
}

// ---- Scale Detail (Bluetooth scale readings — fat mass / fat-free mass / BMR) ----
// Sourced from GET /api/scale-readings, distinct from the body-composition
// series above (which comes from daily_summaries / Garmin-synced weigh-ins).
// Server-decoded bio-impedance extras only exist for readings taken through
// the in-app Bluetooth scan, so the section stays hidden until one exists.
// ---------------------------------------------------------------------------
// Overnight physiology (GET /api/overnight)
//
// Derived from the per-sample sleep_intraday series, which the fetcher only
// began recording at a point in time — so a window can legitimately be partly
// or wholly empty, and both sections stay hidden rather than rendering blanks.
// ---------------------------------------------------------------------------
async function loadOvernight(start, end) {
  const epoch = loadEpoch;
  const sections = ['overnight-hr-section', 'overnight-quality-section']
    .map(id => document.getElementById(id));
  if (!sections[0]) return;
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const res = await fetch(`/api/overnight?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    renderOvernight(data);
  } catch (e) {
    console.error('Overnight load failed:', e);
    sections.forEach(sec => { if (sec) sec.style.display = 'none'; });
  }
}

function renderOvernight(data) {
  const hrSection = document.getElementById('overnight-hr-section');
  const qualitySection = document.getElementById('overnight-quality-section');
  destroyAux('overnightHr');
  destroyAux('overnightQuality');
  const nights = (data && data.available && data.nights) || [];
  const labels = nights.map(n => (n.night_of || '').slice(5, 10));

  // Each section is gated on its OWN metrics: a watch that reports sleep HR
  // but no pulse-ox should still get the heart-rate chart.
  const hasHr = nights.some(n => n.hr_dip_pct != null);
  const hasQuality = nights.some(n => n.desat_index_per_hour != null || n.waso_minutes != null);

  if (hrSection) {
    hrSection.style.display = hasHr ? '' : 'none';
    if (hasHr) {
      const ctx = document.getElementById('overnight-hr-chart');
      if (ctx) {
        auxCharts.overnightHr = new Chart(ctx, {
          type: 'bar',
          data: {
            labels,
            datasets: [
              {
                label: 'HR fall to overnight low (%)',
                data: nights.map(n => n.hr_dip_pct ?? null),
                backgroundColor: tc('rgba(96,165,250,0.55)'),
                borderColor: tc('#60a5fa'),
                borderWidth: 1,
                yAxisID: 'y',
              },
              {
                label: 'Low arrived at (% of night)',
                type: 'line',
                data: nights.map(n => n.hr_nadir_pct_of_night ?? null),
                borderColor: tc('#f59e0b'),
                backgroundColor: 'transparent',
                tension: 0.3, spanGaps: true, pointRadius: 2,
                yAxisID: 'y1',
              },
            ],
          },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            scales: {
              x: commonScales().x,
              y: { ...commonScales('% fall').y, position: 'left', beginAtZero: true },
              y1: {
                ...commonScales('% of night').y, position: 'right',
                min: 0, max: 100, grid: { drawOnChartArea: false },
              },
            },
            plugins: commonPlugins(),
          },
        });
      }
    }
    renderOvernightScreening((data && data.screening) || []);
  }

  if (qualitySection) {
    qualitySection.style.display = hasQuality ? '' : 'none';
    if (hasQuality) {
      const ctx = document.getElementById('overnight-quality-chart');
      if (ctx) {
        auxCharts.overnightQuality = new Chart(ctx, {
          type: 'bar',
          data: {
            labels,
            datasets: [
              {
                label: 'SpO2 drops / hour (device-estimated)',
                data: nights.map(n => n.desat_index_per_hour ?? null),
                backgroundColor: tc('rgba(248,113,113,0.5)'),
                borderColor: tc('#f87171'),
                borderWidth: 1,
                yAxisID: 'y',
              },
              {
                label: 'Awake after sleep onset (min)',
                type: 'line',
                data: nights.map(n => n.waso_minutes ?? null),
                borderColor: tc('#a78bfa'),
                backgroundColor: 'transparent',
                tension: 0.3, spanGaps: true, pointRadius: 2,
                yAxisID: 'y1',
              },
            ],
          },
          options: {
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            scales: {
              x: commonScales().x,
              y: { ...commonScales('drops / h').y, position: 'left', beginAtZero: true },
              y1: {
                ...commonScales('minutes').y, position: 'right',
                beginAtZero: true, grid: { drawOnChartArea: false },
              },
            },
            plugins: commonPlugins(),
          },
        });
      }
    }
  }

}

// The screening notes are the only place this section states a threshold
// rather than a personal comparison, so each one carries its own wording
// about what it is not. Rendered as text, never as HTML.
function renderOvernightScreening(signals) {
  const host = document.getElementById('overnight-screening');
  if (!host) return;
  host.innerHTML = '';
  (signals || []).forEach(sig => {
    const div = document.createElement('div');
    div.className = 'alert';
    const title = document.createElement('b');
    title.textContent = (sig.signal || '').replace(/_/g, ' ');
    div.appendChild(title);
    const body = document.createElement('div');
    body.className = 'small';
    body.textContent = sig.interpretation || '';
    div.appendChild(body);
    host.appendChild(div);
  });
}

// ---- Activity vs current evidence (fitness guideline tiles) ----

async function loadFitnessGuidelines() {
  const epoch = loadEpoch;
  try {
    const res = await fetch(withUser('/api/fitness'));
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    safeRender('fitnessGuidelines', () => renderFitnessGuidelines(data));
  } catch (e) {
    console.error('Fitness guidelines load failed:', e);
  }
}

// Tile copy, per UI language. The page language is "en" unless the zh-CN
// localization (i18n.js) set <html lang="zh-CN">; tile text is built from
// numbers, so the exact-string DOM catalog can't translate it — it lives here.
// zh-CN wording is machine-assisted; native review welcome.
const _FG_TEXT = {
  en: {
    header: 'Activity vs Current Evidence',
    sub: 'Your recent data against the research behind each target',
    tier: t => `Tier ${t}`,
    steps: { title: 'Daily steps', unit: 'median/day',
      sub: f => `${f.pct_days_ge_7000}% of days ≥7,000 · last ${f.days} days`,
      meets: 'At ~7k', short: n => `${n} short` },
    mvpa: { title: 'Weekly activity', unit: 'min (vigorous ×2)',
      pattern: { regular: 'Spread across the week', weekend_warrior: 'Mostly in 1–2 days. Counts the same', below_guideline: 'Below the WHO 150-minute target' },
      active: d => `${d} active days`, meets: 'Meets WHO', of: t => `of ${t}` },
    vig: { title: 'Vigorous bursts', unit: 'days', sub: 'Try about 3 bursts of 1–2 min a day: fast stairs, a brisk uphill walk', label: 'Idea' },
    strength: { title: 'Strength training', unit: 'days/week',
      sub: m => `${m} min/week · target ≥2 days, 30–60 min. Recorded sessions only`,
      meets: 'Meets WHO', below: 'Below 2 days' },
    hrv: { title: 'HRV readiness', unit: 'ms, 7-day',
      guidance: { below_normal: 'Favour low intensity / recovery until it returns to range', within_normal: 'Train as planned', above_normal: 'Above range. Train as planned; not by itself a reason to push harder' },
      sparse: ' · sparse baseline',
      label: { below_normal: 'Below range', within_normal: 'In range', above_normal: 'Above range' } },
    cadence: { title: 'Walking cadence', unit: 'steps/min, best 30 min',
      sub: f => `${f.days_ge_100_spm} of ${f.days} days had a brisk 30-min bout (≥100 steps/min)`,
      good: '≥1 a week', rare: 'Rare' },
    rhr: { title: 'Resting HR trend', unit: 'bpm',
      sub: (now, then) => `${now} now vs ${then} two months ago (medians)`,
      label: { falling: 'Falling', rising: 'Rising', stable: 'Stable' } },
  },
  'zh-CN': {
    header: '活动数据与最新研究对照',
    sub: '将你近期的数据与每项目标背后的研究进行对照',
    tier: t => `${t} 级证据`,
    steps: { title: '每日步数', unit: '中位数/天',
      sub: f => `${f.pct_days_ge_7000}% 的天数 ≥7,000 步 · 近 ${f.days} 天`,
      meets: '已达约 7 千步', short: n => `还差 ${n} 步` },
    mvpa: { title: '每周活动量', unit: '分钟（高强度 ×2）',
      pattern: { regular: '分散在一周各天', weekend_warrior: '集中在 1–2 天完成，效果相同', below_guideline: '低于 WHO 每周 150 分钟目标' },
      active: d => `${d} 个活跃日`, meets: '达到 WHO 标准', of: t => `目标 ${t}` },
    vig: { title: '短时高强度活动', unit: '天', sub: '每天尝试约 3 次、每次 1–2 分钟的快速活动：快速爬楼梯、快步上坡', label: '建议' },
    strength: { title: '力量训练', unit: '天/周',
      sub: m => `${m} 分钟/周 · 目标 ≥2 天、30–60 分钟。仅统计手表记录的训练`,
      meets: '达到 WHO 标准', below: '少于 2 天' },
    hrv: { title: 'HRV 准备度', unit: '毫秒，7 天',
      guidance: { below_normal: '以低强度或恢复为主，直到回到正常范围', within_normal: '按计划训练', above_normal: '高于正常范围。按计划训练；这本身不是加量的理由' },
      sparse: ' · 基线数据较少',
      label: { below_normal: '低于范围', within_normal: '在范围内', above_normal: '高于范围' } },
    cadence: { title: '步行步频', unit: '步/分钟，最佳 30 分钟',
      sub: f => `${f.days} 天中有 ${f.days_ge_100_spm} 天出现 30 分钟快走（≥100 步/分钟）`,
      good: '每周 ≥1 次', rare: '较少' },
    rhr: { title: '静息心率趋势', unit: '次/分',
      sub: (now, then) => `当前 ${now}，两个月前 ${then}（中位数）`,
      label: { falling: '下降', rising: '上升', stable: '稳定' } },
  },
};

function _fgLang() {
  return document.documentElement.lang === 'zh-CN' ? 'zh-CN' : 'en';
}

function _fgTile(f) {
  const L = _FG_TEXT[_fgLang()];
  const n = (v, d = 0) => (v == null ? '—' : Number(v).toLocaleString(undefined, { maximumFractionDigits: d }));
  switch (f.kind) {
    case 'steps': return {
      title: L.steps.title, value: n(f.median_steps), unit: L.steps.unit,
      sub: L.steps.sub(f),
      status: f.status === 'meets' ? 'good' : 'warn',
      label: f.status === 'meets' ? L.steps.meets : L.steps.short(n(f.steps_to_target)),
    };
    case 'weekly_mvpa': return {
      title: L.mvpa.title, value: n(f.mvpa_equiv), unit: L.mvpa.unit,
      sub: `${L.mvpa.pattern[f.pattern] || f.pattern} · ${L.mvpa.active(f.active_days)}`,
      status: f.pattern === 'below_guideline' ? 'warn' : 'good',
      label: f.pattern === 'below_guideline' ? L.mvpa.of(f.who_target) : L.mvpa.meets,
    };
    case 'vigorous_bursts': return {
      title: L.vig.title, value: `${f.vigorous_days}/${f.days}`, unit: L.vig.unit,
      sub: L.vig.sub, status: 'neutral', label: L.vig.label,
    };
    case 'strength': return {
      title: L.strength.title, value: n(f.days_per_week, 1), unit: L.strength.unit,
      sub: L.strength.sub(n(f.minutes_per_week)),
      status: f.status === 'meets' ? 'good' : 'warn',
      label: f.status === 'meets' ? L.strength.meets : L.strength.below,
    };
    case 'hrv_readiness': return {
      title: L.hrv.title, value: n(f.rolling_7d_ms, 1), unit: L.hrv.unit,
      sub: (L.hrv.guidance[f.status] || f.guidance || '') + (f.baseline_low_confidence ? L.hrv.sparse : ''),
      status: f.status === 'below_normal' ? 'warn' : f.status === 'within_normal' ? 'good' : 'neutral',
      label: L.hrv.label[f.status] || f.status,
    };
    case 'cadence': {
      const good = f.days_ge_100_spm >= f.days / 7;
      return {
        title: L.cadence.title, value: n(f.median_best_30min_spm), unit: L.cadence.unit,
        sub: L.cadence.sub(f), status: good ? 'good' : 'neutral',
        label: good ? L.cadence.good : L.cadence.rare,
      };
    }
    case 'rhr_trend': return {
      title: L.rhr.title, value: `${f.change_bpm > 0 ? '+' : ''}${n(f.change_bpm, 1)}`, unit: L.rhr.unit,
      sub: L.rhr.sub(n(f.recent_median_rhr, 1), n(f.earlier_median_rhr, 1)),
      status: f.direction === 'falling' ? 'good' : f.direction === 'rising' ? 'warn' : 'neutral',
      label: L.rhr.label[f.direction] || f.direction,
    };
    default: return null;
  }
}

function renderFitnessGuidelines(data) {
  const section = document.getElementById('fitness-guidelines-section');
  const grid = document.getElementById('fitness-guidelines-grid');
  if (!section || !grid) return;
  const L = _FG_TEXT[_fgLang()];
  if (_fgLang() !== 'en') {
    // Header text is static HTML with an info icon inside the <h2>; swap only
    // the leading text node so the icon + tooltip survive.
    const h2 = section.querySelector('.chart-header h2');
    if (h2 && h2.firstChild && h2.firstChild.nodeType === Node.TEXT_NODE) h2.firstChild.nodeValue = `${L.header} `;
    const sub = section.querySelector('.chart-header .chart-sub');
    if (sub) sub.textContent = L.sub;
  }
  const tiles = (data?.findings || []).map(f => [f, _fgTile(f)]).filter(([, t]) => t);
  section.style.display = tiles.length ? '' : 'none';
  if (typeof refreshCategoryVisibility === 'function') refreshCategoryVisibility();
  grid.innerHTML = tiles.map(([f, t]) => `
    <div class="fg-tile fg-${t.status}">
      <div class="fg-head">
        <span class="fg-title">${escapeHtml(t.title)}</span>
        <span class="fg-tier" title="${escapeHtml(f.citation || '')}">${escapeHtml(L.tier(f.evidence_tier || '?'))}</span>
      </div>
      <div class="fg-value">${escapeHtml(String(t.value))}<small>${escapeHtml(t.unit)}</small></div>
      <div class="fg-sub">${escapeHtml(t.sub)}</div>
      <span class="fg-status">${escapeHtml(t.label)}</span>
    </div>`).join('');
}

async function loadScaleDetail(start, end) {
  const epoch = loadEpoch;
  const section = document.getElementById('scale-detail-section');
  if (!section) return;
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const res = await fetch(`/api/scale-readings?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    renderScaleDetail(data.readings || []);
  } catch (e) {
    console.error('Scale-detail load failed:', e);
    section.style.display = 'none';
  }
}

// ---- Peak Time of Day ----
const _PEAK_SIGNAL_LABELS = {
  stress: 'Stress',
  body_battery: 'Body Battery',
  energy: 'Energy check-ins',
  checkins: 'Energy check-ins',
  glucose: 'Glucose TIR',
  glucose_tir: 'Glucose TIR',
};

async function loadPeakTime(start, end) {
  const epoch = loadEpoch;
  const section = document.getElementById('peak-time-section');
  if (!section) return;
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const res = await fetch(`/api/peak-time?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return;
    renderPeakTime(data);
  } catch (e) {
    console.error('Peak time load failed:', e);
    destroyAux('peakTime');
    section.style.display = 'none';
  }
}

function renderPeakTime(data) {
  const section = document.getElementById('peak-time-section');
  if (!section) return;
  destroyAux('peakTime');
  const hours = data?.hours || [];
  if (!data || !data.available || !hours.length) {
    section.style.display = 'none';
    return;
  }
  section.style.display = '';

  const badges = document.getElementById('peak-time-badges');
  if (badges) {
    const parts = [];
    if (data.peak_window?.label) {
      const idx = data.peak_window.index != null ? ` (${Math.round(data.peak_window.index)})` : '';
      parts.push(`<span class="peak-badge peak-good">Peak: ${escapeHtml(String(data.peak_window.label))}${idx}</span>`);
    }
    if (data.slump_window?.label) {
      const idx = data.slump_window.index != null ? ` (${Math.round(data.slump_window.index)})` : '';
      parts.push(`<span class="peak-badge peak-warn">Slump: ${escapeHtml(String(data.slump_window.label))}${idx}</span>`);
    }
    if (data.days_covered != null) {
      parts.push(`<span class="peak-badge">${Number(data.days_covered)} days</span>`);
    }
    for (const sig of (data.signals_used || [])) {
      const lbl = _PEAK_SIGNAL_LABELS[sig] || String(sig).replace(/_/g, ' ');
      parts.push(`<span class="peak-badge peak-sig">${escapeHtml(lbl)}</span>`);
    }
    badges.innerHTML = parts.join('');
  }

  const ctx = document.getElementById('peak-time-chart');
  if (!ctx) return;
  const labels = hours.map(h => h.label || `${String(h.hour).padStart(2, '0')}:00`);
  const sky = tc('#38bdf8');
  auxCharts.peakTime = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: '95% CI',
          data: hours.map(h => h.ci_high ?? null),
          borderColor: sky + '55',
          backgroundColor: sky + '22',
          borderWidth: 1,
          borderDash: [4, 4],
          pointRadius: 0,
          tension: 0.3,
          fill: '+1',
          spanGaps: true,
        },
        {
          label: '_ci_low',
          data: hours.map(h => h.ci_low ?? null),
          borderColor: sky + '55',
          backgroundColor: 'transparent',
          borderWidth: 1,
          borderDash: [4, 4],
          pointRadius: 0,
          tension: 0.3,
          fill: false,
          spanGaps: true,
        },
        {
          label: 'Peak-Time Index',
          data: hours.map(h => h.index ?? null),
          borderColor: sky,
          backgroundColor: sky,
          borderWidth: 2.5,
          pointRadius: 3,
          pointHoverRadius: 5,
          tension: 0.3,
          fill: false,
          spanGaps: true,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: commonScales().x,
        y: { ...commonScales('index (0–100)').y, min: 0, max: 100 },
      },
      plugins: commonPlugins({
        legend: {
          labels: {
            color: tc('#8892a4'), boxWidth: 12, padding: 10,
            filter: item => !item.text.startsWith('_'),
          },
        },
        tooltip: {
          ...commonPlugins().tooltip,
          filter: item => item.datasetIndex === 2 && item.raw != null,
          callbacks: {
            label: item => {
              const h = hours[item.dataIndex];
              if (!h) return '';
              const ci = (h.ci_low != null && h.ci_high != null)
                ? ` (95% CI ${h.ci_low}–${h.ci_high})`
                : '';
              const n = h.n_days != null ? ` · n=${h.n_days}d` : '';
              const lines = [`Index: ${h.index}${ci}${n}`];
              if (h.stress_avg != null) lines.push(`Stress avg: ${h.stress_avg}`);
              if (h.body_battery_avg != null) lines.push(`Body Battery avg: ${h.body_battery_avg}`);
              if (h.energy_avg != null) lines.push(`Energy check-in: ${h.energy_avg}/5`);
              if (h.glucose_tir_pct != null) lines.push(`Glucose TIR: ${h.glucose_tir_pct}%`);
              return lines;
            },
          },
        },
      }),
    },
  });
}

// ---- Glucose (CGM) ----
// Readings come pre-flagged from /api/glucose: early-sensor, compression-low
// and the lows you answered "lying on the sensor" for in My Day are drawn
// grey and are already excluded from the stats server-side.
const _MMOL_TO_MGDL = 18.0182;

function _gluNum(valMmol, unit, valMgdl = null) {
  if (valMmol == null && valMgdl == null) return null;
  if (unit === 'mg/dL') {
    return valMgdl != null ? Math.round(Number(valMgdl)) : Math.round(Number(valMmol) * _MMOL_TO_MGDL);
  }
  return valMmol != null ? Number(valMmol) : Math.round((Number(valMgdl) / _MMOL_TO_MGDL) * 10) / 10;
}

function _gluSigned(valMmol, unit, valMgdl = null) {
  const n = _gluNum(valMmol, unit, valMgdl);
  if (n == null) return '–';
  return (n > 0 ? '+' : n < 0 ? '−' : '') + Math.abs(n);
}

async function loadGlucose(start, end) {
  const epoch = loadEpoch;
  const section = document.getElementById('glucose-section');
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const [res, mres, ires] = await Promise.all([
      fetch(`/api/glucose?${params.toString()}`).catch(() => null),
      fetch(`/api/meals?${params.toString()}`).catch(() => null),
      fetch(`/api/glucose/insights?${params.toString()}`).catch(() => null),
    ]);
    const data = res && res.ok ? await res.json() : null;
    const mealData = mres && mres.ok ? await mres.json() : null;
    const insightData = ires && ires.ok ? await ires.json() : null;
    if (epoch !== loadEpoch) return;
    if (section) renderGlucose(data, mealData?.meals || []);
    renderMealResponses(mealData, insightData);
    renderSensorPlan(insightData?.sensor_plan || null, insightData?.units || 'mmol/L');
  } catch (e) {
    console.error('Glucose load failed:', e);
    if (section) section.style.display = 'none';
  }
}

function _glucoseRange(data) {
  const unit = data.units || 'mmol/L';
  const isMgdl = unit === 'mg/dL';
  const [lo, hi] = data.tight_range || data.tight_range_mmol || (isMgdl ? [70, 140] : [3.9, 7.8]);
  return { unit, isMgdl, lo, hi };
}

// Shared Chart.js config for the dashboard Glucose (CGM) chart and the
// compact last-24h chart on the Journal → Glucose sub-tab.
function _glucoseChartConfig(pts, meals, { unit, isMgdl, lo, hi }, compact = false) {
  const labels = pts.map(p => compact ? p.t.slice(11, 16) : p.t.slice(5, 16).replace('T', ' '));
  const clean = pts.map(p => (p.f ? null : p.v));
  const flagged = pts.map(p => (p.f ? p.v : null));
  // Meal markers: each meal sits on the first chart point at/after it.
  const mealAt = labels.map(() => null);
  const mealName = labels.map(() => '');
  const markerOffset = isMgdl ? 12 : 0.6;
  const maxClean = Math.max(hi, ...clean.filter(v => v != null));
  const firstT = pts.length ? pts[0].t.slice(0, 16) : '';
  for (const m of meals) {
    const key = (m.eaten_at || '').slice(0, 16);
    if (key < firstT) continue;
    const i = pts.findIndex(p => p.t >= key);
    if (i >= 0) { mealAt[i] = maxClean + markerOffset; mealName[i] = m.description; }
  }
  return {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: `Glucose (${unit})`,
          data: clean,
          borderColor: tc('#22d3ee'),
          backgroundColor: 'transparent',
          borderWidth: compact ? 2 : 1.5, pointRadius: 0, tension: 0.2, spanGaps: false,
        },
        {
          label: 'Excluded (sensor warm-up / pressure)',
          data: flagged,
          borderColor: tc('#8892a4'),
          backgroundColor: tc('#8892a4'),
          borderWidth: 1, borderDash: [3, 3], pointRadius: compact ? 0 : 2, pointHoverRadius: 4, tension: 0.2, spanGaps: false,
        },
        {
          label: 'Meals',
          data: mealAt,
          showLine: false,
          pointStyle: 'triangle', rotation: 180,
          pointRadius: 6, pointHoverRadius: 8,
          borderColor: tc('#f59e0b'), backgroundColor: tc('#f59e0b'),
        },
        {
          label: `Tight range ${lo}–${hi}`,
          data: labels.map(() => hi),
          borderColor: 'transparent',
          backgroundColor: tc('#10b981') + '22',
          pointRadius: 0, fill: '+1',
        },
        {
          label: '_low',
          data: labels.map(() => lo),
          borderColor: 'transparent',
          pointRadius: 0, fill: false,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: compact ? { ...commonScales().x, ticks: { ...(commonScales().x?.ticks || {}), maxTicksLimit: 6, maxRotation: 0 } } : commonScales().x,
        y: { ...commonScales(unit).y, suggestedMin: isMgdl ? 54 : 3, suggestedMax: isMgdl ? 180 : 10 },
      },
      plugins: commonPlugins({
        legend: compact ? { display: false } : {
          labels: {
            color: tc('#8892a4'), boxWidth: 12, padding: 10,
            filter: item => !item.text.startsWith('_'),
          },
        },
        tooltip: {
          ...commonPlugins().tooltip,
          filter: item => item.datasetIndex < 3 && item.raw != null,
          callbacks: {
            label: item => item.datasetIndex === 2
              ? `Meal: ${mealName[item.dataIndex]}`
              : `${item.dataset.label}: ${item.formattedValue}`,
          },
        },
      }),
    },
  };
}

function renderGlucose(data, meals = []) {
  renderJournalGlucoseLive(data, meals);
  const section = document.getElementById('glucose-section');
  destroyAux('glucose');
  if (!data || !data.available || !(data.series || []).length) {
    section.style.display = 'none';
    return;
  }
  section.style.display = '';
  const range = _glucoseRange(data);
  const { unit, isMgdl, lo, hi } = range;

  const stats = document.getElementById('glucose-stats');
  if (stats) {
    const w = data.window || {};
    const ex = data.excluded || {};
    const meanVal = w.display_mean ?? (isMgdl ? w.mean_mgdl : w.mean_mmol) ?? w.mean_mmol;
    const chip = (label, val, u = '') =>
      val == null ? '' : `<span class="glucose-stat"><small>${escapeHtml(label)}</small><b>${escapeHtml(String(val))}${escapeHtml(u)}</b></span>`;
    stats.innerHTML =
      chip('Mean', meanVal, ` ${unit}`) +
      chip(`In ${lo}–${hi}`, w.tir_pct, '%') +
      chip('Variability (CV)', w.cv_pct, '%') +
      chip('Sensors', data.sensors) +
      ((ex.early_sensor || ex.compression_low || ex.user_artefact)
        ? `<span class="glucose-stat muted"><small>Excluded</small><b>${ex.early_sensor || 0} early · ${ex.compression_low || 0} compression` +
          `${ex.user_artefact ? ` · ${ex.user_artefact} you flagged` : ''}</b></span>`
        : '') + _glucoseFeedWarning(data);
  }

  const ctx = document.getElementById('glucose-chart');
  if (!ctx) return;
  auxCharts.glucose = new Chart(ctx, _glucoseChartConfig(data.series, meals, range));
}

// ---- Meal responses (dashboard) ----
function _respChip(r, unit = 'mmol/L') {
  if (!r) return '<span class="resp-chip">no sensor data</span>';
  const cls = r.rise_mmol >= 3 ? 'bad' : r.rise_mmol >= 2 ? 'warn' : 'good';
  const rise = _gluNum(r.rise_mmol, unit, r.rise_mgdl);
  const dip = r.dip_mmol > 0 ? _gluNum(r.dip_mmol, unit, r.dip_mgdl) : 0;
  let txt = `+${rise} ${unit} @ ${r.time_to_peak_min} min`;
  if (dip > 0) txt += ` · dip −${dip}`;
  if ((r.flags || []).length) txt += ` · ${r.flags.join(', ')}`;
  return `<span class="resp-chip ${cls}">${escapeHtml(txt)}</span>`;
}

const _METRIC_PRETTY = {
  dip_mmol: 'Post-meal dip',
  rise_mmol: 'Glucose rise',
  iauc_mmol_h: 'Glucose area',
  carbs_g: 'Carbs (g)',
  hr_dip_pct: 'Overnight HR dip',
  hr_nadir_pct_of_night: 'HR nadir timing',
  avgOvernightHrv: 'Overnight HRV',
  deepSleepMinutes: 'Deep sleep',
  sleepScore: 'Sleep score',
  glucose_overnight_mmol: 'Overnight glucose',
  gap_hours: 'Dinner → sleep gap',
};

function _prettyMetric(name) {
  return _METRIC_PRETTY[name] || String(name || '').replace(/_/g, ' ');
}

function renderMealSluggishness(sluggishness, unit) {
  const el = document.getElementById('meal-sluggishness');
  if (!el) return false;
  const corrs = sluggishness?.correlations || [];
  const foods = sluggishness?.foods_by_energy || [];
  if (!corrs.length && !foods.length) {
    el.hidden = true;
    el.innerHTML = '';
    return false;
  }
  el.hidden = false;
  const corrHtml = corrs.length
    ? `<div class="meal-kv-row">${corrs.map(c => {
        const cls = c.significant ? 'sig' : '';
        const pStr = c.p != null ? ` · p=${Number(c.p).toFixed(3)}` : '';
        const sigStr = c.significant ? ' ✓' : '';
        return `<div class="meal-kv ${cls}"><small>${escapeHtml(_prettyMetric(c.metric))} ↔ Energy</small>` +
          `<b>r=${c.r != null ? Number(c.r).toFixed(2) : '–'} (n=${c.n ?? 0}${pStr})${sigStr}</b></div>`;
      }).join('')}</div>`
    : '';
  const foodsHtml = foods.length
    ? `<div class="meal-foods">${foods.slice(0, 8).map(f => {
        const dip = f.median_dip_mmol ? ` · dip −${_gluNum(f.median_dip_mmol, unit)}` : '';
        const rise = f.median_rise_mmol != null ? ` · rise +${_gluNum(f.median_rise_mmol, unit)}` : '';
        return `<div class="meal-food"><b>${escapeHtml(String(f.description))}</b>` +
          `<small>energy ${f.median_energy}/5${dip}${rise} · ${f.servings}×</small></div>`;
      }).join('')}</div>`
    : '';
  el.innerHTML = `<h3>Post-meal energy &amp; sluggishness <span class="meal-subblock-meta">2–4h check-ins linked to meals</span></h3>${corrHtml}${foodsHtml}`;
  return true;
}

function renderMealTimeOfDay(timeOfDay, foods, unit) {
  const el = document.getElementById('meal-tod');
  if (!el) return false;
  const buckets = ['breakfast', 'lunch', 'dinner']
    .map(k => ({ key: k, data: timeOfDay?.[k] }))
    .filter(b => b.data && (b.data.servings || b.data.n || b.data.count || b.data.median_rise_mmol != null));
  const evs = timeOfDay?.evening_vs_morning_rise_mmol;
  const foodDeltas = (foods || []).filter(f => f.time_of_day_delta != null || (f.by_time_of_day && Object.keys(f.by_time_of_day).length > 1));
  if (!buckets.length && evs == null && !foodDeltas.length) {
    el.hidden = true;
    el.innerHTML = '';
    return false;
  }
  el.hidden = false;
  const labelMap = { breakfast: 'Breakfast (<11h)', lunch: 'Lunch (11–16h)', dinner: 'Dinner (>16h)' };
  const bucketHtml = buckets.map(({ key, data: b }) => {
    const rise = b.median_rise_mmol != null ? `+${_gluNum(b.median_rise_mmol, unit)} ${unit}` : '–';
    const n = b.servings ?? b.n ?? b.count ?? '';
    return `<div class="meal-kv"><small>${labelMap[key]}</small><b>${escapeHtml(rise)}${n ? ` (${n}×)` : ''}</b></div>`;
  }).join('');
  const deltaHtml = evs != null
    ? `<div class="meal-kv ${evs > 0.3 ? 'warn' : evs < -0.3 ? 'good' : ''}"><small>Evening vs morning rise</small><b>${_gluSigned(evs, unit)} ${escapeHtml(unit)}</b></div>`
    : '';
  const foodRows = foodDeltas.slice(0, 6).map(f => {
    const by = f.by_time_of_day || {};
    const parts = ['breakfast', 'lunch', 'dinner']
      .filter(k => by[k] != null)
      .map(k => {
        const v = typeof by[k] === 'object' ? (by[k].median_rise_mmol ?? by[k].rise_mmol) : by[k];
        const n = typeof by[k] === 'object' ? (by[k].servings ?? by[k].n ?? '') : '';
        return `${k}: +${_gluNum(v, unit)}${n ? ` (${n}×)` : ''}`;
      });
    let dStr = '';
    if (typeof f.time_of_day_delta === 'number') {
      dStr = ` · Δ ${_gluSigned(f.time_of_day_delta, unit)} ${unit}`;
    } else if (f.time_of_day_delta && f.time_of_day_delta.rise_diff_mmol != null) {
      const td = f.time_of_day_delta;
      dStr = ` · ${td.later} vs ${td.earlier}: ${_gluSigned(td.rise_diff_mmol, unit)} ${unit}`;
    }
    return `<div class="meal-food"><b>${escapeHtml(String(f.description))}</b><small>${escapeHtml(parts.join(' · ') + dStr)}</small></div>`;
  }).join('');
  el.innerHTML = `<h3>Time-of-day comparison</h3><div class="meal-kv-row">${bucketHtml}${deltaHtml}</div>` +
    (foodRows ? `<div class="meal-foods">${foodRows}</div>` : '');
  return true;
}

// What a rise depends on besides carb grams: where the carbs come from, how
// long since the last meal, the glucose the meal started from, and how much
// protein came with it. Medians of clean meals; a group under 3 meals is faint.
function renderMealFactors(factors, unit) {
  const el = document.getElementById('meal-factors');
  if (!el) return false;
  const groups = [
    ['Where the carbs come from', factors?.carb_source],
    ['Time since the last meal', factors?.gap],
    ['Glucose before eating', (factors?.start_glucose || []).map(g => ({
      ...g,
      label: g.lo_mmol == null ? `Started under ${_gluNum(g.hi_mmol, unit)}`
        : g.hi_mmol == null ? `Started at ${_gluNum(g.lo_mmol, unit)} or more`
        : `Started at ${_gluNum(g.lo_mmol, unit)}–${_gluNum(g.hi_mmol, unit)}`,
    }))],
    ['Carbs against protein', factors?.carbs_per_protein],
  ].filter(([, rows]) => rows && rows.length);
  if (!factors?.available || !groups.length) {
    el.hidden = true;
    el.innerHTML = '';
    return false;
  }
  el.hidden = false;
  const kv = g => `<div class="meal-kv${g.reliable ? '' : ' thin'}" title="${g.n} clean meal${g.n === 1 ? '' : 's'}${g.reliable ? '' : ' — too few to trust yet'}">` +
    `<small>${escapeHtml(g.label)}</small>` +
    `<b>+${_gluNum(g.median_rise_mmol, unit)} ${escapeHtml(unit)} (${g.n}×)</b>` +
    `<small>peak ${_gluNum(g.median_peak_mmol, unit)}</small></div>`;
  el.innerHTML = `<h3>What your rises depend on <span class="meal-subblock-meta">typical rise per group · ${factors.clean_meals} clean meals · faint = fewer than 3</span></h3>` +
    groups.map(([title, rows]) => `<div class="meal-factor-group"><small class="meal-factor-title">${title}</small><div class="meal-kv-row">${rows.map(kv).join('')}</div></div>`).join('');
  return true;
}

function renderLateMealSleep(lateMeals) {
  const el = document.getElementById('meal-late-sleep');
  if (!el) return false;
  if (!lateMeals || !lateMeals.available) {
    el.hidden = true;
    el.innerHTML = '';
    return false;
  }
  el.hidden = false;
  const chips = [];
  const evl = lateMeals.early_vs_late;
  if (evl && typeof evl === 'object') {
    if (evl.early && evl.late && typeof evl.early === 'object' && typeof evl.late === 'object') {
      const cutoff = evl.cutoff_hour != null ? `${evl.cutoff_hour}:00` : '20:00';
      if (evl.early_n != null || evl.late_n != null) {
        chips.push(`<div class="meal-kv"><small>Before vs ≥${escapeHtml(cutoff)}</small><b>${evl.early_n ?? 0} early · ${evl.late_n ?? 0} late</b></div>`);
      }
      const keys = new Set([...Object.keys(evl.early), ...Object.keys(evl.late)]);
      for (const k of keys) {
        const eVal = evl.early[k];
        const lVal = evl.late[k];
        if (eVal == null && lVal == null) continue;
        chips.push(`<div class="meal-kv"><small>${escapeHtml(_prettyMetric(k))}</small>` +
          `<b>early ${eVal ?? '–'} · late ${lVal ?? '–'}</b></div>`);
      }
    }
  }
  const rawCorrs = lateMeals.correlations;
  const corrList = Array.isArray(rawCorrs)
    ? rawCorrs
    : (rawCorrs && typeof rawCorrs === 'object'
        ? Object.entries(rawCorrs).map(([metric, val]) => ({ metric, ...(val || {}) }))
        : []);
  for (const c of corrList) {
    if (c.r == null) continue;
    const pStr = c.p != null ? ` · p=${Number(c.p).toFixed(3)}` : '';
    const sigStr = c.significant ? ' ✓' : '';
    chips.push(`<div class="meal-kv ${c.significant ? 'sig' : ''}"><small>Dinner hour ↔ ${escapeHtml(_prettyMetric(c.metric || c.y))}</small>` +
      `<b>r=${Number(c.r).toFixed(2)} (n=${c.n ?? lateMeals.pairs_count ?? 0}${pStr})${sigStr}</b></div>`);
  }
  const nMeta = lateMeals.pairs_count != null ? `<span class="meal-subblock-meta">${lateMeals.pairs_count} nights paired</span>` : '';
  el.innerHTML = `<h3>Late dinner vs next-night sleep ${nMeta}</h3><div class="meal-kv-row">${chips.join('')}</div>`;
  return true;
}

function renderMealSuggestions(suggestionsData, modelData, unit) {
  const el = document.getElementById('meal-suggestions');
  if (!el) return false;
  const items = suggestionsData?.available ? (suggestionsData.suggestions || []) : [];
  if (!items.length) {
    el.hidden = true;
    el.innerHTML = '';
    return false;
  }
  el.hidden = false;
  const daysLeft = suggestionsData.sensor_days_left != null
    ? `<span class="meal-subblock-meta">${suggestionsData.sensor_days_left} sensor days left</span>`
    : '';
  const cards = items.map((s, idx) => {
    const score = s.score != null ? `<span class="suggestion-score">score ${Number(s.score).toFixed(1)}</span>` : '';
    const evText = typeof s.evidence === 'string'
      ? s.evidence
      : (s.evidence?.summary || '');
    const p = s.protocol || {};
    const protoBits = [];
    if (p.behavior) protoBits.push(`Track: ${p.behavior}`);
    if (p.metric) protoBits.push(`Metric: ${_prettyMetric(p.metric)}`);
    if (p.min_days_per_arm) protoBits.push(`${p.min_days_per_arm}d / arm`);
    else if (p.days) protoBits.push(`${p.days}d trial`);
    return `<div class="suggestion-card">` +
      `<div class="suggestion-head"><strong>${escapeHtml(String(s.title || s.id || 'Experiment'))}</strong>${score}</div>` +
      `<div class="suggestion-stmt">${escapeHtml(String(s.statement || ''))}</div>` +
      (evText ? `<div class="suggestion-ev">${escapeHtml(String(evText))}</div>` : '') +
      (protoBits.length ? `<div class="suggestion-ev">${escapeHtml(protoBits.join(' · '))}</div>` : '') +
      `<div class="suggestion-actions">` +
        `<button type="button" class="secondary-btn suggestion-start-btn" data-idx="${idx}">Start experiment</button>` +
        `<span class="suggestion-status"></span>` +
      `</div>` +
    `</div>`;
  }).join('');
  const maeMmol = modelData?.rise_cv_mae_mmol ?? modelData?.cv_mae_mmol;
  const modelNote = modelData
    ? (modelData.available
        ? `<p class="meal-subblock-meta" style="margin-top:8px">Personal response model active (n=${modelData.n_meals} meals · CV MAE ${_gluNum(maeMmol, unit)} ${escapeHtml(unit)}` +
          (modelData.rise_baseline_mae_mmol != null
            ? ` vs ${_gluNum(modelData.rise_baseline_mae_mmol, unit)} for just guessing your usual rise — ${modelData.beats_baseline ? 'predictions add real information' : 'not yet better than guessing, so treat predictions loosely'}`
            : '') +
          `).</p>`
        : (modelData.needed
            ? `<p class="meal-subblock-meta" style="margin-top:8px">Personal response model: ${modelData.n_meals ?? 0}/${modelData.needed} clean meals logged.</p>`
            : ''))
    : '';
  el.innerHTML = `<h3>What to test next ${daysLeft}</h3><div class="suggestion-list">${cards}</div>${modelNote}`;

  el.querySelectorAll('.suggestion-start-btn').forEach(btn => {
    btn.addEventListener('click', async () => {
      const s = items[Number(btn.dataset.idx)];
      const statusEl = btn.parentElement.querySelector('.suggestion-status');
      const p = s.protocol || {};
      const dir = (p.expected_direction === 'decrease' || p.expected_direction === 'lower') ? 'decrease' : 'increase';
      const minDays = p.min_days_per_arm ?? (p.days ? Math.max(3, Math.floor(Number(p.days) / 2)) : 5);
      btn.disabled = true;
      if (statusEl) statusEl.textContent = 'Starting…';
      try {
        const res = await fetch('/api/experiments/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            user: activeUser,
            name: p.name || s.title || s.id,
            hypothesis: p.hypothesis || s.statement,
            behavior: p.behavior || s.id,
            metric: p.metric || 'sleepScore',
            expected_direction: dir,
            lag_days: p.lag_days ?? 1,
            min_days_per_arm: minDays,
            source: p.source || 'meals',
          }),
        });
        if (res.status === 409) {
          btn.textContent = 'Already running';
          if (statusEl) statusEl.textContent = '';
          return;
        }
        const out = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(out.detail || `HTTP ${res.status}`);
        btn.textContent = 'Experiment started ✓';
        if (statusEl) statusEl.textContent = '';
      } catch (e) {
        btn.disabled = false;
        if (statusEl) statusEl.textContent = `Failed: ${e.message}`;
      }
    });
  });
  return true;
}

function renderGlucoseCycle(cycleData, unit) {
  const el = document.getElementById('glucose-cycle');
  if (!el) return false;
  if (!cycleData || !cycleData.available) {
    el.hidden = true;
    el.innerHTML = '';
    return false;
  }
  el.hidden = false;
  const rawPhases = cycleData.phases;
  const phaseList = Array.isArray(rawPhases)
    ? rawPhases
    : (rawPhases && typeof rawPhases === 'object'
        ? Object.entries(rawPhases).map(([phase, val]) => ({ phase, ...(val || {}) }))
        : []);
  const phaseHtml = phaseList.map(p => {
    const bits = [];
    const riseMmol = p.median_meal_rise_mmol ?? p.median_rise_mmol ?? p.mean_rise_mmol;
    const meanMmol = p.median_mean_mmol ?? p.mean_glucose_mmol;
    const tir = p.median_tir_pct ?? p.tir_pct;
    if (riseMmol != null) bits.push(`rise +${_gluNum(riseMmol, unit)} ${unit}`);
    if (meanMmol != null) bits.push(`mean ${_gluNum(meanMmol, unit)} ${unit}`);
    if (tir != null) bits.push(`TIR ${tir}%`);
    const n = p.n_meals || p.n_days || p.n;
    if (n != null) bits.push(`n=${n}`);
    return `<div class="meal-kv"><small>${escapeHtml(String(p.phase || ''))}</small><b>${escapeHtml(bits.join(' · ') || '–')}</b></div>`;
  }).join('');
  const fvl = cycleData.follicular_vs_luteal;
  let fvlHtml = '';
  if (fvl && typeof fvl === 'object') {
    const riseDelta = fvl.meal_rise_delta_mmol ?? fvl.rise_delta_mmol;
    const meanDelta = fvl.mean_glucose_delta_mmol ?? fvl.delta_mmol;
    if (riseDelta != null) {
      fvlHtml += `<div class="meal-kv ${riseDelta > 0.3 ? 'warn' : ''}"><small>Luteal vs follicular rise</small><b>${_gluSigned(riseDelta, unit)} ${escapeHtml(unit)}</b></div>`;
    }
    if (meanDelta != null) {
      fvlHtml += `<div class="meal-kv ${meanDelta > 0.3 ? 'warn' : ''}"><small>Luteal vs follicular mean</small><b>${_gluSigned(meanDelta, unit)} ${escapeHtml(unit)}</b></div>`;
    }
  }
  const summaryNote = fvl?.summary
    ? `<p class="meal-subblock-meta" style="margin-top:6px">${escapeHtml(String(fvl.summary))}</p>`
    : '';
  el.innerHTML = `<h3>Cycle-phase glucose context <span class="meal-subblock-meta">physiological confounder, not a deficit</span></h3>` +
    `<div class="meal-kv-row">${phaseHtml}${fvlHtml}</div>${summaryNote}`;
  return true;
}

// Why a response is not trusted, in words. The raw flag names meant nothing
// to anyone who had not read the code.
const MEAL_FLAG_LABELS = {
  overlap: 'other food within 2 h',
  dip_overlap: 'ate again before the dip',
  exercise: 'workout during the rise',
  late_log: 'logged late',
  low_baseline: 'started from a low',
  partial: 'gap in readings',
  cut_short: 'measured up to the next meal',
  incomplete: 'readings cut off — the rise is at least this',
};
const MEAL_FLAGS_UNTRUSTED = new Set(['overlap', 'exercise', 'late_log', 'low_baseline', 'incomplete']);
function _mealFlagText(flags) {
  return (flags || []).map(f => MEAL_FLAG_LABELS[f] || f).join(', ');
}

// Open the meal form at a given time from anywhere on the page.
function _openMealFormAt(when, description = '') {
  document.querySelector('.tab-btn[data-tab="journal"]')?.click();
  setJournalSubtab('experiment');
  _resetMealForm();
  _setMealTime(when, false);
  const desc = document.getElementById('meal-desc');
  if (desc) {
    desc.value = description;
    document.getElementById('meal-form')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    desc.focus({ preventScroll: true });
  }
}

function renderMealResponses(data, insights = null) {
  const section = document.getElementById('meal-response-section');
  if (!section) return;
  const unit = data?.units || insights?.units || 'mmol/L';
  const isMgdl = unit === 'mg/dL';
  // One row per sitting: items logged together share a single response.
  const withResp = (data?.occasions || data?.meals || []).filter(m => m.response);

  const hasSlug = renderMealSluggishness(data?.sluggishness, unit);
  const hasTod = renderMealTimeOfDay(data?.time_of_day, data?.foods, unit);
  const hasFactors = renderMealFactors(data?.factors, unit);
  const hasLate = renderLateMealSleep(insights?.late_meals);
  const hasSugg = renderMealSuggestions(insights?.suggestions, insights?.model, unit);
  const hasCycle = renderGlucoseCycle(insights?.cycle, unit);

  if (!withResp.length && !hasSlug && !hasTod && !hasFactors && !hasLate && !hasSugg && !hasCycle) {
    section.style.display = 'none';
    return;
  }
  section.style.display = '';
  const foods = document.getElementById('meal-foods');
  foods.innerHTML = (data?.foods || []).slice(0, 12).map(f => {
    const rise = _gluNum(f.median_rise_mmol, unit, f.median_rise_mgdl);
    const r0 = _gluNum(f.rise_range_mmol?.[0], unit);
    const r1 = _gluNum(f.rise_range_mmol?.[1], unit);
    const dip = f.median_dip_mmol ? ` · dip −${_gluNum(f.median_dip_mmol, unit, f.median_dip_mgdl)}` : '';
    const also = (f.also_logged_as || []).length
      ? ` title="Also logged as: ${escapeHtml(f.also_logged_as.join('; '))}"` : '';
    const merged = also ? ` <span class="meal-ctx">+${f.also_logged_as.length} similar</span>` : '';
    return `<div class="meal-food"${also}><b>${escapeHtml(String(f.description))}${merged}</b>` +
      `<small>rise +${rise} ${escapeHtml(unit)} (${r0}–${r1})${dip}` +
      ` · ${f.servings}× ${f.reliable ? '✓ reliable' : '(needs 3)'}</small></div>`;
  }).join('');
  if (withResp.length) {
    const rows = withResp.slice().reverse().map(m => {
      const r = m.response;
      const rise = _gluNum(r.rise_mmol, unit, r.rise_mgdl);
      const dipVal = r.dip_mmol != null ? _gluNum(r.dip_mmol, unit, r.dip_mgdl) : null;
      const iauc = isMgdl
        ? (r.iauc_mgdl_h ?? (r.iauc_mmol_h != null ? Math.round(r.iauc_mmol_h * _MMOL_TO_MGDL) : '–'))
        : (r.iauc_mmol_h ?? '–');
      // The context a carb count misses, under the meal's name.
      const ctx = [];
      if (r.baseline_mmol != null) ctx.push(`started ${_gluNum(r.baseline_mmol, unit, r.baseline_mgdl)}`);
      if (m.hours_since_meal != null) ctx.push(`${m.hours_since_meal} h after last meal`);
      if (m.carbs_per_protein != null) ctx.push(`${m.carbs_per_protein} g carbs per g protein`);
      if ((m.carb_sources || []).length) ctx.push(m.carb_sources.join(', '));
      return `<tr><td>${escapeHtml(m.eaten_at.slice(5, 16).replace('T', ' '))}</td>` +
        `<td class="meal-name">${escapeHtml(String(m.description))}${ctx.length ? `<small class="meal-ctx">${escapeHtml(ctx.join(' · '))}</small>` : ''}</td>` +
        `<td>${m.carbs_g ?? '–'}</td><td>${(r.flags || []).includes('incomplete') ? '≥ ' : ''}+${rise}</td><td>${r.time_to_peak_min}′</td>` +
        `<td>${iauc}</td><td>${dipVal != null ? (dipVal > 0 ? '−' + dipVal : '0') : '–'}</td>` +
        `<td class="meal-flags${(r.flags || []).some(f => MEAL_FLAGS_UNTRUSTED.has(f)) ? ' untrusted' : ''}">${escapeHtml(_mealFlagText(r.flags))}</td></tr>`;
    }).join('');
    document.getElementById('meal-table').innerHTML =
      `<table class="meal-table"><thead><tr><th>When</th><th>Meal</th><th>Carbs g</th><th>Rise (${escapeHtml(unit)})</th>` +
      `<th>Peak</th><th>Area</th><th>Dip (${escapeHtml(unit)})</th><th>Not counted because</th></tr></thead><tbody>${rows}</tbody></table>`;
  } else {
    document.getElementById('meal-table').innerHTML = '';
  }
  // Rises with no meal logged. One already answered "ate something" in My
  // Day is not asked about again: it gets a button to log that meal.
  const un = (data?.unlogged_rises || []).slice(-6);
  const unEl = document.getElementById('meal-unlogged');
  const riseText = u => `${escapeHtml(u.start.slice(5, 16).replace('T', ' '))} (+${_gluNum(u.rise_mmol, unit, u.rise_mgdl)} ${escapeHtml(unit)})`;
  const asked = un.filter(u => !u.said);
  const said = un.filter(u => u.said);
  unEl.innerHTML =
    (asked.length ? `<div>Unlogged rises (did you eat?): ${asked.map(riseText).join(' · ')}</div>` : '') +
    (said.length ? `<div class="meal-unlogged-said">You said you ate, but nothing is logged: ` + said.map(u =>
      `<span>${riseText(u)} — “${escapeHtml(u.said)}” <button type="button" class="meal-status-action" data-when="${escapeHtml(u.start)}">Log it</button></span>`).join(' ') + `</div>` : '');
  unEl.querySelectorAll('button[data-when]').forEach(btn => btn.addEventListener('click', () => {
    // Ten minutes before the climb began, where the response is measured from.
    const t = new Date(btn.dataset.when);
    _openMealFormAt(_localInput(new Date(t.getTime() - 10 * 60000)));
  }));
}

// What the sensor has shown so far: a row per day, the biggest rises, repeat
// meals side by side, real lows vs sensor pressure, and why a meal has no
// numbers. Built by suggestions._test_so_far.
function _sensorSoFarHtml(sf, unit) {
  if (!sf || !(sf.days || []).length) return '';
  const g = v => (v == null ? '–' : _gluNum(v, unit));
  const when = t => escapeHtml(t.slice(5, 16).replace('T', ' '));
  const dayRows = sf.days.map(d => {
    const note = d.status === 'sensor_warmup' ? 'warm-up' : d.status === 'low_coverage' ? 'not enough readings yet' : '';
    const label = new Date(`${d.date}T12:00:00`).toLocaleDateString(undefined, { weekday: 'short', day: 'numeric' });
    return `<tr><td>Day ${d.day} <small>${escapeHtml(label)}</small></td>` + (note
      ? `<td colspan="4" class="sofar-note">${note}</td>`
      : `<td>${d.tir_pct}%</td><td>${g(d.mean_mmol)}</td><td>${d.cv_pct ?? '–'}%</td><td>${g(d.fasting_mmol)}</td>`) +
      `<td>${d.sittings || '–'}</td><td>${d.pressure_min ? d.pressure_min + ' min' : '–'}</td></tr>`;
  }).join('');
  const stats = [
    sf.avg_tir_pct != null ? `<div class="meal-kv"><small>In range (3.9–7.8)</small><b>${sf.avg_tir_pct}%</b></div>` : '',
    sf.avg_mean_mmol != null ? `<div class="meal-kv"><small>Average</small><b>${g(sf.avg_mean_mmol)} ${escapeHtml(unit)}</b></div>` : '',
    `<div class="meal-kv"><small>Sittings logged</small><b>${sf.sittings}</b></div>`,
    `<div class="meal-kv"><small>With a clean result</small><b>${sf.clean} of ${sf.measured}</b></div>`,
  ].join('');
  const top = (sf.top_rises || []).map(t =>
    `<li><b>+${g(t.rise_mmol)}</b> ${escapeHtml(_mealShort(t.description, 56))} <small>${when(t.eaten_at)}, peak ${g(t.peak_mmol)} at ${t.time_to_peak_min}′` +
    `${t.clean ? '' : ' · ' + escapeHtml(_mealFlagText(t.flags))}</small></li>`).join('');
  const reps = (sf.repeats || []).map(r =>
    `<li>${escapeHtml(_mealShort(r.description, 48))}: ` + r.servings.map(x =>
      `<span class="sofar-serving${x.clean ? '' : ' untrusted'}" title="${escapeHtml(x.clean ? 'clean' : _mealFlagText(x.flags))}">${escapeHtml(x.eaten_at.slice(5, 10))} <b>+${g(x.rise_mmol)}</b></span>`).join(' ') + `</li>`).join('');
  const lows = sf.lows || {};
  const lowBits = [];
  if (lows.pressure) lowBits.push(`${lows.pressure} put down to lying on the sensor`);
  if (lows.felt) lowBits.push(`${lows.felt} you felt`);
  if (lows.other) lowBits.push(`${lows.other} other`);
  const lowLine = (lowBits.length || sf.pressure_min)
    ? `<p class="sofar-line"><b>Lows:</b> ${lowBits.length ? lowBits.join(', ') + '. ' : ''}` +
      `${sf.pressure_min ? `${Math.round(sf.pressure_min / 6) / 10} h of sensor-pressure readings left out of the numbers.` : ''}</p>`
    : '';
  const miss = (sf.missing || []).map(m =>
    `<li>${when(m.eaten_at)} ${escapeHtml(_mealShort(m.description, 44))} <small>— ${escapeHtml(m.why)}</small></li>`).join('');
  return `<div class="sensor-sofar"><h3>The test so far</h3>
    <div class="meal-kv-row">${stats}</div>
    <div class="meal-table-wrap"><table class="meal-table sofar-table"><thead><tr><th>Day</th><th>In range</th>` +
    `<th>Average</th><th>Variability</th><th>Fasting</th><th>Sittings</th><th>Pressure left out</th></tr></thead><tbody>${dayRows}</tbody></table></div>` +
    (top ? `<h4>Biggest rises</h4><ul class="sofar-list">${top}</ul>` : '') +
    (reps ? `<h4>Same meal, different days</h4><ul class="sofar-list">${reps}</ul>` : '') +
    lowLine +
    (miss ? `<h4>Logged, but no result</h4><ul class="sofar-list">${miss}</ul>` : '') + `</div>`;
}

// ---- Sensor Planner (Journal tab) ----
function renderSensorPlan(plan, unit = 'mmol/L') {
  const panel = document.getElementById('sensor-plan-panel');
  if (!panel) return;
  if (!plan || !plan.active) {
    panel.hidden = true;
    panel.innerHTML = '';
    return;
  }
  panel.hidden = false;
  {
    const badges = [];
    if (plan.day_of_sensor != null) {
      const left = plan.days_left != null ? ` · ${plan.days_left}d left` : '';
      badges.push(`<span class="peak-badge peak-good">Day ${plan.day_of_sensor}${left}</span>`);
    }
    if (plan.in_warmup_24h) {
      badges.push(`<span class="peak-badge peak-warn">24h warm-up (excluded from metrics)</span>`);
    }
    const actionsHtml = (plan.next_actions || []).length
      ? `<ul class="sensor-plan-list">${plan.next_actions.map(a => `<li>${escapeHtml(String(a))}</li>`).join('')}</ul>`
      : '';
    const staplesHtml = (plan.staples_to_repeat || []).length
      ? `<div class="meal-staples" style="margin-top:8px"><small class="journal-hint" style="margin:auto 4px auto 0">Repeat staples:</small>` +
        plan.staples_to_repeat.map(s => {
          const name = typeof s === 'string' ? s : (s.description || s.name || '');
          const n = typeof s === 'object' ? (s.clean_servings ?? s.servings) : null;
          const count = n != null ? `${n}/3 clean${s.times_logged > 1 ? ` · eaten ${s.times_logged}×` : ''}` : '';
          return `<button type="button" class="meal-chip sensor-staple-chip" data-name="${escapeHtml(String(name))}">${escapeHtml(String(name))}${count ? `<small>${escapeHtml(count)}</small>` : ''}</button>`;
        }).join('') + `</div>`
      : '';
    const phasesHtml = (plan.phases || []).length
      ? `<div class="sensor-plan-phases">${plan.phases.map(ph => {
          if (typeof ph === 'string') return `<div class="sensor-phase"><b>${escapeHtml(ph)}</b></div>`;
          const cur = (ph.status === 'current' || ph.current || ph.active) ? ' current' : '';
          const nm = ph.name || ph.label || ph.title || '';
          const title = ph.days ? `Days ${ph.days}: ${nm}` : nm;
          return `<div class="sensor-phase${cur}"><b>${escapeHtml(String(title))}</b><small>${escapeHtml(String(ph.goal || ph.description || ''))}</small></div>`;
        }).join('')}</div>`
      : '';
    panel.innerHTML =
      `<div class="sensor-plan-head"><h2>14-Day Sensor Planner</h2><div class="peak-time-badges" style="margin:0">${badges.join('')}</div></div>` +
      actionsHtml + staplesHtml + _sensorSoFarHtml(plan.so_far, unit) + phasesHtml;
    panel.querySelectorAll('.sensor-staple-chip').forEach(btn => {
      btn.addEventListener('click', () => {
        setJournalSubtab('experiment');
        const desc = document.getElementById('meal-desc');
        if (desc) {
          desc.value = btn.dataset.name;
          desc.scrollIntoView({ behavior: 'smooth', block: 'center' });
          desc.focus();
        }
      });
    });
  }
}

// ---- Energy & Focus Check-ins (Journal tab) ----
const CHECKIN_FIELDS = ['energy', 'focus', 'hunger', 'mood'];

function _checkinStatus(msg) {
  const el = document.getElementById('checkin-status');
  if (el) el.textContent = msg;
}

function _syncCheckinReadouts() {
  for (const f of CHECKIN_FIELDS) {
    const inp = document.getElementById(`checkin-${f}`);
    const out = document.getElementById(`checkin-${f}-val`);
    if (inp && out) out.textContent = `${inp.value} / 5`;
    const row = document.querySelector(`.checkin-pill-row[data-field="${f}"]`);
    if (row && inp) {
      row.querySelectorAll('.checkin-pill').forEach(b => {
        b.classList.toggle('active', b.dataset.val === String(inp.value));
      });
    }
  }
}

function setJournalSubtab(tabId) {
  const valid = ['notes', 'experiment', 'myday', 'food', 'glucose', 'weighin'];
  const id = valid.includes(tabId) ? tabId : 'notes';
  document.querySelectorAll('#journal-subtabs .journal-subtab').forEach(btn => {
    const on = btn.dataset.jtab === id;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('#tab-journal .journal-subpanel').forEach(panel => {
    const on = panel.dataset.jpanel === id;
    panel.hidden = !on;
    panel.classList.toggle('active', on);
  });
  localStorage.setItem('journal-subtab', id);
  if (id === 'food' && document.getElementById('tab-journal')?.classList.contains('active')) loadFood();
  if (id === 'myday' && document.getElementById('tab-journal')?.classList.contains('active')) loadMyDay();
}

(function initJournalSubtabs() {
  const bar = document.getElementById('journal-subtabs');
  if (!bar) return;
  bar.querySelectorAll('.journal-subtab').forEach(btn => {
    btn.addEventListener('click', () => setJournalSubtab(btn.dataset.jtab));
  });
  setJournalSubtab(localStorage.getItem('journal-subtab') || 'notes');
  document.getElementById('jump-glucose-chart')?.addEventListener('click', () => {
    document.querySelector('.tab-btn[data-tab="dashboard"]')?.click();
    setTimeout(() => {
      const sec = document.getElementById('glucose-section');
      const grp = sec?.closest('.chart-group');
      if (grp) grp.classList.remove('collapsed');
      sec?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }, 60);
  });
})();

// The feed going quiet used to show as nothing at all: meals simply stopped
// getting a response. Say so, and what to do.
function _glucoseFeedWarning(data) {
  const f = data?.feed;
  if (!f || !f.stale) return '';
  const h = f.minutes_since / 60;
  const ago = h < 2 ? `${f.minutes_since} min` : h < 48 ? `${Math.round(h)} h` : `${Math.round(h / 24)} days`;
  const when = String(f.last_reading || '').slice(5, 16).replace('T', ' ');
  return `<div class="glucose-feed-warn" role="status"><b>No glucose readings for ${ago}</b> ` +
    `(last one ${escapeHtml(when)}). Meals logged since then have no response yet. ` +
    `Open Juggluco on your phone and check it is on the home Wi-Fi — the missed readings fill in on their own once it reconnects.</div>`;
}

function renderJournalGlucoseLive(data, meals = []) {
  const el = document.getElementById('journal-glucose-live');
  if (!el) return;
  renderJournalGlucoseChart(data, meals);
  if (!data || !data.available || !(data.series || []).length) {
    el.innerHTML = _glucoseFeedWarning(data) || `<span class="journal-hint">No recent CGM readings in this window.</span>`;
    return;
  }
  const unit = data.units || 'mmol/L';
  const last = data.series[data.series.length - 1];
  const lastVal = last?.v != null ? `${last.v} ${unit}` : '–';
  const lastWhen = (data.last_reading || last?.t || '').slice(5, 16).replace('T', ' ');
  const early = data.excluded?.early_sensor || 0;
  const total = data.readings || 0;
  const chips = [
    `<div class="glucose-stat"><small>Latest</small><b>${escapeHtml(lastVal)}</b></div>`,
    `<div class="glucose-stat"><small>Last reading</small><b>${escapeHtml(lastWhen || '–')}</b></div>`,
    `<div class="glucose-stat"><small>Readings</small><b>${total}</b></div>`,
  ];
  if (early > 0 && early === total) {
    chips.push(`<div class="glucose-stat muted"><small>Status</small><b>24h warm-up</b></div>`);
  } else if (data.window?.tir_pct != null) {
    chips.push(`<div class="glucose-stat"><small>In range</small><b>${data.window.tir_pct}%</b></div>`);
  }
  el.innerHTML = chips.join('') + _glucoseFeedWarning(data);
}

// Compact last-24h CGM chart shown by default on Journal → Glucose, so the
// sub-tab has something to look at beyond the stat chips.
function renderJournalGlucoseChart(data, meals = []) {
  const wrap = document.getElementById('journal-glucose-chart-wrap');
  const caption = document.getElementById('journal-glucose-chart-caption');
  const canvas = document.getElementById('journal-glucose-chart');
  destroyAux('journalGlucose');
  const series = data?.available ? (data.series || []) : [];
  if (!wrap || !canvas || !series.length) {
    if (wrap) wrap.hidden = true;
    if (caption) caption.hidden = true;
    return;
  }
  // Window: 24 h back from the newest reading (timestamps are local ISO strings).
  const lastT = series[series.length - 1].t;
  const lastMs = Date.parse(lastT.slice(0, 19));
  const cutoff = new Date(lastMs - 24 * 3600 * 1000);
  const pad = n => String(n).padStart(2, '0');
  const cutoffKey = `${cutoff.getFullYear()}-${pad(cutoff.getMonth() + 1)}-${pad(cutoff.getDate())}T${pad(cutoff.getHours())}:${pad(cutoff.getMinutes())}`;
  const pts = Number.isFinite(lastMs) ? series.filter(p => p.t.slice(0, 16) >= cutoffKey) : series;
  if (!pts.length) { wrap.hidden = true; if (caption) caption.hidden = true; return; }
  wrap.hidden = false;
  if (caption) caption.hidden = false;
  auxCharts.journalGlucose = new Chart(canvas, _glucoseChartConfig(pts, meals, _glucoseRange(data), true));
}

async function loadCheckins() {
  const list = document.getElementById('checkin-list');
  const timeEl = document.getElementById('checkin-time');
  const nudgeEl = document.getElementById('checkin-nudge');
  const nudgeText = document.getElementById('checkin-nudge-text');
  if (!list && !nudgeEl) return;
  if (timeEl && !timeEl.value) timeEl.value = _localNowInput();
  const day = (timeEl?.value || _localNowInput()).slice(0, 10);
  try {
    const res = await fetch(withUser(`/api/checkins?start=${day}&end=${day}`), { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (nudgeEl && nudgeText) {
      const n = data.nudge;
      const dot = document.getElementById('jtab-nudge-dot');
      if (n) {
        const hrs = Math.round((Number(n.minutes_ago || 0) / 60) * 10) / 10;
        nudgeText.textContent = `You had "${n.description}" ~${hrs}h ago — how's your energy and focus right now?`;
        nudgeEl.hidden = false;
        if (dot) dot.hidden = false;
      } else {
        nudgeEl.hidden = true;
        if (dot) dot.hidden = true;
      }
    }
    if (!list) return;
    const rows = data.checkins || [];
    list.innerHTML = rows.length
      ? rows.map(c => {
          const metrics = CHECKIN_FIELDS
            .filter(f => c[f] != null)
            .map(f => `${f[0].toUpperCase() + f.slice(1)} ${c[f]}/5`)
            .join(' · ');
          const note = c.note ? ` — ${escapeHtml(String(c.note))}` : '';
          return `<div class="meal-item" data-id="${c.id}">` +
            `<span class="meal-when">${escapeHtml(String(c.checked_at || '').slice(11, 16))}</span>` +
            `<span class="meal-name">${escapeHtml(metrics)}${note}</span>` +
            `<button type="button" data-act="del">Delete</button></div>`;
        }).join('')
      : `<small class="journal-hint">No check-ins logged on ${escapeHtml(day)}.</small>`;
    list.querySelectorAll('.meal-item [data-act="del"]').forEach(btn => {
      btn.addEventListener('click', () => deleteCheckin(btn.closest('.meal-item').dataset.id));
    });
  } catch (e) {
    console.error('Check-ins load failed:', e);
  }
}

async function saveCheckin() {
  const checked_at = document.getElementById('checkin-time')?.value;
  if (!checked_at) { _checkinStatus('Add a time.'); return; }
  const body = {
    user: activeUser,
    checked_at,
    energy: Number(document.getElementById('checkin-energy').value),
    focus: Number(document.getElementById('checkin-focus').value),
    hunger: Number(document.getElementById('checkin-hunger').value),
    mood: Number(document.getElementById('checkin-mood').value),
    note: document.getElementById('checkin-note').value.trim() || null,
  };
  _checkinStatus('Saving…');
  try {
    const res = await fetch('/api/checkins', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(out.detail || `HTTP ${res.status}`);
    _checkinStatus('Saved.');
    document.getElementById('checkin-note').value = '';
    for (const f of CHECKIN_FIELDS) {
      const inp = document.getElementById(`checkin-${f}`);
      if (inp) inp.value = '3';
    }
    _syncCheckinReadouts();
    loadCheckins();
    if (dashboardData?.date_range) {
      loadPeakTime(dashboardData.date_range.start, dashboardData.date_range.end);
    }
  } catch (e) {
    _checkinStatus(`Save failed: ${e.message}`);
  }
}

async function deleteCheckin(id) {
  if (!id) return;
  try {
    const r = await fetch(withUser(`/api/checkins/${id}`), { method: 'DELETE' });
    _checkinStatus(r.ok ? 'Deleted.' : 'Delete failed.');
    loadCheckins();
  } catch (e) {
    _checkinStatus(`Delete failed: ${e.message}`);
  }
}

(function initCheckinForm() {
  if (!document.getElementById('checkin-form')) return;
  const timeEl = document.getElementById('checkin-time');
  timeEl.value = _localNowInput();
  timeEl.addEventListener('change', loadCheckins);
  for (const f of CHECKIN_FIELDS) {
    const inp = document.getElementById(`checkin-${f}`);
    inp?.addEventListener('input', _syncCheckinReadouts);
    document.querySelectorAll(`.checkin-pill-row[data-field="${f}"] .checkin-pill`).forEach(btn => {
      btn.addEventListener('click', () => {
        if (inp) inp.value = btn.dataset.val;
        _syncCheckinReadouts();
      });
    });
  }
  _syncCheckinReadouts();
  document.getElementById('checkin-save')?.addEventListener('click', saveCheckin);
  document.getElementById('checkin-nudge-btn')?.addEventListener('click', () => {
    setJournalSubtab('experiment');
    timeEl.value = _localNowInput();
    const form = document.getElementById('checkin-form');
    form?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  });
})();

// ---- Meal log (Journal tab) ----
const MEAL_MACROS = ['carbs_g', 'sugar_g', 'protein_g', 'fat_g', 'fibre_g', 'kcal'];
let _mealEditId = null;
let _mealEditOriginal = null;  // the row as it was, so an edit can be undone
let _mealSource = 'manual';
let _mealEstimate = null;

// Fallback shortener for text the server did not label (a meal list row).
function _mealShort(text, n = 64) {
  const t = String(text || '');
  return t.length > n ? t.slice(0, n - 1) + '\u2026' : t;
}

function _localNowInput() {
  const d = new Date();
  d.setMinutes(d.getMinutes() - d.getTimezoneOffset());
  return d.toISOString().slice(0, 16);
}

// Status line under the form. `kind` colours it ('ok' | 'error'); `action`
// adds one inline button (Undo, Try again) that lives until the next status.
function _mealStatus(msg, opts = {}) {
  // `top` repeats the message beside the usuals and the sitting, which sit a
  // screen above the form's own status line on a phone.
  const top = document.getElementById('meal-top-status');
  let used = false;
  for (const el of [document.getElementById('meal-status'), top]) {
    if (!el) continue;
    const show = el !== top || opts.top;
    el.textContent = show ? msg : '';
    el.classList.toggle('error', show && opts.kind === 'error');
    el.classList.toggle('ok', show && opts.kind === 'ok');
    if (show && opts.action) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'meal-status-action';
      b.textContent = opts.action.label;
      b.addEventListener('click', () => {
        if (used) return;
        used = true;
        opts.action.fn();
      }, { once: true });
      el.append(' ', b);
    }
  }
}

// One request at a time: a second tap on Save (or Save during an estimate)
// used to send the meal twice.
let _mealBusy = false;
const _MEAL_BUSY_IDS = ['meal-save', 'meal-text-btn', 'meal-photo-btn', 'meal-photo-camera-btn',
  'meal-barcode-btn', 'meal-barcode-scan', 'meal-barcode-open', 'meal-plate-save', 'meal-add-plate'];
function _setMealBusy(on, btnId, label) {
  _mealBusy = on;
  for (const id of _MEAL_BUSY_IDS) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.disabled = on;
    if (!on && el.dataset.idleLabel != null) { el.textContent = el.dataset.idleLabel; delete el.dataset.idleLabel; }
  }
  const btn = on && btnId ? document.getElementById(btnId) : null;
  if (btn && label) { btn.dataset.idleLabel = btn.textContent; btn.textContent = label; }
}

function _mealFailText(e) {
  if (e?.name === 'AbortError') return 'it took too long';
  if (e instanceof TypeError) return 'the dashboard could not be reached';
  return e?.message || 'unknown error';
}

// The "When" box follows the clock until the user picks a time. It used to be
// set once at page load, so a tab left open logged lunch at breakfast time.
let _mealTimeAuto = true;
let _mealTimeSetAt = 0;
const _MEAL_TIME_STALE_MS = 10 * 60 * 1000;

function _localInput(d) {
  const c = new Date(d.getTime());
  c.setMinutes(c.getMinutes() - c.getTimezoneOffset());
  return c.toISOString().slice(0, 16);
}

function _markTimeChip(ago) {
  document.querySelectorAll('#meal-time-chips .meal-time-chip').forEach(b => {
    b.classList.toggle('active', ago != null && Number(b.dataset.ago) === ago);
  });
}

// Set the meal time. auto=true means "now, and keep following the clock".
function _setMealTime(value, auto, ago = null) {
  const el = document.getElementById('meal-time');
  if (!el) return;
  const dayBefore = el.value.slice(0, 10);
  el.value = value;
  _mealTimeAuto = !!auto;
  _mealTimeSetAt = auto ? 0 : Date.now();
  _markTimeChip(auto ? 0 : ago);
  _renderPlateTime();
  if (dayBefore && dayBefore !== value.slice(0, 10)) loadMealLog();
  else loadMealUsuals(false);
}

// Bring a clock-following time up to date. A hand-picked time is left alone
// while a meal is being written, and released once it has sat unused.
function _refreshMealTime() {
  const el = document.getElementById('meal-time');
  if (!el || _mealEditId != null || _mealBusy || document.activeElement === el) return;
  if (!_mealTimeAuto) {
    const idle = !document.getElementById('meal-desc')?.value.trim();
    if (!(idle && Date.now() - _mealTimeSetAt > _MEAL_TIME_STALE_MS)) return;
  }
  const now = _localNowInput();
  if (el.value !== now || !_mealTimeAuto) _setMealTime(now, true);
}

// Everything that shows meals, refreshed after a save / delete / undo.
function _afterMealChange(day) {
  loadMealLog();
  loadCheckins();
  if (_foodInit) loadFood();
  // The meal may explain a My Day moment (a glucose rise): reload that day.
  if (_mydayDate && _mydayDate === day) openMyDay(_mydayDate);
}

// A saved meal row back into the shape POST /api/meals takes.
function _mealBodyFrom(m) {
  const body = { user: activeUser, eaten_at: m.eaten_at.slice(0, 16), description: m.description,
    source: m.source || 'manual', servings: m.servings || 1 };
  for (const k of MEAL_MACROS) body[k] = m[k] ?? null;
  const tags = Array.isArray(m.tags) ? m.tags : String(m.tags || '').split(',').map(t => t.trim()).filter(Boolean);
  if (tags.length) body.tags = tags;
  return body;
}

async function _postMeal(body) {
  const res = await fetch('/api/meals', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  const out = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(out.detail || `HTTP ${res.status}`);
  return out;
}

// Macros as entered for ONE portion, so the × stepper can rescale them.
let _mealPerServing = null;

function _mealServings() {
  const v = Number(document.getElementById('meal-servings')?.value);
  return Number.isFinite(v) && v >= 0.25 && v <= 20 ? v : 1;
}

function _snapshotPerServing() {
  const n = _mealServings();
  _mealPerServing = {};
  for (const k of MEAL_MACROS) {
    const v = document.getElementById(`meal-${k}`).value;
    _mealPerServing[k] = v === '' ? null : Number(v) / n;
  }
}

// − / + beside the portions box: halves below one, then steps of a half.
function _stepServings(dir) {
  const el = document.getElementById('meal-servings');
  if (!el) return;
  el.value = _nextServings(_mealServings(), dir);
  _applyServings();
}

function _nextServings(v, dir) {
  let next;
  if (dir > 0) next = v < 0.5 ? 0.5 : v < 1 ? 1 : Math.floor(v * 2) / 2 + 0.5;
  else next = v <= 0.5 ? 0.25 : v <= 1 ? 0.5 : Math.ceil(v * 2) / 2 - 0.5;
  return Math.min(20, Math.max(0.25, next));
}

function _applyServings() {
  if (!_mealPerServing) { _snapshotPerServing(); return; }
  const n = _mealServings();
  for (const k of MEAL_MACROS) {
    const per = _mealPerServing[k];
    document.getElementById(`meal-${k}`).value = per == null ? '' : Math.round(per * n * 10) / 10;
  }
}

function _fillMealForm(m, source) {
  if (m.description != null) document.getElementById('meal-desc').value = m.description;
  for (const k of MEAL_MACROS) {
    const el = document.getElementById(`meal-${k}`);
    if (el && k in m) el.value = m[k] ?? '';
  }
  if (m.servings != null) {
    const sv = document.getElementById('meal-servings');
    if (sv) sv.value = m.servings;
  }
  _snapshotPerServing();
  if (m.tags) document.getElementById('meal-tags').value = (Array.isArray(m.tags) ? m.tags : String(m.tags).split(',')).join(', ');
  if (source) _mealSource = source;
}

function _resetMealForm() {
  _mealEditId = null; _mealEditOriginal = null; _mealSource = 'manual'; _mealEstimate = null;
  _setMealTime(_localNowInput(), true);
  _showBarcodeRow(false);
  for (const id of ['meal-desc', 'meal-tags', 'meal-barcode', 'meal-grams', ...MEAL_MACROS.map(k => `meal-${k}`)]) {
    const el = document.getElementById(id); if (el) el.value = '';
  }
  const sv = document.getElementById('meal-servings');
  if (sv) sv.value = 1;
  _mealPerServing = null;
  document.getElementById('meal-cancel').hidden = true;
  _hideMealSuggest();
  const drawer = document.getElementById('meal-details-drawer');
  if (drawer) drawer.open = false;
  _syncMealButtons();
}

// ---------------------------------------------------------------------------
// Usuals grid + the sitting being built.
//
// The grid is what this user normally eats at the time in the When box (hour
// and weekday, from /api/meals/usuals). A tap puts a food on the sitting; the
// sitting is saved once, every item at the same time, so the rows land as one
// eating occasion with one glucose response.
// ---------------------------------------------------------------------------
let _plate = [];
let _plateUser = null;
let _usuals = { rows: [], habits: null, units: 'mmol/L', at: '' };
let _usualsMore = false;
const _USUALS_SHOWN = 6;
const _USUALS_REFRESH_MIN = 30;

function _plateItemFrom(m, source) {
  const n = Number(m.servings) > 0 ? Number(m.servings) : 1;
  const per = {};
  for (const k of MEAL_MACROS) per[k] = m[k] == null || m[k] === '' ? null : Number(m[k]) / n;
  const tags = Array.isArray(m.tags) ? m.tags : String(m.tags || '').split(',').map(t => t.trim()).filter(Boolean);
  const description = String(m.description || '').trim();
  return { description, short: m.short || _mealShort(description, 38), servings: n, per, tags,
    source: source || m.source || 'manual', estimate: m.estimate || null };
}

function _plateIndex(description) {
  const key = String(description || '').trim().toLowerCase();
  return _plate.findIndex(p => p.description.toLowerCase() === key);
}

function _plateAdd(item) {
  const i = _plateIndex(item.description);
  if (i >= 0) _plate[i].servings = Math.min(20, _plate[i].servings + item.servings);
  else _plate.push(item);
  _plateUser = activeUser;
  _renderPlate();
}

function _plateBody(item, eaten_at) {
  const body = { user: activeUser, eaten_at, description: item.description, source: item.source, servings: item.servings };
  for (const k of MEAL_MACROS) body[k] = item.per[k] == null ? null : Math.round(item.per[k] * item.servings * 10) / 10;
  if (item.tags.length) body.tags = item.tags;
  if (item.estimate) body.estimate = item.estimate;
  return body;
}

function _syncMealButtons() {
  const editing = _mealEditId != null;
  const save = document.getElementById('meal-save');
  const add = document.getElementById('meal-add-plate');
  // With a sitting open there is one way to save: through the sitting.
  if (save) save.hidden = !editing && _plate.length > 0;
  if (add) add.hidden = editing;
}

function _renderPlateTime() {
  const el = document.getElementById('meal-plate-time');
  const t = document.getElementById('meal-time')?.value || '';
  if (!el || !t) return;
  const today = _localNowInput().slice(0, 10);
  el.textContent = (t.slice(0, 10) === today ? '' : `${t.slice(0, 10)} `) + t.slice(11, 16);
}

function _renderPlate() {
  _syncMealButtons();
  const box = document.getElementById('meal-plate');
  if (!box) return;
  box.hidden = !_plate.length;
  _markUsualTiles();
  if (!_plate.length) return;
  _renderPlateTime();
  const items = document.getElementById('meal-plate-items');
  items.innerHTML = _plate.map((p, i) => `<div class="meal-plate-row" data-i="${i}">` +
    `<span class="meal-plate-name" title="${escapeHtml(p.description)}">${escapeHtml(p.short)}</span>` +
    `<span class="meal-stepper meal-plate-stepper">` +
      `<button type="button" class="meal-step-btn" data-act="minus" aria-label="Fewer portions of ${escapeHtml(p.short)}">−</button>` +
      `<span class="meal-plate-n">${p.servings}</span>` +
      `<button type="button" class="meal-step-btn" data-act="plus" aria-label="More portions of ${escapeHtml(p.short)}">+</button>` +
    `</span>` +
    `<button type="button" class="meal-plate-remove" data-act="remove" aria-label="Remove ${escapeHtml(p.short)}">✕</button></div>`).join('');
  items.querySelectorAll('button').forEach(btn => btn.addEventListener('click', () => {
    const i = +btn.closest('.meal-plate-row').dataset.i;
    const p = _plate[i];
    if (!p || _mealBusy) return;
    if (btn.dataset.act === 'remove') _plate.splice(i, 1);
    else p.servings = _nextServings(p.servings, btn.dataset.act === 'plus' ? 1 : -1);
    _renderPlate();
  }));
  const totals = [['kcal', 'kcal', ''], ['carbs_g', 'carbs', ' g'], ['protein_g', 'protein', ' g'], ['fibre_g', 'fibre', ' g']];
  document.getElementById('meal-plate-totals').innerHTML = totals.map(([k, label, unit]) => {
    const known = _plate.filter(p => p.per[k] != null);
    const sum = known.reduce((a, p) => a + p.per[k] * p.servings, 0);
    // A total that leaves an item out says so rather than reading low.
    const value = !known.length ? '–' : `${Math.round(sum)}${unit}${known.length < _plate.length ? '+' : ''}`;
    return `<div><b>${value}</b><small>${label}</small></div>`;
  }).join('');
  const count = document.getElementById('meal-plate-count');
  if (count) count.textContent = _plate.length > 1 ? ` (${_plate.length})` : '';
  // What these foods are normally eaten with, one tap away.
  const withBox = document.getElementById('meal-plate-with');
  const partners = [];
  for (const p of _plate) {
    const row = _usuals.rows.find(u => u.description.toLowerCase() === p.description.toLowerCase());
    for (const d of row?.with || []) {
      const u = _usuals.rows.find(x => x.description === d);
      if (u && _plateIndex(d) < 0 && !partners.includes(u)) partners.push(u);
    }
  }
  withBox.hidden = !partners.length;
  withBox.innerHTML = partners.length
    ? `<small class="journal-hint">Usually with:</small>` + partners.map((u, i) =>
        `<button type="button" class="meal-chip" data-i="${i}">＋ ${escapeHtml(u.short || u.description)}</button>`).join('')
    : '';
  withBox.querySelectorAll('.meal-chip').forEach(btn => btn.addEventListener('click', () => {
    const u = partners[+btn.dataset.i];
    if (u) _plateAdd(_plateItemFrom(u, 'repeat'));
  }));
}

function _markUsualTiles() {
  document.querySelectorAll('#meal-staples .meal-tile').forEach(tile => {
    const u = _usuals.rows[+tile.dataset.i];
    const i = u ? _plateIndex(u.description) : -1;
    tile.classList.toggle('on-plate', i >= 0);
    const badge = tile.querySelector('.meal-tile-count');
    if (badge) badge.textContent = i >= 0 ? `×${_plate[i].servings}` : '';
  });
}

function _habitLead(habits) {
  if (habits.basis === 'weekdays') return 'On weekdays you usually eat around';
  if (habits.basis === 'weekend') return 'At weekends you usually eat around';
  if (habits.basis === 'all') return 'You usually eat around';
  return `${habits.weekday}s you usually eat around`;
}

function _renderUsuals() {
  const box = document.getElementById('meal-staples');
  if (!box) return;
  const { rows, habits, units } = _usuals;
  if (!rows.length) {
    box.innerHTML = `<small class="journal-hint">Meals you log show up here, ranked for the time of day, ready to log again in one tap.</small>`;
    return;
  }
  const quickSaveOn = localStorage.getItem('meal-quick-save') === '1';
  const shown = _usualsMore ? rows : rows.slice(0, _USUALS_SHOWN);
  const tile = (u, i) => {
    const bits = [];
    if (u.kcal != null) bits.push(`${Math.round(u.kcal)} kcal`);
    if (u.rise != null) bits.push(`rise +${u.rise}`);
    else if (u.n > 1) bits.push(`${u.n}×`);
    return `<button type="button" class="meal-tile" data-i="${i}" title="${escapeHtml(u.description)} — usually around ${escapeHtml(u.usual_time)}">` +
      `<span class="meal-tile-name">${escapeHtml(u.short || u.description)}</span>` +
      `<small>${escapeHtml(bits.join(' · ') || `around ${u.usual_time}`)}</small>` +
      `<b class="meal-tile-count"></b></button>`;
  };
  const today = habits?.today || [];
  const habitLine = today.length
    ? `<div class="meal-habits"><small class="journal-hint">${escapeHtml(_habitLead(habits))}</small>` +
        today.map(h => `<button type="button" class="meal-habit-time${h.logged ? ' done' : ''}${habits.next && habits.next.slot === h.slot ? ' next' : ''}" data-time="${h.time}" ` +
          `title="${h.logged ? 'Already logged on this day' : 'Set the time to ' + h.time}">${h.time}${h.logged ? ' ✓' : ''}</button>`).join('') +
      `</div>`
    : '';
  const week = habits?.by_weekday || {};
  const dayNames = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const weekRows = dayNames.map((d, w) => (week[w] || []).length
    ? `<tr><th>${d}</th><td>${week[w].map(e => `${e.time}${e.n > 1 ? `<small> ${e.n}×</small>` : ''}`).join(' · ')}</td></tr>` : '').join('');
  // The habit times and the per-weekday table live in one fold-out: shown
  // open they pushed the form a screen down on a phone.
  const weekHtml = (habitLine || weekRows)
    ? `<details class="meal-habit-log"><summary>When you usually eat</summary>${habitLine}` +
        (weekRows ? `<table>${weekRows}</table>` : '') +
        `<small class="journal-hint">From ${habits.sittings} sittings on ${habits.days_logged} logged days. It sharpens as you log.</small></details>`
    : '';
  box.innerHTML =
    `<div class="meal-staples-head">` +
      `<b class="meal-usuals-title">Your usuals <span>for ${escapeHtml(_usuals.at.slice(11, 16))}</span></b>` +
      `<label class="meal-quick-toggle" title="When ticked, tapping a meal logs it straight away instead of adding it to a sitting">` +
        `<input type="checkbox" id="meal-quick-save"${quickSaveOn ? ' checked' : ''}> 1-tap save` +
      `</label>` +
    `</div>` +
    `<div class="meal-tiles">${shown.map(tile).join('')}</div>` +
    (rows.length > _USUALS_SHOWN ? `<button type="button" class="meal-usuals-more">${_usualsMore ? 'Fewer' : 'More'}</button>` : '') +
    weekHtml;
  const quickToggle = document.getElementById('meal-quick-save');
  quickToggle?.addEventListener('change', () => {
    localStorage.setItem('meal-quick-save', quickToggle.checked ? '1' : '0');
  });
  box.querySelector('.meal-usuals-more')?.addEventListener('click', () => { _usualsMore = !_usualsMore; _renderUsuals(); });
  box.querySelectorAll('.meal-tile').forEach(btn => btn.addEventListener('click', () => {
    const u = rows[+btn.dataset.i];
    if (!u || _mealBusy) return;
    const item = _plateItemFrom(u, 'repeat');
    // One tap logs it when asked to — unless a sitting is already open.
    if (document.getElementById('meal-quick-save')?.checked && !_plate.length) saveSitting([item]);
    else _plateAdd(item);
  }));
  box.querySelectorAll('.meal-habit-time').forEach(btn => btn.addEventListener('click', () => {
    const day = (document.getElementById('meal-time')?.value || _localNowInput()).slice(0, 10);
    _setMealTime(`${day}T${btn.dataset.time}`, false);
  }));
  _markUsualTiles();
}

// Usuals for the time in the When box. `force` after a change to the log;
// otherwise only once the time has moved far enough to change the ranking.
async function loadMealUsuals(force) {
  if (!document.getElementById('meal-staples')) return;
  const at = document.getElementById('meal-time')?.value || _localNowInput();
  if (!force && _usuals.at) {
    const moved = Math.abs(new Date(at) - new Date(_usuals.at)) / 60000;
    if (moved < _USUALS_REFRESH_MIN) return;
  }
  const user = activeUser;
  try {
    const res = await fetch(withUser(`/api/meals/usuals?at=${encodeURIComponent(at)}&limit=12`), { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (user !== activeUser) return;
    _usuals = { rows: data.usuals || [], habits: data.habits || null, units: data.units || 'mmol/L', at };
    _renderUsuals();
    if (_plate.length) _renderPlate();
  } catch (e) {
    console.error('Usual meals load failed:', e);
  }
}

// The item in the form, moved onto the sitting.
function _addFormToPlate() {
  const description = document.getElementById('meal-desc').value.trim();
  if (!description) { _mealStatus('Type what you ate first, or tap one of your usuals.', { kind: 'error' }); return false; }
  // A bare link is not a food yet: read the page first.
  if (/^https?:\/\/\S+$/i.test(description) && !_mealEstimate) { estimateMealFromText(); return false; }
  const m = { description, servings: _mealServings(), estimate: _mealEstimate,
    tags: document.getElementById('meal-tags').value };
  for (const k of MEAL_MACROS) {
    const v = document.getElementById(`meal-${k}`).value;
    m[k] = v === '' ? null : Number(v);
  }
  _plateAdd(_plateItemFrom(m, _mealSource));
  const t = document.getElementById('meal-time').value;
  const auto = _mealTimeAuto;
  _resetMealForm();
  if (!auto) _setMealTime(t, false);
  _mealStatus(`Added "${_mealShort(description, 40)}" to this sitting.`, { kind: 'ok', top: true });
  return true;
}

// Save every item of the sitting at one time. `direct` saves those items
// without going through the sitting (1-tap save).
async function saveSitting(direct = null) {
  if (_mealBusy) return;
  if (!direct && _mealEditId == null && document.getElementById('meal-desc').value.trim()) {
    if (!_addFormToPlate()) return;
  }
  const items = direct || _plate.slice();
  if (!items.length) return;
  if (_mealTimeAuto) _setMealTime(_localNowInput(), true);
  const eaten_at = document.getElementById('meal-time').value;
  const day = eaten_at.slice(0, 10);
  const saved = [];
  let failed = null;
  _setMealBusy(true, 'meal-plate-save', 'Saving…');
  _mealStatus('Saving…', { top: true });
  try {
    for (const it of items) saved.push((await _postMeal(_plateBody(it, eaten_at))).id);
  } catch (e) {
    failed = e;
  } finally {
    _setMealBusy(false);
  }
  // Whatever did not save stays on the sitting.
  if (!direct) _plate = items.slice(saved.length);
  else if (failed) for (const it of items.slice(saved.length)) _plateAdd(it);
  _renderPlate();
  const what = items.length === 1 ? `"${_mealShort(items[0].description, 40)}"` : `${items.length} items`;
  if (failed) {
    _mealStatus(`Saved ${saved.length} of ${items.length}: ${_mealFailText(failed)}. The rest is still on the sitting — try again.`, { kind: 'error', top: true });
  } else {
    _mealStatus(`Saved ${what} at ${eaten_at.slice(11, 16)}.`, { kind: 'ok', top: true, action: { label: 'Undo', fn: async () => {
      try {
        for (const id of saved) {
          const r = await fetch(withUser(`/api/meals/${id}`), { method: 'DELETE' });
          if (!r.ok && r.status !== 404) throw new Error(`HTTP ${r.status}`);
        }
        // Back on the sitting, so a wrong time or portion is one fix away.
        _setMealTime(eaten_at, false);
        for (const it of items) if (_plateIndex(it.description) < 0) _plate.push(it);
        _renderPlate();
        _mealStatus('Removed — it is back on the sitting to fix or drop.', { kind: 'ok', top: true });
      } catch (e) {
        _mealStatus(`Undo failed: ${_mealFailText(e)}.`, { kind: 'error', top: true });
      }
      _afterMealChange(day);
    } } });
  }
  if (saved.length) _afterMealChange(day);
}

async function loadMealLog() {
  const list = document.getElementById('meal-list');
  if (!list) return;
  const timeEl = document.getElementById('meal-time');
  if (!timeEl.value) timeEl.value = _localNowInput();
  const day = timeEl.value.slice(0, 10);
  try {
    const res = await fetch(withUser(`/api/meals?start=${day}&end=${day}`), { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (_plateUser !== activeUser) { _plate = []; _plateUser = activeUser; _renderPlate(); }
    loadMealUsuals(true);
    const mealUnit = data.units || 'mmol/L';
    list.innerHTML = (data.meals || []).length
      ? data.meals.map(m => `<div class="meal-item" data-id="${m.id}">` +
          `<span class="meal-when">${escapeHtml(m.eaten_at.slice(11, 16))}</span>` +
          `<span class="meal-name" title="${escapeHtml(m.description)}">${escapeHtml(_mealShort(m.description, 46))}` +
          `${m.servings > 1 ? ` ×${m.servings}` : ''}${m.carbs_g != null ? ` · ${m.carbs_g} g carbs` : ''}</span>` +
          `${data.glucose_available ? _respChip(m.response, mealUnit) : ''}` +
          `<button type="button" data-act="edit" aria-label="Edit ${escapeHtml(_mealShort(m.description, 40))}">Edit</button>` +
          `<button type="button" data-act="del" aria-label="Delete ${escapeHtml(_mealShort(m.description, 40))}">Delete</button></div>`).join('')
      : `<small class="journal-hint">No meals logged on ${escapeHtml(day)}.</small>`;
    list.querySelectorAll('.meal-item').forEach(row => {
      const meal = data.meals.find(m => String(m.id) === row.dataset.id);
      row.querySelector('[data-act="edit"]').addEventListener('click', () => {
        _resetMealForm();
        _mealEditId = meal.id;
        _mealEditOriginal = meal;
        _syncMealButtons();
        document.getElementById('meal-form')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        _setMealTime(meal.eaten_at.slice(0, 16), false);
        _fillMealForm(meal, meal.source);
        const drawer = document.getElementById('meal-details-drawer');
        if (drawer) drawer.open = true;
        document.getElementById('meal-cancel').hidden = false;
        _mealStatus('Editing — save to update.');
      });
      row.querySelector('[data-act="del"]').addEventListener('click', async () => {
        // No confirm box: the delete is immediate and Undo puts it back.
        if (_mealBusy) return;
        _setMealBusy(true);
        try {
          const r = await fetch(withUser(`/api/meals/${meal.id}`), { method: 'DELETE' });
          if (!r.ok && r.status !== 404) throw new Error(`HTTP ${r.status}`);
          if (_mealEditId === meal.id) _resetMealForm();
          _mealStatus(`Deleted "${_mealShort(meal.description, 40)}".`, { kind: 'ok', action: { label: 'Undo', fn: async () => {
            try {
              await _postMeal(_mealBodyFrom(meal));
              _mealStatus('Put back.', { kind: 'ok' });
            } catch (e) {
              _mealStatus(`Could not put it back: ${_mealFailText(e)}.`, { kind: 'error' });
            }
            _afterMealChange(meal.date);
          } } });
        } catch (e) {
          _mealStatus(`Delete failed: ${_mealFailText(e)}.`, { kind: 'error' });
        } finally {
          _setMealBusy(false);
        }
        _afterMealChange(meal.date);
      });
    });
  } catch (e) {
    console.error('Meal log load failed:', e);
  }
}

async function saveMeal() {
  if (_mealBusy) return;
  const editing = _mealEditId != null;
  // A time nobody picked means "now" — as of this tap, not of page load.
  if (!editing && _mealTimeAuto) _setMealTime(_localNowInput(), true);
  const eaten_at = document.getElementById('meal-time').value;
  const description = document.getElementById('meal-desc').value.trim();
  if (!eaten_at || !description) { _mealStatus('Add a time and a description.', { kind: 'error' }); return; }
  // A bare link is not a meal yet: read the page first, save on the next tap.
  if (/^https?:\/\/\S+$/i.test(description) && !_mealEstimate) { estimateMealFromText(); return; }
  const body = { user: activeUser, eaten_at, description, source: _mealSource, servings: _mealServings() };
  if (editing) body.id = _mealEditId;
  if (_mealEstimate) body.estimate = _mealEstimate;
  for (const k of MEAL_MACROS) {
    const v = document.getElementById(`meal-${k}`).value;
    body[k] = v === '' ? null : Number(v);
  }
  const tags = document.getElementById('meal-tags').value.split(',').map(t => t.trim()).filter(Boolean);
  if (tags.length) body.tags = tags;
  const original = _mealEditOriginal;
  const wasAuto = _mealTimeAuto;
  _setMealBusy(true, 'meal-save', 'Saving…');
  _mealStatus('Saving…');
  try {
    const out = await _postMeal(body);
    const day = eaten_at.slice(0, 10);
    _setMealBusy(false);
    _resetMealForm();
    // Backfilling a past time: keep it for the next item of the same sitting.
    if (!wasAuto && !editing) _setMealTime(eaten_at, false);
    const label = `"${_mealShort(description, 40)}" at ${eaten_at.slice(11, 16)}`;
    const undo = editing
      ? (original ? async () => {
          try {
            await _postMeal({ ..._mealBodyFrom(original), id: original.id });
            _mealStatus('Edit undone.', { kind: 'ok' });
          } catch (e) {
            _mealStatus(`Undo failed: ${_mealFailText(e)}.`, { kind: 'error' });
          }
          _afterMealChange(original.date);
          if (original.date !== day) _afterMealChange(day);
        } : null)
      : async () => {
          try {
            const r = await fetch(withUser(`/api/meals/${out.id}`), { method: 'DELETE' });
            if (!r.ok && r.status !== 404) throw new Error(`HTTP ${r.status}`);
            // Back in the form, so a wrong time or portion is one fix away.
            _setMealTime(eaten_at, false);
            _fillMealForm({ ...body, tags: body.tags || '' }, body.source);
            _mealEstimate = body.estimate || null;
            _mealStatus('Removed — it is back in the form to fix or drop.', { kind: 'ok' });
          } catch (e) {
            _mealStatus(`Undo failed: ${_mealFailText(e)}.`, { kind: 'error' });
          }
          _afterMealChange(day);
        };
    _mealStatus(`${editing ? 'Updated' : 'Saved'} ${label}.`, { kind: 'ok', action: undo ? { label: 'Undo', fn: undo } : undefined });
    _afterMealChange(day);
  } catch (e) {
    _mealStatus(`Save failed: ${_mealFailText(e)}. Nothing was lost — try again.`, { kind: 'error' });
  } finally {
    _setMealBusy(false);
  }
}

// ---------------------------------------------------------------------------
// Typing a meal: your own history first, then a text estimate.
// ---------------------------------------------------------------------------
let _mealSuggestTimer = null;
let _mealSuggestRows = [];

function _mealMacroSummary(m) {
  const bits = [];
  if (m.kcal != null) bits.push(`${Math.round(m.kcal)} kcal`);
  if (m.carbs_g != null) bits.push(`${m.carbs_g} g carbs`);
  if (m.protein_g != null) bits.push(`${m.protein_g} g protein`);
  return bits.join(' · ');
}

function _hideMealSuggest() {
  const box = document.getElementById('meal-suggest');
  if (box) { box.hidden = true; box.innerHTML = ''; }
  _mealSuggestRows = [];
}

async function fetchMealSuggestions() {
  const box = document.getElementById('meal-suggest');
  const q = document.getElementById('meal-desc')?.value.trim() || '';
  if (!box) return;
  if (q.length < 2) { _hideMealSuggest(); return; }
  try {
    const res = await fetch(withUser(`/api/meals/suggest?q=${encodeURIComponent(q)}`), { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    // A later keystroke may have already moved on.
    if ((document.getElementById('meal-desc')?.value.trim() || '') !== q) return;
    _mealSuggestRows = data.suggestions || [];
    if (!_mealSuggestRows.length) { _hideMealSuggest(); return; }
    box.innerHTML = `<small class="journal-hint">Logged before — tap to reuse its macros:</small>` +
      _mealSuggestRows.map((m, i) => `<button type="button" class="meal-suggest-row" data-i="${i}">
        <span class="meal-suggest-desc">${escapeHtml(m.short || _mealShort(m.description))}</span>
        <span class="meal-suggest-macros">${escapeHtml(_mealMacroSummary(m) || 'no macros saved')}${m.n > 1 ? ` · ${m.n}×` : ''}</span>
      </button>`).join('');
    box.hidden = false;
    box.querySelectorAll('.meal-suggest-row').forEach(btn => btn.addEventListener('click', () => {
      const m = _mealSuggestRows[+btn.dataset.i];
      if (!m) return;
      _fillMealForm(m, 'repeat');
      _hideMealSuggest();
      const drawer = document.getElementById('meal-details-drawer');
      if (drawer && m.has_macros) drawer.open = true;
      _mealStatus(m.has_macros
        ? 'Filled from the last time you logged this — check and save.'
        : 'No macros saved for that one — press Get stats or fill them in.');
    }));
  } catch (e) {
    _hideMealSuggest();
  }
}

async function estimateMealFromText() {
  const desc = document.getElementById('meal-desc')?.value.trim() || '';
  if (_mealBusy) return;
  if (!desc) { _mealStatus('Type what you ate first.', { kind: 'error' }); return; }
  _hideMealSuggest();
  const isLink = /^https?:\/\/\S+$/i.test(desc);
  _setMealBusy(true, 'meal-text-btn', isLink ? 'Reading…' : 'Estimating…');
  _mealStatus(isLink ? 'Reading the nutrition from that page…' : 'Working out the macros from your description…');
  try {
    const res = await fetch('/api/meals/estimate-text', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user: activeUser, description: desc }),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(out.detail || `HTTP ${res.status}`);
    const est = out.estimate;
    _mealEstimate = est;
    const fromLink = out.source === 'link';
    // Keep the user's own words as the description; take only the numbers.
    // A pasted link is not a name, so there the page's product name is used.
    _fillMealForm(fromLink ? est : { ...est, description: desc }, 'text');
    const drawer = document.getElementById('meal-details-drawer');
    if (drawer) drawer.open = true;
    const items = (est.items || []).map(i => i.grams ? `${i.name} ${Math.round(i.grams)} g` : i.name).join(', ');
    _mealStatus(fromLink
      ? `Read from the page. ${est.notes || ''} Set × for how much you had, then save.`
      : `Estimate (${est.confidence} confidence)${items ? ': ' + items : ''}. ${est.notes || ''} Check, then save.`);
  } catch (e) {
    _mealStatus(`${isLink ? 'Could not read that page' : 'Estimate failed'}: ${_mealFailText(e)}`, { kind: 'error' });
  } finally {
    _setMealBusy(false);
  }
}

// Downscale to ≤1280 px JPEG: smaller upload, fewer image tokens, same estimate.
function _shrinkImage(file, maxSide = 1280) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => {
      const scale = Math.min(1, maxSide / Math.max(img.width, img.height));
      const c = document.createElement('canvas');
      c.width = Math.round(img.width * scale); c.height = Math.round(img.height * scale);
      c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
      URL.revokeObjectURL(img.src);
      resolve(c.toDataURL('image/jpeg', 0.85).split(',')[1]);
    };
    img.onerror = () => reject(new Error('Could not read image'));
    img.src = URL.createObjectURL(file);
  });
}

// The last photos picked, kept so a failed estimate can be retried without
// taking the picture again.
let _mealLastPhotos = null;

async function estimateMealPhotos(fileList) {
  if (_mealBusy) return;
  const all = Array.from(fileList || []);
  const files = all.slice(0, 5);
  if (!files.length) return;
  _mealLastPhotos = files;
  const skipped = all.length - files.length;
  const label = files.length === 1 ? 'photo' : `${files.length} photos`;
  const retry = { label: 'Try again', fn: () => estimateMealPhotos(_mealLastPhotos) };
  _setMealBusy(true, 'meal-photo-btn', 'Estimating…');
  _mealStatus(`Estimating from ${label}…${skipped > 0 ? ' (using first 5)' : ''}`);
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), 90000);
  try {
    const shrunk = await Promise.allSettled(files.map(f => _shrinkImage(f)));
    const images = shrunk.filter(r => r.status === 'fulfilled')
      .map(r => ({ image_b64: r.value, media_type: 'image/jpeg' }));
    const unreadable = files.length - images.length;
    if (!images.length) {
      _mealStatus('That photo could not be opened here (some phones save a format browsers cannot read). ' +
        'Take it with Camera, send a screenshot instead, or type what it was and press Get stats.', { kind: 'error' });
      return;
    }
    const note = document.getElementById('meal-desc').value.trim();
    const res = await fetch('/api/meals/estimate', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user: activeUser, images, note }), signal: ctl.signal,
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(out.detail || `HTTP ${res.status}`);
    const est = out.estimate;
    _mealEstimate = est;
    _fillMealForm(est, 'photo');
    const drawer = document.getElementById('meal-details-drawer');
    if (drawer) drawer.open = true;
    const items = (est.items || []).map(i => i.grams ? `${i.name} ${Math.round(i.grams)} g` : i.name).join(', ');
    _mealStatus(`Estimate (${est.confidence} confidence)${items ? ': ' + items : ''}. ${est.notes || ''} ` +
      `${unreadable ? `(${unreadable} photo${unreadable > 1 ? 's' : ''} could not be read.) ` : ''}Check, then save.`);
  } catch (e) {
    _mealStatus(`Photo estimate failed: ${_mealFailText(e)}. Your ${label} ${files.length === 1 ? 'is' : 'are'} kept — ` +
      'try again, or type what it was and press Get stats.', { kind: 'error', action: retry });
  } finally {
    clearTimeout(timer);
    _setMealBusy(false);
  }
}

// A product looked up while something is already typed is added to it —
// unless it is the same product again (a second scan used to name the meal
// "X + X" while keeping one portion's numbers).
function _barcodeName(current, name) {
  const cur = String(current || '').trim();
  if (!cur || cur.toLowerCase().split(' + ').includes(String(name).trim().toLowerCase())) return cur || name;
  return `${cur} + ${name}`;
}

// The barcode row sits beside the photo buttons now, not inside the drawer.
function _showBarcodeRow(show) {
  const row = document.getElementById('meal-barcode-row');
  const btn = document.getElementById('meal-barcode-open');
  if (row) row.hidden = !show;
  if (btn) btn.setAttribute('aria-expanded', show ? 'true' : 'false');
}

async function lookupMealBarcode() {
  const code = document.getElementById('meal-barcode').value.trim();
  const grams = Number(document.getElementById('meal-grams').value) || null;
  if (_mealBusy) return;
  if (!code) { _mealStatus('Enter or scan a barcode.', { kind: 'error' }); return; }
  _setMealBusy(true, 'meal-barcode-btn', 'Looking up…');
  _mealStatus('Looking up…');
  try {
    const res = await fetch(`/api/meals/barcode/${encodeURIComponent(code)}`);
    const p = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(p.detail || `HTTP ${res.status}`);
    const g = grams || p.serving_g || 100;
    const scaled = {};
    for (const k of MEAL_MACROS) {
      const v = p.per_100g?.[k];
      scaled[k] = v == null ? '' : Math.round(v * g / 10) / 10;
    }
    const desc = document.getElementById('meal-desc');
    _fillMealForm({ ...scaled, description: _barcodeName(desc.value, p.name) }, 'barcode');
    if (!grams) document.getElementById('meal-grams').value = g;
    const drawer = document.getElementById('meal-details-drawer');
    if (drawer) drawer.open = true;
    _mealStatus(`${p.name}: macros for ${g} g${grams ? '' : (p.serving_g ? ' (one serving)' : ' (per 100 g — set your grams)')}. Check, then save.`);
  } catch (e) {
    _mealStatus(`Barcode lookup failed: ${_mealFailText(e)}. Type the name and press Get stats instead.`, { kind: 'error' });
  } finally {
    _setMealBusy(false);
  }
}

async function scanBarcodePhoto(file) {
  try {
    const detector = new BarcodeDetector({ formats: ['ean_13', 'ean_8', 'upc_a', 'upc_e'] });
    const codes = await detector.detect(await createImageBitmap(file));
    if (!codes.length) {
      _mealStatus('No barcode found in that photo — hold it flat and fill the frame, or type the number.', { kind: 'error' });
      document.getElementById('meal-barcode')?.focus();
      return;
    }
    document.getElementById('meal-barcode').value = codes[0].rawValue;
    lookupMealBarcode();
  } catch (e) {
    _mealStatus(`Barcode scan failed: ${_mealFailText(e)}. Type the number under the bars instead.`, { kind: 'error' });
  }
}

(function initMealForm() {
  if (!document.getElementById('meal-form')) return;
  const timeBox = document.getElementById('meal-time');
  timeBox.value = _localNowInput();
  timeBox.addEventListener('change', () => {
    // Picked by hand: stop following the clock.
    _mealTimeAuto = false; _mealTimeSetAt = Date.now(); _markTimeChip(null);
    _renderPlateTime();
    loadMealLog();
  });
  document.querySelectorAll('#meal-time-chips .meal-time-chip').forEach(btn => btn.addEventListener('click', () => {
    const ago = Number(btn.dataset.ago) || 0;
    _setMealTime(_localInput(new Date(Date.now() - ago * 60000)), ago === 0, ago);
  }));
  // Keep "now" honest while the page sits open, and when it comes back.
  setInterval(_refreshMealTime, 30000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) _refreshMealTime(); });
  window.addEventListener('focus', _refreshMealTime);
  document.getElementById('journal-subtabs')?.addEventListener('click', _refreshMealTime);
  document.getElementById('meal-servings-minus')?.addEventListener('click', () => _stepServings(-1));
  document.getElementById('meal-servings-plus')?.addEventListener('click', () => _stepServings(1));
  document.getElementById('meal-save').addEventListener('click', saveMeal);
  document.getElementById('meal-add-plate')?.addEventListener('click', () => { if (!_mealBusy) _addFormToPlate(); });
  document.getElementById('meal-plate-save')?.addEventListener('click', () => saveSitting());
  document.getElementById('meal-plate-clear')?.addEventListener('click', () => {
    if (_mealBusy) return;
    _plate = [];
    _renderPlate();
    _mealStatus('');
  });
  document.getElementById('meal-cancel').addEventListener('click', () => { _resetMealForm(); _mealStatus(''); });
  const camPhoto = document.getElementById('meal-photo-camera');
  document.getElementById('meal-photo-camera-btn')?.addEventListener('click', () => camPhoto?.click());
  camPhoto?.addEventListener('change', () => { if (camPhoto.files?.length) estimateMealPhotos(camPhoto.files); camPhoto.value = ''; });
  const photo = document.getElementById('meal-photo');
  document.getElementById('meal-photo-btn').addEventListener('click', () => photo.click());
  photo.addEventListener('change', () => { if (photo.files?.length) estimateMealPhotos(photo.files); photo.value = ''; });
  document.getElementById('meal-text-btn')?.addEventListener('click', estimateMealFromText);
  document.getElementById('meal-servings')?.addEventListener('change', _applyServings);
  // Typing a macro by hand redefines what one portion is.
  for (const k of MEAL_MACROS) {
    document.getElementById(`meal-${k}`)?.addEventListener('change', _snapshotPerServing);
  }
  const desc = document.getElementById('meal-desc');
  desc?.addEventListener('input', () => {
    clearTimeout(_mealSuggestTimer);
    _mealSuggestTimer = setTimeout(fetchMealSuggestions, 250);
  });
  desc?.addEventListener('keydown', e => {
    if (e.key === 'Escape') _hideMealSuggest();
    if (e.key === 'Enter') { e.preventDefault(); _hideMealSuggest(); estimateMealFromText(); }
  });
  document.addEventListener('click', e => {
    if (!e.target.closest('#meal-suggest') && e.target !== desc) _hideMealSuggest();
  });
  document.getElementById('meal-barcode-btn').addEventListener('click', lookupMealBarcode);
  for (const id of ['meal-barcode', 'meal-grams']) {
    document.getElementById(id)?.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); lookupMealBarcode(); }
    });
  }
  const canScan = 'BarcodeDetector' in window;
  document.getElementById('meal-barcode-open')?.addEventListener('click', () => {
    const row = document.getElementById('meal-barcode-row');
    const opening = row.hidden;
    _showBarcodeRow(opening);
    if (!opening) return;
    // Phones that can read a barcode go straight to the camera; the number
    // box stays underneath for when the scan misses.
    if (canScan) document.getElementById('meal-barcode-photo').click();
    else document.getElementById('meal-barcode').focus();
  });
  if (canScan) {
    const scan = document.getElementById('meal-barcode-scan');
    const bphoto = document.getElementById('meal-barcode-photo');
    scan.hidden = false;
    scan.addEventListener('click', () => bphoto.click());
    bphoto.addEventListener('change', () => { if (bphoto.files[0]) scanBarcodePhoto(bphoto.files[0]); bphoto.value = ''; });
  }
})();

async function importGlucoseCsv() {
  const input = document.getElementById('glucose-file');
  const status = document.getElementById('glucose-import-status');
  const file = input?.files?.[0];
  if (!file) { status.textContent = 'Choose a LibreView CSV first.'; return; }
  status.textContent = 'Importing…';
  try {
    const csv = await file.text();
    const res = await fetch('/api/glucose/import', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user: activeUser, csv }),
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
    status.textContent = `Imported ${body.imported} readings (${body.first} → ${body.last}).`;
    input.value = '';
    loadDashboard();
  } catch (e) {
    status.textContent = `Import failed: ${e.message}`;
  }
}
document.getElementById('glucose-import-btn')?.addEventListener('click', importGlucoseCsv);

// Per-limb muscle / fat history. Garmin Connect has no fields for these, so
// they exist only in the local scale_readings extras.
function renderScaleSegments(readings) {
  const data = (readings || []).filter(r => r.extras?.segments);
  const segs = [
    ['left_arm', 'Left arm', tc('#60a5fa')], ['right_arm', 'Right arm', tc('#a78bfa')],
    ['trunk', 'Trunk', tc('#fbbf24')], ['left_leg', 'Left leg', tc('#34d399')], ['right_leg', 'Right leg', tc('#f472b6')],
  ];
  for (const [sectionId, canvasId, key, field, ratingField] of [
    ['scale-seg-muscle-section', 'scale-seg-muscle-chart', 'scaleSegMuscle', 'muscle_pct', 'muscle_rating'],
    ['scale-seg-fat-section', 'scale-seg-fat-chart', 'scaleSegFat', 'fat_pct', 'fat_rating'],
  ]) {
    const section = document.getElementById(sectionId);
    if (!section) continue;
    destroyAux(key);
    if (data.length === 0) { section.style.display = 'none'; continue; }
    section.style.display = '';
    const ctx = document.getElementById(canvasId);
    if (!ctx) continue;
    auxCharts[key] = new Chart(ctx, {
      type: 'line',
      data: {
        labels: data.map(r => (r.taken_at || r.date || '').slice(5, 16).replace('T', ' ')),
        datasets: segs.map(([seg, label, color]) => ({
          label, borderColor: color, backgroundColor: 'transparent', tension: 0.3, spanGaps: true,
          data: data.map(r => r.extras.segments?.[seg]?.[field] ?? null),
        })),
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        scales: { x: commonScales().x, y: commonScales('% of standard').y },
        plugins: {
          ...commonPlugins(),
          tooltip: {
            ...(commonPlugins().tooltip || {}),
            callbacks: {
              label: (c) => {
                const seg = segs[c.datasetIndex][0];
                const rating = data[c.dataIndex].extras.segments?.[seg]?.[ratingField];
                return `${c.dataset.label}: ${c.parsed.y?.toFixed(1)}%${rating ? ` (${rating})` : ''}`;
              },
            },
          },
        },
      },
    });
  }
}

// Latest reading's Fitdays-style ratings, as chips under the Scale Detail chart.
function renderScaleRatings(readings) {
  const el = document.getElementById('scale-ratings');
  if (!el) return;
  const latest = [...(readings || [])].reverse().find(r => r.extras?.ratings);
  const labels = Object.fromEntries(Object.entries(_SCAN_RATING_KEYS).map(([l, k]) => [k, l]));
  const ratings = latest?.extras?.ratings || {};
  el.innerHTML = Object.keys(ratings).length
    ? `<small>Latest (${(latest.taken_at || latest.date || '').slice(0, 10)}):</small> ` +
      Object.entries(ratings).map(([k, r]) => `<span class="scale-rating-item">${labels[k] || k}${_ratingChip(r)}</span>`).join('')
    : '';
}

function renderScaleDetail(readings) {
  renderScaleSegments(readings);
  const section = document.getElementById('scale-detail-section');
  if (!section) return;
  const data = (readings || []).filter(r =>
    r.extras?.fat_mass_kg != null || r.extras?.fat_free_mass_kg != null || r.extras?.bmr_kcal != null);
  destroyAux('scaleDetail');
  if (data.length === 0) { section.style.display = 'none'; return; }
  section.style.display = '';

  renderScaleRatings(readings);
  const ctx = document.getElementById('scale-detail-chart');
  if (!ctx) return;
  const labels = data.map(r => (r.date || r.taken_at || '').slice(5, 10));

  auxCharts.scaleDetail = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: 'Fat mass (kg)',
          data: data.map(r => r.extras?.fat_mass_kg ?? null),
          borderColor: tc('#fbbf24'),
          backgroundColor: tc('rgba(251,191,36,0.12)'),
          tension: 0.3, spanGaps: true, yAxisID: 'y',
        },
        {
          label: 'Fat-free mass (kg)',
          data: data.map(r => r.extras?.fat_free_mass_kg ?? null),
          borderColor: tc('#10b981'),
          backgroundColor: tc('rgba(16,185,129,0.12)'),
          tension: 0.3, spanGaps: true, yAxisID: 'y',
        },
        {
          label: 'BMR (kcal)',
          data: data.map(r => r.extras?.bmr_kcal ?? null),
          borderColor: tc('#a78bfa'),
          backgroundColor: 'transparent',
          borderDash: [4, 4],
          tension: 0.3, spanGaps: true, yAxisID: 'y1',
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: commonScales().x,
        y: { ...commonScales('kg').y, position: 'left' },
        y1: { ...commonScales('kcal').y, position: 'right', grid: { drawOnChartArea: false } },
      },
      plugins: commonPlugins(),
    },
  });
}

function renderBehaviorImpact(rows, metric) {
  const data = (rows || []).filter(r => r[`${metric}_with`] != null && r[`${metric}_without`] != null);
  // † = the gap mostly disappears once drinking days are removed; ≈ = logged
  // on the same days as another habit, so it is one finding, not two.
  const labels = data.map(r =>
    r.behavior + (r.alcohol_confounded ? ' †' : '') + (r.overlaps?.length ? ' ≈' : ''));
  const ctx = document.getElementById('behavior-impact-chart');
  if (!ctx) return;

  destroyAux('behavior');

  const note = document.getElementById('behavior-note');
  if (note) {
    const flagged = data.filter(r => r.alcohol_confounded);
    const paired = data.filter(r => r.overlaps?.length);
    const caveats = [
      flagged.length
        ? `† ${flagged.map(r => r.behavior).join(', ')}: the gap mostly closes once drinking days are removed — alcohol is doing the work, not the habit.`
        : '',
      paired.length
        ? `≈ ${paired.map(r => `${r.behavior} (same days as ${r.overlaps.map(o => o.behavior).join(', ')})`).join('; ')} — logged together, so read them as one finding.`
        : '',
    ].filter(Boolean);
    note.textContent = data.length
      ? `Showing ${data.length} behavior${data.length === 1 ? '' : 's'} with ≥3 occurrences. Bars show the average ${metric.toUpperCase()} on days WITH vs WITHOUT the behavior. ${caveats.join(' ')}`
      : 'Not enough lifestyle journal entries to compare. Log behaviours in Garmin Connect to populate this chart.';
  }

  auxCharts.behavior = new Chart(ctx, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        {
          label: `Without (${metric})`,
          data: data.map(r => r[`${metric}_without`]),
          backgroundColor: tc('#3a3f5a'),
        },
        {
          label: `With (${metric})`,
          data: data.map(r => r[`${metric}_with`]),
          backgroundColor: tc('#4f9cf9'),
        },
      ],
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { ticks: { color: tc('#8892a4') }, grid: { color: tc('#2e3350') } },
        y: { ticks: { color: tc('#8892a4') }, grid: { color: tc('#2e3350') } },
      },
      plugins: commonPlugins({
        tooltip: {
          backgroundColor: tc('#22263a'),
          borderColor: tc('#2e3350'),
          borderWidth: 1,
          titleColor: tc('#e2e8f0'),
          bodyColor: tc('#8892a4'),
          callbacks: {
            afterBody: items => {
              const i = items[0]?.dataIndex;
              if (i == null) return '';
              const r = data[i];
              const delta = r[`${metric}_delta`];
              const sign = delta >= 0 ? '+' : '';
              return [`Δ ${sign}${delta} (${r.n_with} with / ${r.n_without} without)`];
            },
          },
        },
      }),
    },
  });
}

function renderAnomalyCalendar(payload) {
  const container = document.getElementById('anomaly-calendar');
  if (!container) return;
  container.innerHTML = '';

  const { dates = [], keys = [], matrix = [] } = payload || {};
  if (!dates.length) {
    container.innerHTML = '<div class="empty-state">No data in range</div>';
    return;
  }

  const labelMap = {
    sleepScore: 'Sleep',
    avgOvernightHrv: 'HRV',
    restingHeartRate: 'RHR',
    stressPercentage: 'Stress',
    bodyBatteryAtWakeTime: 'Battery',
  };

  // For metrics where lower is better (RHR, stress), flip sign so green = good.
  const inverted = new Set(['restingHeartRate', 'stressPercentage']);

  function colorFor(z, key) {
    if (z == null) return tc('#1a1d27');
    const adj = inverted.has(key) ? -z : z;
    // Clamp z between -3 and +3
    const c = Math.max(-3, Math.min(3, adj));
    if (c >= 0) {
      const a = Math.min(1, c / 2);
      return `rgba(52, 211, 153, ${0.15 + a * 0.7})`;
    }
    const a = Math.min(1, -c / 2);
    return `rgba(248, 113, 113, ${0.15 + a * 0.7})`;
  }

  const grid = document.createElement('div');
  grid.className = 'anomaly-grid';
  grid.style.gridTemplateColumns = `120px repeat(${dates.length}, 1fr)`;

  // Header row
  grid.appendChild(document.createElement('div'));
  dates.forEach(d => {
    const h = document.createElement('div');
    h.className = 'anomaly-col-label';
    h.textContent = d.slice(5);
    grid.appendChild(h);
  });

  keys.forEach((key, i) => {
    const label = document.createElement('div');
    label.className = 'anomaly-row-label';
    label.textContent = labelMap[key] || key;
    grid.appendChild(label);
    matrix[i].forEach((z, j) => {
      const cell = document.createElement('div');
      cell.className = 'anomaly-cell';
      cell.style.background = colorFor(z, key);
      cell.title = `${labelMap[key] || key} · ${dates[j]}\nz = ${z == null ? '—' : z.toFixed(2)}`;
      grid.appendChild(cell);
    });
  });

  container.appendChild(grid);
}

function renderHrZones(payload) {
  const rows = payload?.by_type || [];
  const ctx = document.getElementById('hr-zones-chart');
  if (!ctx) return;

  destroyAux('hrZones');
  auxCharts.hrZones = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: rows.map(r => r.activity_type),
      datasets: [
        { label: 'Z1 warm-up',  data: rows.map(r => r.z1), backgroundColor: tc('#4f9cf9') },
        { label: 'Z2 easy',     data: rows.map(r => r.z2), backgroundColor: tc('#34d399') },
        { label: 'Z3 aerobic',  data: rows.map(r => r.z3), backgroundColor: tc('#fbbf24') },
        { label: 'Z4 threshold', data: rows.map(r => r.z4), backgroundColor: tc('#fb923c') },
        { label: 'Z5 max',      data: rows.map(r => r.z5), backgroundColor: tc('#f87171') },
      ],
    },
    options: {
      indexAxis: 'y',
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        x: { stacked: true, ...commonScales('minutes').x, ticks: { color: tc('#8892a4') } },
        y: { stacked: true, ticks: { color: tc('#8892a4') }, grid: { color: tc('#2e3350') } },
      },
      plugins: commonPlugins(),
    },
  });
}

function renderCorrelationMatrix(payload) {
  const container = document.getElementById('correlation-matrix');
  if (!container) return;
  container.innerHTML = '';

  const { keys = [], matrix = [] } = payload || {};
  if (!keys.length || !matrix.length) {
    container.innerHTML = '<div class="empty-state">Not enough data</div>';
    return;
  }

  const shortNames = {
    sleepScore: 'Sleep',
    avgOvernightHrv: 'HRV',
    restingHeartRate: 'RHR',
    stressPercentage: 'Stress',
    bodyBatteryAtWakeTime: 'Battery',
    totalSteps: 'Steps',
    deepSleepSeconds: 'Deep',
    remSleepSeconds: 'REM',
    moderateIntensityMinutes: 'Mod min',
    vigorousIntensityMinutes: 'Vig min',
  };

  function colorFor(v) {
    if (v == null || isNaN(v)) return tc('#1a1d27');
    if (v >= 0) {
      const a = Math.min(1, v);
      return `rgba(79, 156, 249, ${0.15 + a * 0.7})`;
    }
    const a = Math.min(1, -v);
    return `rgba(248, 113, 113, ${0.15 + a * 0.7})`;
  }

  const grid = document.createElement('div');
  grid.className = 'correlation-grid';
  grid.style.gridTemplateColumns = `100px repeat(${keys.length}, minmax(60px, 1fr))`;

  // Header row
  grid.appendChild(document.createElement('div'));
  keys.forEach(k => {
    const h = document.createElement('div');
    h.className = 'corr-col-label';
    h.textContent = shortNames[k] || k;
    grid.appendChild(h);
  });

  keys.forEach((rowKey, i) => {
    const lbl = document.createElement('div');
    lbl.className = 'corr-row-label';
    lbl.textContent = shortNames[rowKey] || rowKey;
    grid.appendChild(lbl);
    matrix[i].forEach((v, j) => {
      const cell = document.createElement('div');
      cell.className = 'corr-cell';
      cell.style.background = colorFor(v);
      cell.textContent = (v ?? 0).toFixed(2);
      cell.title = `${shortNames[rowKey] || rowKey} ↔ ${shortNames[keys[j]] || keys[j]}: ${v == null ? '—' : v.toFixed(2)}`;
      grid.appendChild(cell);
    });
  });

  container.appendChild(grid);
}

function renderIntradayHeatmap(data) {
  const container = document.getElementById('intraday-heatmap');
  if (!container) return;
  container.innerHTML = '';

  const { dates = [], hours = [], matrix = [], metric } = data || {};
  if (!dates.length) {
    container.innerHTML = '<div class="empty-state">No intraday data available</div>';
    return;
  }

  function lerp(a, b, t) { return a + (b - a) * t; }
  function hexToRgb(h) {
    const x = h.replace('#', '');
    return [parseInt(x.slice(0, 2), 16), parseInt(x.slice(2, 4), 16), parseInt(x.slice(4, 6), 16)];
  }

  // Stress and Body Battery are 0–100 scores with published Garmin bands.
  // For those we lock the colour scale to 0–100 and use 4 distinct stops
  // aligned to band centres, so a cell's colour directly tells you which
  // band it falls in (and the band key below the legend matches the grid).
  // Heart Rate and Steps have no published bands, so we keep the 3-stop
  // winsorised gradient (clipped to p2–p98 so outliers don't compress it).
  const BAND_PALETTES = {
    stress:       [tc('#3b3f4d'), tc('#34d399'), tc('#fbbf24'), tc('#f87171')],  // grey → green → amber → red
    body_battery: [tc('#ef4444'), tc('#fbbf24'), tc('#34d399'), tc('#22c55e')],  // red → amber → green → bright green
  };
  const GRADIENT_PALETTES = {
    heart_rate:   [tc('#1a1d27'), tc('#7c6af7'), tc('#f87171')],
    steps:        [tc('#1a1d27'), tc('#22d3ee'), tc('#34d399')],
  };

  const isBanded = metric in BAND_PALETTES;
  let stops, min, max;
  if (isBanded) {
    stops = BAND_PALETTES[metric];
    min = 0; max = 100;
  } else {
    stops = GRADIENT_PALETTES[metric] || GRADIENT_PALETTES.heart_rate;
    // Winsorised p2–p98 so a handful of outlier hours don't compress the
    // gradient. Cells outside the window saturate to the end-stop colour.
    const flat = matrix.flat().filter(v => v != null && isFinite(v)).sort((a, b) => a - b);
    if (flat.length < 5) {
      min = flat[0] ?? 0;
      max = flat[flat.length - 1] ?? 100;
    } else {
      const q = (p) => flat[Math.min(flat.length - 1, Math.max(0, Math.floor(flat.length * p)))];
      min = q(0.02);
      max = q(0.98);
    }
    if (min === max) { min = 0; max = (max || 0) + 1; }
  }

  const stopRgb = stops.map(hexToRgb);
  function colorFor(v) {
    if (v == null) return tc('#0f1117');
    const raw = (v - min) / (max - min);
    const t = Math.max(0, Math.min(1, raw));
    // n stops divide [0,1] into n-1 equal-width intervals; find which interval
    // we land in and lerp between the bounding stops.
    const n = stopRgb.length;
    const scaled = t * (n - 1);
    const idx = Math.min(n - 2, Math.floor(scaled));
    const localT = scaled - idx;
    const a = stopRgb[idx], b = stopRgb[idx + 1];
    const c = a.map((x, i) => lerp(x, b[i], localT));
    return `rgb(${c.map(Math.round).join(',')})`;
  }

  const grid = document.createElement('div');
  grid.className = 'heatmap-grid';
  grid.style.gridTemplateColumns = `60px repeat(24, 1fr)`;

  // Header
  grid.appendChild(document.createElement('div'));
  hours.forEach(h => {
    const el = document.createElement('div');
    el.className = 'heatmap-hour-label';
    el.textContent = h % 3 === 0 ? `${h}h` : '';
    grid.appendChild(el);
  });

  dates.forEach((d, i) => {
    const lbl = document.createElement('div');
    lbl.className = 'heatmap-date-label';
    lbl.textContent = d.slice(5);
    grid.appendChild(lbl);
    matrix[i].forEach((v, h) => {
      const cell = document.createElement('div');
      cell.className = 'heatmap-cell';
      cell.style.background = colorFor(v);
      cell.title = `${d} ${h.toString().padStart(2, '0')}:00 — ${v == null ? '—' : v}`;
      grid.appendChild(cell);
    });
  });

  container.appendChild(grid);

  const legend = document.getElementById('intraday-heatmap-legend');
  if (legend) {
    // For banded metrics, swatch colours come from the cell palette so the
    // legend and the grid use literally the same colours.
    const bandSets = {
      stress: [
        { label: 'Rest',   range: '0–25',   color: stops[0] },
        { label: 'Low',    range: '26–50',  color: stops[1] },
        { label: 'Medium', range: '51–75',  color: stops[2] },
        { label: 'High',   range: '76–100', color: stops[3] },
      ],
      body_battery: [
        { label: 'Low',       range: '0–25',   color: stops[0] },
        { label: 'Medium',    range: '26–50',  color: stops[1] },
        { label: 'High',      range: '51–75',  color: stops[2] },
        { label: 'Very High', range: '76–100', color: stops[3] },
      ],
    };
    const bands = bandSets[metric];
    const bandsMarkup = bands
      ? `<div class="heatmap-bands">${bands.map(b => `
          <span class="heatmap-band">
            <span class="heatmap-band-swatch" style="background:${b.color}"></span>
            <span class="heatmap-band-text"><strong>${b.label}</strong> ${b.range}</span>
          </span>`).join('')}
          <span class="heatmap-band-note">Garmin reference bands · cell colour matches band</span>
        </div>`
      : '';
    const gradientCss = `linear-gradient(to right, ${stops.join(', ')})`;
    const scaleNote = isBanded ? ' (Garmin 0–100)' : ' (p2–p98)';
    legend.innerHTML = `
      <div class="heatmap-scale">
        <span>${metric}${scaleNote}: <strong>${min.toFixed(0)}</strong></span>
        <span class="heatmap-gradient" style="background: ${gradientCss}"></span>
        <span><strong>${max.toFixed(0)}</strong></span>
      </div>
      ${bandsMarkup}
    `;
  }
}

// Toggle handlers for new charts
document.querySelectorAll('.heatmap-toggle').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.heatmap-toggle').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    activeHeatmapMetric = btn.dataset.metric;
    loadIntradayHeatmap(activeHeatmapMetric);
  });
});

document.querySelectorAll('.behavior-toggle').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.behavior-toggle').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    activeBehaviorMetric = btn.dataset.metric;
    if (vizData) renderBehaviorImpact(vizData.behavior_impact, activeBehaviorMetric);
  });
});

// Chart metric toggles
document.querySelectorAll('.chart-toggle').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.chart-toggle').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    activeMetric = btn.dataset.metric;
    if (dashboardData) renderChart(dashboardData.summaries, activeMetric);
  });
});

// ---- Date range controls ----
const dateStartInput = document.getElementById('date-start');
const dateEndInput = document.getElementById('date-end');

function setActivePreset(days) {
  document.querySelectorAll('.preset-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.days === String(days));
  });
}

// Local calendar date, not UTC: during BST, toISOString() in the hour after
// local midnight still says yesterday — the backend deliberately keys days
// on local dates (see _resolve_range), so the toolbar must agree.
function localDateStr(d) {
  const tz = d.getTimezoneOffset() * 60000;
  return new Date(d - tz).toISOString().slice(0, 10);
}

function applyPreset(days) {
  activePresetDays = days;
  [selectedStart, selectedEnd] = presetRange(days);
  dateStartInput.value = selectedStart;
  dateEndInput.value = selectedEnd;
  setActivePreset(days);
  loadDashboard();
}

document.querySelectorAll('.preset-btn').forEach(btn => {
  btn.addEventListener('click', () => applyPreset(Number(btn.dataset.days)));
});

document.getElementById('date-apply-btn').addEventListener('click', () => {
  const s = dateStartInput.value;
  const e = dateEndInput.value;
  if (!s || !e) return;
  if (s > e) { alert('Start date must be before end date.'); return; }
  selectedStart = s;
  selectedEnd = e;
  activePresetDays = null;
  document.querySelectorAll('.preset-btn').forEach(b => b.classList.remove('active'));
  loadDashboard();
});

// Initialise date inputs with default 30d range
(function initDateInputs() {
  const [start, end] = presetRange(activePresetDays);
  dateStartInput.value = start;
  dateEndInput.value = end;
  dateStartInput.max = end;
  dateEndInput.max = end;
})();

// Note: the initial loadDashboard() + 5-min refresh interval are registered
// once near the top of this file (after the chart-toggle setup). They were
// previously duplicated here, which fired the entire dashboard fan-out
// (dashboard, lifestyle, visualizations, environment, …) twice on every load
// and every refresh. Do not re-add a second registration here.

// ---- AI Scan ----
const scanDateStart = document.getElementById('scan-date-start');
const scanDateEnd = document.getElementById('scan-date-end');
const scanDateClear = document.getElementById('scan-date-clear');

if (scanDateClear) {
  scanDateClear.addEventListener('click', () => {
    scanDateStart.value = '';
    scanDateEnd.value = '';
  });
}

document.querySelectorAll('.scan-btn').forEach(btn => {
  btn.addEventListener('click', async () => {
    const focus = btn.dataset.focus;
    const output = document.getElementById('scan-output');
    document.querySelectorAll('.scan-btn').forEach(b => b.disabled = true);
    output.classList.remove('hidden');

    const startVal = scanDateStart?.value || null;
    const endVal = scanDateEnd?.value || null;

    if (startVal && endVal && startVal > endVal) {
      output.innerHTML = `<span style="color:var(--red)">Start date must be before end date.</span>`;
      document.querySelectorAll('.scan-btn').forEach(b => b.disabled = false);
      return;
    }

    const dateNote = startVal && endVal ? ` <em style="color:var(--muted);font-size:0.85em">(${startVal} → ${endVal})</em>` : '';
    output.innerHTML = `<em>Running scan, please wait...${dateNote}</em>`;

    const body = { focus, user: activeUser };
    if (startVal) body.start_date = startVal;
    if (endVal) body.end_date = endVal;

    try {
      const res = await fetch('/api/scan', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      const report = data.report || '(no report)';
      output.innerHTML = renderMarkdown(report)
        + `<div class="scan-continue-row">
             <button class="scan-continue-btn" data-focus="${focus}">💬 Continue in chat</button>
             <span class="scan-continue-hint">Reply to the follow-up questions with the agent</span>
           </div>`;
      output.querySelector('.scan-continue-btn')?.addEventListener('click', () => {
        continueScanInChat(focus, report);
      });
    } catch (e) {
      output.innerHTML = `<span style="color:var(--red)">Error: ${e.message}</span>`;
    } finally {
      document.querySelectorAll('.scan-btn').forEach(b => b.disabled = false);
    }
  });
});

// Holds the most recent scan report so the next chat message can seed the
// agent with it. Cleared after the first follow-up send.
let _pendingScanContext = null;

function continueScanInChat(focus, report) {
  _pendingScanContext = { focus, report };
  // Open the chat drawer
  openChatDrawer();
  // Drop a visible assistant bubble showing the scan's questions section,
  // so the user knows what they're replying to.
  const questionsMatch = report.match(/(Three quick questions[\s\S]*)$/i)
    || report.match(/(Follow[- ]up[\s\S]*)$/i);
  const tail = questionsMatch ? questionsMatch[1] : report;
  addMessage(
    'assistant',
    `<strong>Health Agent</strong><div class="md-content">${renderMarkdown(
      `_Continuing from your **${focus}** scan._\n\n${tail}`,
    )}</div>`,
  );
  chatInput.focus();
  chatInput.placeholder = 'Reply to the agent...';
}

// ---- Chat ----
const chatMessages = document.getElementById('chat-messages');
const chatInput = document.getElementById('chat-input');
const sendBtn = document.getElementById('send-btn');
const resetBtn = document.getElementById('reset-btn');
const historyBtn = document.getElementById('history-btn');
const copyPromptBtn = document.getElementById('copy-prompt-btn');

// ---- Portable-prompt copy helpers ----
function showCopyToast(text, isError = false) {
  let toast = document.getElementById('copy-toast');
  if (!toast) {
    toast = document.createElement('div');
    toast.id = 'copy-toast';
    toast.className = 'copy-toast';
    document.body.appendChild(toast);
  }
  toast.textContent = text;
  toast.classList.toggle('error', isError);
  toast.classList.add('show');
  clearTimeout(toast._hideTimer);
  toast._hideTimer = setTimeout(() => toast.classList.remove('show'), 3500);
}

async function copyToClipboard(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (_) { /* fall through to legacy path */ }
  // Fallback for http:// or older browsers
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
  document.body.removeChild(ta);
  return ok;
}

async function generateAndCopyPrompt(body, label = 'prompt') {
  try {
    const res = await fetch('/api/prompt/generate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try { const j = await res.json(); detail = j.detail || detail; } catch (_) {}
      throw new Error(detail);
    }
    const data = await res.json();
    const ok = await copyToClipboard(data.prompt || '');
    if (ok) {
      const kb = Math.round((data.chars || 0) / 1024);
      const sizeNote = kb > 40
        ? ' Large prompt — if the AI says data is missing, use ⬇ to download and upload as a file instead.'
        : '';
      showCopyToast(`✓ ${label} copied (${kb} KB, ~${(data.approx_tokens || 0).toLocaleString()} tokens). Contains your personal health data — paste only into an LLM you trust.${sizeNote}`);
    } else {
      showCopyToast('Copy failed — use ⬇ to download the prompt as a file instead.', true);
    }
  } catch (e) {
    showCopyToast(`Error: ${e.message}`, true);
  }
}

async function generateAndDownloadPrompt(body, label = 'prompt') {
  try {
    const res = await fetch('/api/prompt/generate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      let detail = `HTTP ${res.status}`;
      try { const j = await res.json(); detail = j.detail || detail; } catch (_) {}
      throw new Error(detail);
    }
    const data = await res.json();
    const text = data.prompt || '';
    const blob = new Blob([text], { type: 'text/plain' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `garmin-prompt-${new Date().toISOString().slice(0, 10)}.txt`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    const kb = Math.round((data.chars || 0) / 1024);
    showCopyToast(`✓ ${label} downloaded (${kb} KB). Upload the file to Claude.ai or ChatGPT via their file-attach button.`);
  } catch (e) {
    showCopyToast(`Error: ${e.message}`, true);
  }
}

const downloadPromptBtn = document.getElementById('download-prompt-btn');

if (copyPromptBtn) {
  copyPromptBtn.addEventListener('click', async () => {
    const text = chatInput.value.trim();
    if (!text) {
      showCopyToast('Type a question first, then click 📋.', true);
      return;
    }
    copyPromptBtn.disabled = true;
    try {
      await generateAndCopyPrompt(
        { user: activeUser, message: text },
        'Chat prompt',
      );
    } finally {
      copyPromptBtn.disabled = false;
    }
  });
}

if (downloadPromptBtn) {
  downloadPromptBtn.addEventListener('click', async () => {
    const text = chatInput.value.trim();
    if (!text) {
      showCopyToast('Type a question first, then click ⬇.', true);
      return;
    }
    downloadPromptBtn.disabled = true;
    try {
      await generateAndDownloadPrompt(
        { user: activeUser, message: text },
        'Chat prompt',
      );
    } finally {
      downloadPromptBtn.disabled = false;
    }
  });
}

document.querySelectorAll('.copy-prompt-btn').forEach(btn => {
  btn.addEventListener('click', async () => {
    const focus = btn.dataset.focus;
    if (!focus) return;
    const startVal = scanDateStart?.value || null;
    const endVal = scanDateEnd?.value || null;
    if (startVal && endVal && startVal > endVal) {
      showCopyToast('Start date must be before end date.', true);
      return;
    }
    const body = { user: activeUser, focus };
    if (startVal) body.start_date = startVal;
    if (endVal) body.end_date = endVal;
    btn.disabled = true;
    try {
      await generateAndCopyPrompt(body, `${focus[0].toUpperCase()}${focus.slice(1)} scan prompt`);
    } finally {
      btn.disabled = false;
    }
  });
});

document.querySelectorAll('.download-prompt-btn').forEach(btn => {
  btn.addEventListener('click', async () => {
    const focus = btn.dataset.focus;
    if (!focus) return;
    const startVal = scanDateStart?.value || null;
    const endVal = scanDateEnd?.value || null;
    if (startVal && endVal && startVal > endVal) {
      showCopyToast('Start date must be before end date.', true);
      return;
    }
    const body = { user: activeUser, focus };
    if (startVal) body.start_date = startVal;
    if (endVal) body.end_date = endVal;
    btn.disabled = true;
    try {
      await generateAndDownloadPrompt(body, `${focus[0].toUpperCase()}${focus.slice(1)} scan prompt`);
    } finally {
      btn.disabled = false;
    }
  });
});

// Welcome-message collapse toggle (persisted)
const WELCOME_KEY = 'garmin-chat-welcome-collapsed';
const welcomeEl = document.getElementById('chat-welcome');
const welcomeToggle = document.getElementById('chat-welcome-toggle');
function applyWelcomeState() {
  if (!welcomeEl) return;
  const collapsed = localStorage.getItem(WELCOME_KEY) === '1';
  welcomeEl.classList.toggle('collapsed', collapsed);
  if (welcomeToggle) welcomeToggle.textContent = collapsed ? '+' : '−';
}
if (welcomeToggle) {
  welcomeToggle.addEventListener('click', (e) => {
    e.stopPropagation();
    const nowCollapsed = !welcomeEl.classList.contains('collapsed');
    localStorage.setItem(WELCOME_KEY, nowCollapsed ? '1' : '0');
    applyWelcomeState();
  });
}
if (welcomeEl) {
  welcomeEl.addEventListener('click', () => {
    if (welcomeEl.classList.contains('collapsed')) {
      localStorage.setItem(WELCOME_KEY, '0');
      applyWelcomeState();
    }
  });
}
applyWelcomeState();

// Per-browser session id, persisted in localStorage
const SESSION_KEY = 'garmin-chat-session';
let sessionId = localStorage.getItem(SESSION_KEY) || null;

// Auto-resize textarea
chatInput.addEventListener('input', () => {
  chatInput.style.height = 'auto';
  chatInput.style.height = Math.min(chatInput.scrollHeight, 150) + 'px';
});

// Send on Enter (Shift+Enter = newline)
chatInput.addEventListener('keydown', e => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
});

sendBtn.addEventListener('click', sendMessage);

// Suggested questions — fill the composer and send immediately.
document.querySelectorAll('.chat-chip').forEach(chip => {
  chip.addEventListener('click', () => {
    const prompt = chip.dataset.prompt;
    if (!prompt || sendBtn.disabled) return;
    openChatDrawer();
    chatInput.value = prompt;
    chatInput.dispatchEvent(new Event('input'));
    sendMessage();
  });
});

resetBtn.addEventListener('click', async () => {
  if (sessionId) {
    await fetch('/api/chat/reset', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId }),
    });
  }
  chatMessages.innerHTML = `
    <div class="message assistant">
      <div class="message-bubble">
        <strong>Health Agent</strong>
        <p>Conversation cleared. What would you like to know about your health data?</p>
      </div>
    </div>`;
});

historyBtn?.addEventListener('click', async () => {
  try {
    const res = await fetch(withUser('/api/chat/history?limit=12'));
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const items = data.items || [];
    if (!items.length) {
      addMessage('assistant', '<strong>Health Agent</strong><p>No saved chat memory yet for this user.</p>');
      return;
    }
    const html = items.map(i => {
      const tags = (i.tags || []).length ? ` <span style="color:var(--muted)">[${(i.tags || []).join(', ')}]</span>` : '';
      const u = escapeHtml((i.user_text || '').slice(0, 180));
      const a = escapeHtml((i.assistant_text || '').slice(0, 220));
      return `<div style="margin-bottom:10px"><div><strong>${i.created_at}</strong>${tags}</div><div style="margin-top:3px">You: ${u}</div><div style="margin-top:2px;color:var(--muted)">Agent: ${a || '—'}</div></div>`;
    }).join('');
    addMessage('assistant', `<strong>Recent Chat Memory</strong><div>${html}</div>`);
  } catch (e) {
    addMessage('assistant', `<strong>Health Agent</strong><p style="color:var(--red)">Failed to load history: ${escapeHtml(e.message)}</p>`);
  }
});

function scrollToBottom() {
  chatMessages.scrollTop = chatMessages.scrollHeight;
}

function addMessage(role, html, extraClass = '') {
  const div = document.createElement('div');
  div.className = `message ${role} ${extraClass}`.trim();
  div.innerHTML = `<div class="message-bubble">${html}</div>`;
  chatMessages.appendChild(div);
  scrollToBottom();
  return div;
}

function addTypingIndicator() {
  if (document.getElementById('typing-indicator')) return;
  const div = document.createElement('div');
  div.className = 'message assistant';
  div.id = 'typing-indicator';
  div.innerHTML = `<div class="message-bubble"><div class="typing-indicator"><span></span><span></span><span></span></div></div>`;
  chatMessages.appendChild(div);
  scrollToBottom();
}

function removeTypingIndicator() {
  document.getElementById('typing-indicator')?.remove();
}

async function sendMessage() {
  const text = chatInput.value.trim();
  if (!text) return;

  chatInput.value = '';
  chatInput.style.height = 'auto';
  sendBtn.disabled = true;
  chatInput.disabled = true;
  document.querySelectorAll('.chat-chip').forEach(c => { c.disabled = true; });

  addMessage('user', escapeHtml(text).replace(/\n/g, '<br>'));
  addTypingIndicator();

  // If the user just clicked "Continue in chat" from a scan, prepend the
  // full scan report once so the agent has it as conversation context.
  let outgoingText = text;
  if (_pendingScanContext) {
    outgoingText =
      `Context — I just ran a "${_pendingScanContext.focus}" scan and the agent produced this report:\n\n` +
      `<<<SCAN_REPORT>>>\n${_pendingScanContext.report}\n<<<END_SCAN_REPORT>>>\n\n` +
      `My reply: ${text}`;
    _pendingScanContext = null;
    chatInput.placeholder = 'Ask about your health data...';
  }

  let assistantDiv = null;
  let assistantContent = '';

  function ensureAssistantBubble() {
    if (!assistantDiv) {
      removeTypingIndicator();
      assistantDiv = addMessage('assistant', `<strong>Health Agent</strong><div class="md-content"></div>`);
    }
    return assistantDiv.querySelector('.md-content');
  }

  try {
    const res = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: outgoingText, session_id: sessionId, user: activeUser }),
    });

    if (!res.ok) {
      // 409 = another tab is mid-reply in this conversation; show the
      // server's explanation rather than a bare status code.
      let detail = `HTTP ${res.status}`;
      try { const j = await res.json(); if (j && j.detail) detail = j.detail; } catch (_) {}
      if (res.status === 409 && document.documentElement.lang === 'zh-CN') {
        detail = '此对话仍在生成回复，请等待完成（或开始新对话）。';
      }
      throw new Error(detail);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    outer: while (true) {
      const { value, done } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop(); // keep incomplete line

      for (const line of lines) {
        if (!line.startsWith('data: ')) continue;
        const raw = line.slice(6).trim();
        if (raw === '[DONE]') break outer;

        let evt;
        try { evt = JSON.parse(raw); } catch { continue; }

        switch (evt.type) {
          case 'session':
            // Server assigned (or confirmed) our session id
            sessionId = evt.session_id;
            localStorage.setItem(SESSION_KEY, sessionId);
            break;
          case 'tool':
            // Tool dispatch — show a status message before the next round
            const names = (evt.names || []).join(', ');
            addMessage('assistant', `<em>Querying: ${escapeHtml(names)}…</em>`, 'tool-status');
            // Reset the assistant bubble so the next round starts a new bubble
            assistantDiv = null;
            assistantContent = '';
            addTypingIndicator();
            break;
          case 'text':
            assistantContent += evt.text || '';
            ensureAssistantBubble().innerHTML = renderMarkdown(assistantContent);
            scrollToBottom();
            break;
          case 'error':
            removeTypingIndicator();
            addMessage('assistant', `<strong>Health Agent</strong><p style="color:var(--red)">Error: ${escapeHtml(evt.error)}</p>`);
            break outer;
        }
      }
    }
  } catch (e) {
    removeTypingIndicator();
    addMessage('assistant', `<strong>Health Agent</strong><p style="color:var(--red)">Connection error: ${escapeHtml(e.message)}</p>`);
  } finally {
    removeTypingIndicator();
    sendBtn.disabled = false;
    chatInput.disabled = false;
    document.querySelectorAll('.chat-chip').forEach(c => { c.disabled = false; });
    chatInput.focus();
  }
}

function escapeHtml(str) {
  return str
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

/* =========================================================
   Lifestyle visualizations (19 charts)
   ========================================================= */

let lifestyleData = null;
let activeDoseBehavior = null;

async function loadLifestyle(start, end) {
  const epoch = loadEpoch;
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const res = await fetch(`/api/lifestyle?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    lifestyleData = data;
    safeRender('illnessRadar',    () => renderIllnessRadar(lifestyleData.illness_radar));
    safeRender('researchScorecard', () => renderResearchScorecard(lifestyleData.research_scorecard));
    safeRender('recoveryDebt',    () => renderRecoveryDebt(lifestyleData.recovery_debt));
    safeRender('inflammation',    () => renderInflammation(lifestyleData.inflammation_index));
    safeRender('sri',             () => renderSRI(lifestyleData.sleep_regularity));
    safeRender('socialJetLag',    () => renderSocialJetLag(lifestyleData.social_jet_lag));
    safeRender('resilience',      () => renderResilience(lifestyleData.stress_resilience));
    safeRender('bbDecay',         () => renderBBDecay(lifestyleData.body_battery_decay));
    safeRender('recoveryCost',    () => renderRecoveryCost(lifestyleData.recovery_cost));
    safeRender('doseControls',    () => renderDoseControls(lifestyleData.dose_response));
    safeRender('caffeineCutoff',  () => renderCaffeineCutoff(lifestyleData.caffeine_cutoff));
    safeRender('habitHalfLife',   () => renderHabitHalfLife(lifestyleData.habit_half_life));
    safeRender('streakCalendar',  () => renderStreakCalendar(lifestyleData.streak_calendar));
    safeRender('cooccurrence',    () => renderCooccurrence(lifestyleData.cooccurrence));
    safeRender('stressTriggers',  () => renderStressTriggers(lifestyleData.stress_triggers));
    safeRender('stepCDF',         () => renderStepCDF(lifestyleData.step_distribution));
    safeRender('whoTarget',       () => renderWhoTarget(lifestyleData.who_target));
    safeRender('stressFp',        () => renderStressFingerprint(lifestyleData.stress_hour_fingerprint));
    safeRender('fitnessAge',      () => renderFitnessAge(lifestyleData.fitness_age_delta));
    safeRender('cycleHrv',        () => renderCycleHrv(lifestyleData.cycle_hrv));
    safeRender('cycleYearly',     () => renderCycleYearly(lifestyleData.cycle_yearly));
  } catch (e) {
    console.error('Lifestyle load failed:', e);
  }
}

function renderResearchScorecard(payload) {
  const el = document.getElementById('research-scorecard');
  if (!el) return;
  const tiles = payload?.tiles || [];
  if (!tiles.length) {
    el.innerHTML = '<div class="empty-state">Not enough data for scorecard yet.</div>';
    return;
  }
  el.innerHTML = tiles.map(t => `
    <div class="research-tile ${t.state || 'warn'}">
      <div class="research-name">${escapeHtml(t.name)}</div>
      <div class="research-value">${escapeHtml(t.value)}</div>
      <div class="research-note">${escapeHtml(t.note)}</div>
    </div>
  `).join('');
}

let menstrualChart = null;
async function loadMenstrual(start, end) {
  const epoch = loadEpoch;
  const section = document.getElementById('menstrual-section');
  if (!section) return;
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const res = await fetch(`/api/menstrual?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    if (!data.tracked || !data.entries?.length) {
      section.style.display = 'none';
      return;
    }
    section.style.display = '';
    renderMenstrual(data.entries);
  } catch (e) {
    console.error('Menstrual load failed:', e);
    section.style.display = 'none';
  }
}

function renderMenstrual(entries) {
  const latest = entries[entries.length - 1];
  const summary = document.getElementById('menstrual-summary');
  if (summary) {
    const phase = latest.current_cycle_phase || '—';
    const day = latest.current_day_of_cycle != null ? `Day ${latest.current_day_of_cycle}` : '';
    const len = latest.cycle_length || latest.predicted_cycle_length;
    const lenTxt = len ? ` of ~${len}` : '';
    const flow = latest.menstrual_flow && latest.menstrual_flow !== 'NONE' ? ` · Flow: ${latest.menstrual_flow}` : '';
    summary.innerHTML = `<div class="alert"><strong>${phase}</strong> · ${day}${lenTxt}${flow}</div>`;
  }
  const ctx = document.getElementById('menstrual-chart');
  if (!ctx) return;
  if (menstrualChart) menstrualChart.destroy();
  const labels = entries.map(e => e.date?.slice(5) ?? '');
  const dayOfCycle = entries.map(e => e.current_day_of_cycle);
  const flowMap = { NONE: 0, SPOTTING: 1, LIGHT: 2, MEDIUM: 3, HEAVY: 4 };
  const flow = entries.map(e => flowMap[(e.menstrual_flow || 'NONE').toUpperCase()] ?? 0);
  menstrualChart = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        { label: 'Day of cycle', data: dayOfCycle, borderColor: tc('#a855f7'), backgroundColor: tc('rgba(168,85,247,0.15)'), tension: 0.25, yAxisID: 'y' },
        { label: 'Flow intensity', data: flow, borderColor: tc('#ef4444'), backgroundColor: tc('rgba(239,68,68,0.3)'), type: 'bar', yAxisID: 'y1' },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      scales: {
        y: { title: { display: true, text: 'Day of cycle' } },
        y1: { position: 'right', min: 0, max: 4, title: { display: true, text: 'Flow (0–4)' }, grid: { drawOnChartArea: false } },
      },
    },
  });
}

// ---- Activity GPS map (Leaflet) ----
let activityMap = null;
let activityTrackLayer = null;
let activityList = [];
let activityTrackPoints = [];  // cached for re-rendering when color mode changes
let activityColorMode = 'plain';

// Map a normalized value [0..1] to a brightness-graded HSL color.
// Higher value -> brighter (higher lightness, same hue). Returns a CSS color.
function gradientColor(t, hue) {
  const clamped = Math.max(0, Math.min(1, t));
  const lightness = 25 + clamped * 50;  // 25% (dark) -> 75% (bright)
  const saturation = 85;
  return `hsl(${hue}, ${saturation}%, ${lightness}%)`;
}

// Traffic-light gradient: low=green (120°), mid=amber (45°), high=red (0°).
// Hue ramps linearly within each half so the amber sits exactly at t=0.5.
function trafficLightColor(t) {
  const clamped = Math.max(0, Math.min(1, t));
  const hue = clamped < 0.5
    ? 120 - (120 - 45) * (clamped / 0.5)    // green 120 -> amber 45
    : 45 - 45 * ((clamped - 0.5) / 0.5);    // amber 45 -> red 0
  return `hsl(${hue}, 80%, 48%)`;
}

function gradientCssBar(generator) {
  const stops = [];
  for (let i = 0; i <= 10; i++) stops.push(generator(i / 10));
  return `linear-gradient(90deg, ${stops.join(', ')})`;
}

async function loadActivityMap(start, end) {
  const epoch = loadEpoch;
  const section = document.getElementById('activity-map-section');
  const picker = document.getElementById('activity-map-picker');
  if (!section || !picker) return;
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const res = await fetch(`/api/activities/gps?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    activityList = (data.activities || []).slice().reverse(); // newest first
    if (!activityList.length) {
      section.style.display = 'none';
      return;
    }
    section.style.display = '';
    picker.innerHTML = activityList.map(a => {
      const d = (a.distance || 0) / 1000;
      const date = (a.time || '').slice(0, 16).replace('T', ' ');
      return `<option value="${a.activity_id}">${date} · ${a.activity_name || a.activity_type || 'activity'} · ${d.toFixed(2)} km</option>`;
    }).join('');
    if (!picker.dataset.bound) {
      picker.addEventListener('change', () => showActivityTrack(picker.value));
      picker.dataset.bound = '1';
    }
    const modeSel = document.getElementById('activity-map-color-mode');
    if (modeSel && !modeSel.dataset.bound) {
      modeSel.addEventListener('change', () => {
        activityColorMode = modeSel.value;
        renderActivityTrack();
      });
      modeSel.dataset.bound = '1';
    }
    const exportBtn = document.getElementById('activity-export-btn');
    if (exportBtn && !exportBtn.dataset.bound) {
      exportBtn.addEventListener('click', async () => {
        const id = picker.value;
        if (!id) return;
        const params = new URLSearchParams();
        addUserParam(params);
        try {
          exportBtn.textContent = 'Copying…';
          const res = await fetch(`/api/activities/${id}/export?${params.toString()}`);
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const data = await res.json();
          const ok = await copyToClipboard(data.text);
          exportBtn.textContent = ok ? 'Copied!' : 'Copy failed';
          setTimeout(() => { exportBtn.textContent = 'Copy stats'; }, 2000);
        } catch (e) {
          console.error('Activity export failed:', e);
          exportBtn.textContent = 'Copy stats';
        }
      });
      exportBtn.dataset.bound = '1';
    }
    showActivityTrack(picker.value);
  } catch (e) {
    console.error('Activity map load failed:', e);
    section.style.display = 'none';
  }
}

function ensureMap() {
  if (activityMap) return activityMap;
  const el = document.getElementById('activity-map');
  if (!el || typeof L === 'undefined') return null;
  activityMap = L.map(el).setView([51.5, -0.1], 12);
  L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '© OpenStreetMap',
  }).addTo(activityMap);
  return activityMap;
}

async function showActivityTrack(activityId) {
  if (!activityId) return;
  const map = ensureMap();
  if (!map) return;
  const exportBtn = document.getElementById('activity-export-btn');
  try {
    const params = new URLSearchParams();
    addUserParam(params);
    const res = await fetch(`/api/activities/${activityId}/track?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    activityTrackPoints = (data.points || []).filter(p => p.latitude != null && p.longitude != null);
    activityTrackPoints.activityId = activityId;
    if (exportBtn) exportBtn.style.display = '';
    renderActivityTrack();
  } catch (e) {
    console.error('Activity track load failed:', e);
    if (exportBtn) exportBtn.style.display = 'none';
  }
}

function clearActivityTrackLayer(map) {
  if (Array.isArray(activityTrackLayer)) {
    activityTrackLayer.forEach(l => map.removeLayer(l));
  } else if (activityTrackLayer) {
    map.removeLayer(activityTrackLayer);
  }
  activityTrackLayer = null;
}

function renderActivityTrack() {
  const map = ensureMap();
  if (!map) return;
  clearActivityTrackLayer(map);
  const meta = document.getElementById('activity-map-meta');
  const legend = document.getElementById('activity-map-legend');
  const points = activityTrackPoints;
  if (!points || !points.length) {
    if (meta) meta.textContent = 'No GPS points for this activity';
    if (legend) legend.style.display = 'none';
    return;
  }

  const mode = activityColorMode;
  // Mode -> (point accessor, colour generator t->css, units, label)
  const modeConfig = {
    hr:        { val: p => p.heart_rate, colorFn: trafficLightColor,             unit: ' bpm', label: 'Heart rate' },
    elevation: { val: p => p.altitude,   colorFn: t => gradientColor(t, 140),    unit: ' m',   label: 'Elevation' },
  };
  const cfg = modeConfig[mode];

  if (!cfg) {
    // Plain — single thick polyline
    const latlngs = points.map(p => [p.latitude, p.longitude]);
    activityTrackLayer = L.polyline(latlngs, { color: tc('#ea580c'), weight: 6, opacity: 0.95 }).addTo(map);
    map.fitBounds(activityTrackLayer.getBounds(), { padding: [20, 20] });
    if (legend) legend.style.display = 'none';
  } else {
    const vals = points.map(cfg.val).filter(v => typeof v === 'number' && Number.isFinite(v));
    if (!vals.length) {
      // Fall back to plain line if metric missing
      const latlngs = points.map(p => [p.latitude, p.longitude]);
      activityTrackLayer = L.polyline(latlngs, { color: tc('#ea580c'), weight: 6, opacity: 0.95 }).addTo(map);
      map.fitBounds(activityTrackLayer.getBounds(), { padding: [20, 20] });
      if (legend) legend.style.display = 'none';
      if (meta) meta.textContent = `${points.length} GPS points · ${cfg.label} unavailable for this activity`;
      return;
    }
    const lo = Math.min(...vals);
    const hi = Math.max(...vals);
    const span = hi - lo || 1;
    // Draw one short polyline per segment, colored by the segment's start-point value.
    const segments = [];
    for (let i = 0; i < points.length - 1; i++) {
      const a = points[i], b = points[i + 1];
      const v = cfg.val(a);
      const t = (typeof v === 'number' && Number.isFinite(v)) ? (v - lo) / span : 0;
      const seg = L.polyline(
        [[a.latitude, a.longitude], [b.latitude, b.longitude]],
        { color: cfg.colorFn(t), weight: 6, opacity: 0.95 },
      ).addTo(map);
      segments.push(seg);
    }
    activityTrackLayer = segments;
    const bounds = L.latLngBounds(points.map(p => [p.latitude, p.longitude]));
    map.fitBounds(bounds, { padding: [20, 20] });

    if (legend) {
      legend.style.display = '';
      const fmt = mode === 'elevation' ? (v => Math.round(v)) : (v => Math.round(v));
      document.getElementById('activity-map-legend-min').textContent = `${fmt(lo)}${cfg.unit}`;
      document.getElementById('activity-map-legend-max').textContent = `${fmt(hi)}${cfg.unit}`;
      document.getElementById('activity-map-legend-bar').style.background = gradientCssBar(cfg.colorFn);
    }
  }

  const act = activityList.find(a => String(a.activity_id) === String(points.activityId || activityTrackPoints.activityId));
  if (meta && act) {
    const km = ((act.distance || 0) / 1000).toFixed(2);
    const hr = act.average_hr ? ` · ${Math.round(act.average_hr)} bpm avg` : '';
    meta.textContent = `${points.length} GPS points · ${km} km${hr}`;
  }
}

// 8. Illness radar
function renderIllnessRadar(data) {
  const series = data?.series || [];
  const labels = series.map(r => r.date.slice(5));
  destroyAux('illnessRadar');
  const ctx = document.getElementById('illness-radar-chart');
  if (!ctx) return;
  auxCharts.illnessRadar = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        { label: 'RHR z',         data: series.map(r => r.z_rhr),     borderColor: tc('#f87171'), backgroundColor: 'transparent', tension: 0.3, spanGaps: true },
        { label: 'HRV z (inv)',   data: series.map(r => r.z_hrv_inv), borderColor: tc('#fbbf24'), backgroundColor: 'transparent', tension: 0.3, spanGaps: true },
        { label: 'Respiration z', data: series.map(r => r.z_resp),    borderColor: tc('#7c6af7'), backgroundColor: 'transparent', tension: 0.3, spanGaps: true },
        { label: 'Composite',     data: series.map(r => r.composite), borderColor: tc('#e2e8f0'), backgroundColor: tc('rgba(226,232,240,0.08)'), tension: 0.3, spanGaps: true, fill: true },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: { x: commonScales().x, y: { ...commonScales('z-score').y, suggestedMin: -2, suggestedMax: 3 } },
      plugins: commonPlugins(),
    },
  });
  const alertEl = document.getElementById('illness-alerts');
  const alerts = data?.alerts || [];
  if (alertEl) {
    alertEl.innerHTML = alerts.length
      ? alerts.map(a => `<div class="alert"><strong>${escapeHtml(a.date)}</strong> · ${escapeHtml(a.note)} (composite z=${escapeHtml(String(a.composite))})</div>`).join('')
      : '<div class="alert ok">No illness signature in the current window.</div>';
  }
}

// 10. Recovery debt
function renderRecoveryDebt(rows) {
  const data = rows || [];
  const labels = data.map(r => r.date.slice(5));
  destroyAux('recoveryDebt');
  const ctx = document.getElementById('recovery-debt-chart');
  if (!ctx) return;
  auxCharts.recoveryDebt = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        { label: 'Cumulative debt', data: data.map(r => r.cumulative_debt), borderColor: tc('#f87171'), backgroundColor: tc('rgba(248,113,113,0.2)'), tension: 0.3, spanGaps: true, fill: true, yAxisID: 'y' },
        { label: 'Wake battery',    data: data.map(r => r.wake_battery),    borderColor: tc('#34d399'), backgroundColor: 'transparent', tension: 0.3, spanGaps: true, yAxisID: 'y1' },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: commonScales().x,
        y: { ...commonScales('debt').y, position: 'left' },
        y1: { ...commonScales('battery').y, position: 'right', min: 0, max: 100, grid: { drawOnChartArea: false } },
      },
      plugins: commonPlugins(),
    },
  });
}

// 9. Inflammation index
function renderInflammation(rows) {
  const data = rows || [];
  destroyAux('inflammation');
  const ctx = document.getElementById('inflammation-chart');
  if (!ctx) return;
  auxCharts.inflammation = new Chart(ctx, {
    type: 'line',
    data: {
      labels: data.map(r => r.date.slice(5)),
      datasets: [{
        label: 'Inflammation z-sum',
        data: data.map(r => r.index),
        borderColor: tc('#fb923c'),
        backgroundColor: tc('rgba(251,146,60,0.15)'),
        tension: 0.3, spanGaps: true, fill: true,
      }],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: { x: commonScales().x, y: commonScales('z-sum').y },
      plugins: commonPlugins({ legend: { display: false } }),
    },
  });
}

// 3. Sleep Regularity Index
function renderSRI(payload) {
  const series = payload?.series || [];
  destroyAux('sri');
  const ctx = document.getElementById('sri-chart');
  if (!ctx) return;
  auxCharts.sri = new Chart(ctx, {
    type: 'line',
    data: {
      labels: series.map(r => r.date.slice(5)),
      datasets: [{
        label: 'SRI',
        data: series.map(r => r.sri),
        borderColor: tc('#7c6af7'),
        backgroundColor: tc('rgba(124,106,247,0.15)'),
        tension: 0.3, spanGaps: true, fill: true,
      }],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: { x: commonScales().x, y: { ...commonScales('SRI').y, min: 0, max: 100 } },
      plugins: commonPlugins({ legend: { display: false } }),
    },
  });
  const cur = document.getElementById('sri-current');
  if (cur) {
    const v = payload?.current;
    cur.textContent = v == null ? 'No data' : `Current SRI: ${v.toFixed(1)} / 100`;
  }
}

// 4. Social jet lag
function renderSocialJetLag(d) {
  const el = document.getElementById('social-jetlag');
  if (!el) return;
  if (!d || d.weekday_midpoint_h == null || d.weekend_midpoint_h == null) {
    el.innerHTML = '<div class="empty-state">Not enough sleep records</div>';
    return;
  }
  const fmt = h => {
    const x = ((h % 24) + 24) % 24;
    const hh = Math.floor(x).toString().padStart(2, '0');
    const mm = Math.round((x % 1) * 60).toString().padStart(2, '0');
    return `${hh}:${mm}`;
  };
  el.innerHTML = `
    <div class="clock">
      <div class="clock-label">Weekday midpoint</div>
      <div class="clock-time">${fmt(d.weekday_midpoint_h)}</div>
      <div class="clock-sub">n=${d.weekday_n}</div>
    </div>
    <div class="clock">
      <div class="clock-label">Weekend midpoint</div>
      <div class="clock-time">${fmt(d.weekend_midpoint_h)}</div>
      <div class="clock-sub">n=${d.weekend_n}</div>
    </div>
    <div class="clock delta ${d.delta_h > 1 ? 'warn' : 'ok'}">
      <div class="clock-label">Δ Social jet lag</div>
      <div class="clock-time">${d.delta_h.toFixed(2)}h</div>
      <div class="clock-sub">${d.delta_h > 1 ? '⚠ &gt; 1h is metabolically significant' : 'Within healthy range'}</div>
    </div>
  `;
}

// 6. Stress resilience
function renderResilience(rows) {
  const data = rows || [];
  destroyAux('resilience');
  const ctx = document.getElementById('resilience-chart');
  if (!ctx) return;
  auxCharts.resilience = new Chart(ctx, {
    type: 'line',
    data: {
      labels: data.map(r => r.date.slice(5)),
      datasets: [{
        label: 'Resilience',
        data: data.map(r => r.resilience),
        borderColor: tc('#34d399'),
        backgroundColor: tc('rgba(52,211,153,0.15)'),
        tension: 0.3, spanGaps: true, fill: true,
      }],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: { x: commonScales().x, y: { ...commonScales('score').y, min: 0, max: 100 } },
      plugins: commonPlugins({ legend: { display: false } }),
    },
  });
}

// 7. Body battery decay slope
function renderBBDecay(rows) {
  const data = rows || [];
  destroyAux('bbDecay');
  const ctx = document.getElementById('bb-decay-chart');
  if (!ctx) return;
  auxCharts.bbDecay = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: data.map(r => r.date.slice(5)),
      datasets: [{
        label: 'Decay (pts/h)',
        data: data.map(r => r.decay_per_hour),
        backgroundColor: data.map(r => (r.decay_per_hour ?? 0) < -3 ? tc('#f87171') : tc('#7c6af7')),
      }],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: { x: commonScales().x, y: commonScales('points/hour').y },
      plugins: commonPlugins({ legend: { display: false } }),
    },
  });
}

// 5. Behavior recovery cost
function renderRecoveryCost(rows) {
  const data = rows || [];
  destroyAux('recoveryCost');
  const ctx = document.getElementById('recovery-cost-chart');
  if (!ctx) return;
  auxCharts.recoveryCost = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: data.map(r => r.behavior),
      datasets: [{
        label: 'Median days to baseline',
        data: data.map(r => r.median_recovery_days),
        backgroundColor: tc('#fbbf24'),
      }],
    },
    options: {
      indexAxis: 'y',
      responsive: true, maintainAspectRatio: false,
      scales: {
        x: { ...commonScales('days').x, ticks: { color: tc('#8892a4') } },
        y: { ticks: { color: tc('#8892a4') }, grid: { color: tc('#2e3350') } },
      },
      plugins: commonPlugins({
        tooltip: {
          backgroundColor: tc('#22263a'), borderColor: tc('#2e3350'), borderWidth: 1,
          titleColor: tc('#e2e8f0'), bodyColor: tc('#8892a4'),
          callbacks: {
            afterBody: items => {
              const r = data[items[0]?.dataIndex ?? 0];
              return r ? [`${r.n_events} events · max ${r.max_recovery_days}d`] : '';
            },
          },
        },
      }),
    },
  });
}

// 1. Behavior dose-response
// Each metric (sleep, HRV, deep sleep, RHR) lives on a wildly different scale,
// so we render small multiples — one mini-chart per metric — each showing the
// raw nights as faint points plus a bold mean-per-dose line on its own y-axis.
// That surfaces the actual dose→response relationship instead of piling four
// incompatible scales onto one 0–100 axis.
const DOSE_METRICS = [
  { key: 'sleepScore',     label: 'Sleep score', color: tc('#4f9cf9'), unit: '',     lowerBetter: false },
  { key: 'hrv',            label: 'HRV',         color: tc('#34d399'), unit: ' ms',  lowerBetter: false },
  { key: 'deepSleepHours', label: 'Deep sleep',  color: tc('#a78bfa'), unit: ' h',   lowerBetter: false },
  { key: 'rhr',            label: 'RHR',         color: tc('#f87171'), unit: ' bpm', lowerBetter: true },
];

function destroyDoseCharts() {
  Object.keys(auxCharts).filter(k => k.startsWith('dose_')).forEach(destroyAux);
}

function renderDoseControls(payload) {
  const behaviors = payload?.behaviors || [];
  const ctrl = document.getElementById('dose-controls');
  const container = document.getElementById('dose-container');
  if (!ctrl) return;
  if (!behaviors.length) {
    ctrl.innerHTML = '';
    destroyDoseCharts();
    if (container) container.innerHTML = '<div class="empty-state">Log a behavior with a numeric quantity (e.g. "Alcohol: 2") to populate dose-response.</div>';
    return;
  }
  if (!activeDoseBehavior || !behaviors.find(b => b.behavior === activeDoseBehavior)) {
    activeDoseBehavior = behaviors[0].behavior;
  }
  ctrl.innerHTML = behaviors.map(b =>
    `<button class="dose-toggle ${b.behavior === activeDoseBehavior ? 'active' : ''}" data-behavior="${escapeHtml(b.behavior)}">${escapeHtml(b.behavior)} (${b.n})</button>`
  ).join('');
  ctrl.querySelectorAll('.dose-toggle').forEach(btn => {
    btn.addEventListener('click', () => {
      activeDoseBehavior = btn.dataset.behavior;
      renderDoseControls(payload);
    });
  });
  renderDoseResponse(payload);
}

function renderDoseResponse(payload) {
  const behaviors = payload?.behaviors || [];
  const target = behaviors.find(b => b.behavior === activeDoseBehavior);
  const container = document.getElementById('dose-container');
  if (!target || !container) return;
  const points = target.points || [];
  destroyDoseCharts();
  container.innerHTML = '';

  // Binary behaviors (single logged quantity) can't show a dose curve.
  const doses = [...new Set(points.map(p => p.value).filter(v => v != null))].sort((a, b) => a - b);
  if (doses.length <= 1) {
    container.innerHTML = `<div class="empty-state">"${escapeHtml(activeDoseBehavior)}" is logged as a yes/no behavior (all ${points.length} entries share one value), so there's no dose to vary. Log it with a quantity — e.g. "Alcohol: 2" — to see a dose-response.</div>`;
    return;
  }

  // Mean + sample count per distinct dose, per metric.
  const mean = arr => arr.length ? arr.reduce((s, v) => s + v, 0) / arr.length : null;
  const byDose = new Map(doses.map(d => [d, points.filter(p => p.value === d)]));

  DOSE_METRICS.forEach(m => {
    const means = doses.map(d => {
      const vals = byDose.get(d).map(p => p[m.key]).filter(v => v != null);
      return { mean: mean(vals), n: vals.length };
    });
    const valid = means.filter(x => x.mean != null);
    if (valid.length < 2) return;  // need at least two doses with data to draw a curve

    // Direction summary: compare lowest vs highest dose with data.
    const firstM = valid[0].mean, lastM = valid[valid.length - 1].mean;
    const delta = lastM - firstM;
    let dir = '→ flat';
    if (Math.abs(delta) >= (m.key === 'deepSleepHours' ? 0.15 : 1)) {
      const up = delta > 0;
      const good = up !== m.lowerBetter;
      dir = `${up ? '↑' : '↓'} ${Math.abs(delta).toFixed(m.key === 'deepSleepHours' ? 1 : 0)}${m.unit} ${good ? '🟢' : '🔴'}`;
    }

    const cell = document.createElement('div');
    cell.className = 'dose-cell';
    cell.innerHTML = `<div class="dose-cell-head"><span style="color:${m.color}">${m.label}</span><span class="dose-dir">${dir}</span></div>`;
    const canvas = document.createElement('canvas');
    cell.appendChild(canvas);
    container.appendChild(cell);

    auxCharts[`dose_${m.key}`] = new Chart(canvas, {
      type: 'line',
      data: {
        labels: doses,
        datasets: [
          {
            type: 'scatter',
            label: 'Nights',
            data: points.map(p => ({ x: p.value, y: p[m.key] })),
            backgroundColor: m.color + '40',
            pointRadius: 3,
          },
          {
            type: 'line',
            label: 'Mean',
            data: doses.map((d, i) => ({ x: d, y: means[i].mean })),
            borderColor: m.color,
            backgroundColor: m.color,
            borderWidth: 2,
            tension: 0.2,
            spanGaps: true,
            pointRadius: doses.map((d, i) => 3 + Math.min(8, means[i].n)),
            pointHoverRadius: 8,
          },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        scales: {
          x: { ...commonScales(`${target.behavior}`).x, type: 'linear', ticks: { stepSize: 1, color: tc('#8892a4') } },
          y: commonScales(m.label + m.unit).y,
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            ...commonPlugins().tooltip,
            callbacks: {
              label: c => c.datasetIndex === 1
                ? `Mean: ${c.parsed.y == null ? '—' : c.parsed.y.toFixed(1)}${m.unit} (n=${means[doses.indexOf(c.parsed.x)].n})`
                : `${c.parsed.y == null ? '—' : c.parsed.y.toFixed(1)}${m.unit}`,
            },
          },
        },
      },
    });
  });

  if (!container.children.length) {
    container.innerHTML = '<div class="empty-state">Not enough paired nights to chart a dose-response for this behavior yet.</div>';
  }
}

// 2. Caffeine cutoff comparison
function renderCaffeineCutoff(payload) {
  const el = document.getElementById('caffeine-cutoff');
  if (!el) return;
  const groups = payload?.groups || [];
  if (!groups.length || groups.every(g => g.n === 0)) {
    el.innerHTML = '<div class="empty-state">Log "Caffeine" / "Late Caffeine" in Garmin Connect to populate</div>';
    return;
  }
  const fmtDelta = v => v == null ? '—' : `${v > 0 ? '+' : ''}${v}`;
  el.innerHTML = `
    <div class="caffeine-row caffeine-head">
      <div></div><div>n</div><div>Sleep</div><div>Δ vs none</div><div>Deep h</div><div>HRV</div><div>Wake-ups</div>
    </div>
    ${groups.map(g => `
      <div class="caffeine-row">
        <div class="caffeine-label">${escapeHtml(g.group)} <span class="pill ${g.sample_quality || 'low'}">${g.sample_quality || 'low'} n</span></div>
        <div>${g.n}</div>
        <div>${g.sleep_score ?? '—'}</div>
        <div>${fmtDelta(g.sleep_score_delta_vs_none)}</div>
        <div>${g.deep_sleep_h ?? '—'}</div>
        <div>${g.hrv ?? '—'}</div>
        <div>${g.awakenings ?? '—'}</div>
      </div>
    `).join('')}
    <div class="chart-sub" style="margin-top:8px;">Δ column compares each group to your no-caffeine nights in this date range.</div>
  `;
}

// 12. Habit half-life
function renderHabitHalfLife(rows) {
  const el = document.getElementById('habit-half-life');
  if (!el) return;
  if (!rows || !rows.length) {
    el.innerHTML = '<div class="empty-state">No habits logged in last 90 days</div>';
    return;
  }
  el.innerHTML = rows.map(r => {
    const stale = r.days_since > 7 ? 'stale' : (r.days_since > 3 ? 'warn' : 'fresh');
    return `
      <div class="habit-row">
        <div class="habit-name">${escapeHtml(r.behavior)}</div>
        <div class="habit-meta">${r.frequency_30d}× /30d</div>
        <div class="habit-days ${stale}">${r.days_since}d ago</div>
      </div>`;
  }).join('');
}

// 11. Streak calendar
function renderStreakCalendar(payload) {
  const el = document.getElementById('streak-calendar');
  if (!el) return;
  el.innerHTML = '';
  const dates = payload?.dates || [];
  const behaviors = payload?.behaviors || [];
  if (!dates.length || !behaviors.length) {
    el.innerHTML = '<div class="empty-state">No lifestyle journal entries</div>';
    return;
  }
  const grid = document.createElement('div');
  grid.className = 'streak-grid';
  grid.style.gridTemplateColumns = `140px repeat(${dates.length}, 1fr)`;
  grid.appendChild(document.createElement('div'));
  dates.forEach((d, i) => {
    const lbl = document.createElement('div');
    lbl.className = 'streak-col-label';
    lbl.textContent = (i % 7 === 0) ? d.slice(5) : '';
    grid.appendChild(lbl);
  });
  behaviors.forEach(b => {
    const lbl = document.createElement('div');
    lbl.className = 'streak-row-label';
    lbl.textContent = `${b.behavior} (${b.count})`;
    grid.appendChild(lbl);
    b.cells.forEach((v, i) => {
      const cell = document.createElement('div');
      cell.className = 'streak-cell';
      cell.style.background = v == null ? tc('#1a1d27') : tc('#34d399');
      cell.title = `${b.behavior} · ${dates[i]} · ${v == null ? '—' : v}`;
      grid.appendChild(cell);
    });
  });
  el.appendChild(grid);
}

// 13. Co-occurrence
function renderCooccurrence(payload) {
  const el = document.getElementById('cooccurrence-matrix');
  if (!el) return;
  el.innerHTML = '';
  const keys = payload?.behaviors || [];
  const matrix = payload?.matrix || [];
  if (!keys.length) { el.innerHTML = '<div class="empty-state">No data</div>'; return; }
  let max = 0;
  matrix.forEach(row => row.forEach(v => { if (v > max) max = v; }));
  const grid = document.createElement('div');
  grid.className = 'correlation-grid';
  grid.style.gridTemplateColumns = `120px repeat(${keys.length}, minmax(50px, 1fr))`;
  grid.appendChild(document.createElement('div'));
  keys.forEach(k => {
    const h = document.createElement('div');
    h.className = 'corr-col-label';
    h.textContent = k;
    grid.appendChild(h);
  });
  keys.forEach((rk, i) => {
    const lbl = document.createElement('div');
    lbl.className = 'corr-row-label';
    lbl.textContent = rk;
    grid.appendChild(lbl);
    matrix[i].forEach((v, j) => {
      const cell = document.createElement('div');
      cell.className = 'corr-cell';
      const a = max ? v / max : 0;
      cell.style.background = `rgba(124, 106, 247, ${0.15 + a * 0.7})`;
      cell.textContent = v;
      cell.title = `${rk} & ${keys[j]}: ${v} days`;
      grid.appendChild(cell);
    });
  });
  el.appendChild(grid);
}

// 19. Stress trigger leaderboard
function renderStressTriggers(payload) {
  const el = document.getElementById('stress-triggers');
  if (!el) return;
  const triggers = payload?.triggers || [];
  if (!triggers.length) {
    el.innerHTML = '<div class="empty-state">Not enough stress + lifestyle overlap</div>';
    return;
  }
  const max = Math.max(...triggers.map(t => Math.abs(t.lift)), 0.001);
  el.innerHTML = `
    <div class="trigger-head">High-stress threshold: ${payload.top_quintile_threshold}% stress</div>
    ${triggers.map(t => {
      const w = Math.abs(t.lift) / max * 100;
      const color = t.lift > 0 ? 'var(--red)' : 'var(--green)';
      return `
        <div class="trigger-row">
          <div class="trigger-name">${escapeHtml(t.behavior)}</div>
          <div class="trigger-bar"><div class="trigger-fill" style="width:${w}%;background:${color}"></div></div>
          <div class="trigger-lift">${t.lift > 0 ? '+' : ''}${(t.lift * 100).toFixed(0)}pp · OR ${t.odds_ratio ?? '—'} · ${t.sample_quality || 'low'} n</div>
        </div>`;
    }).join('')}
  `;
}

// 14. Step CDF
function renderStepCDF(payload) {
  const sorted = payload?.sorted_steps || [];
  destroyAux('stepCdf');
  const ctx = document.getElementById('step-cdf-chart');
  if (!ctx) return;
  // Build CDF: rank vs steps
  const points = sorted.map((v, i) => ({ x: 100 * i / Math.max(sorted.length - 1, 1), y: v }));
  auxCharts.stepCdf = new Chart(ctx, {
    type: 'line',
    data: {
      datasets: [
        { label: 'Steps survival',
          data: points,
          borderColor: tc('#4f9cf9'), backgroundColor: tc('rgba(79,156,249,0.1)'),
          tension: 0.1, fill: true, pointRadius: 0 },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      parsing: false,
      scales: {
        x: { ...commonScales('% of days').x, type: 'linear', min: 0, max: 100 },
        y: commonScales('steps').y,
      },
      plugins: commonPlugins({
        legend: { display: false },
        annotation: undefined,
      }),
    },
  });
  const stat = document.getElementById('step-cdf-stats');
  if (stat) {
    stat.innerHTML = payload && payload.median != null
      ? `Median ${payload.median.toLocaleString()} steps · ${payload.pct_over_7500}% of days ≥ 7.5k · ${payload.pct_over_10000}% ≥ 10k`
      : 'No step data';
  }
}

// 16. WHO target
function renderWhoTarget(payload) {
  const weeks = payload?.weeks || [];
  destroyAux('who');
  const ctx = document.getElementById('who-target-chart');
  if (!ctx) return;
  auxCharts.who = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: weeks.map(w => w.week.slice(5)),
      datasets: [
        { label: 'Moderate',         data: weeks.map(w => w.moderate), backgroundColor: tc('#34d399'), stack: 's' },
        { label: 'Vigorous (×2)',    data: weeks.map(w => w.vigorous * 2), backgroundColor: tc('#f87171'), stack: 's' },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: {
        x: { stacked: true, ...commonScales().x },
        y: { stacked: true, ...commonScales('min/wk equiv').y,
             ticks: { color: tc('#8892a4') },
             grid: { color: ctx => ctx.tick.value === 150 ? tc('#fbbf24') : tc('#2e3350') } },
      },
      plugins: commonPlugins({
        annotation: undefined,
        tooltip: {
          backgroundColor: tc('#22263a'), borderColor: tc('#2e3350'), borderWidth: 1,
          titleColor: tc('#e2e8f0'), bodyColor: tc('#8892a4'),
          callbacks: {
            afterBody: items => {
              const w = weeks[items[0]?.dataIndex];
              return w ? [`${w.target_pct}% of WHO target`] : '';
            },
          },
        },
      }),
    },
  });
}

// 18. Stress hour-of-day fingerprint
function renderStressFingerprint(payload) {
  destroyAux('stressFp');
  const ctx = document.getElementById('stress-fingerprint-chart');
  if (!ctx) return;
  auxCharts.stressFp = new Chart(ctx, {
    type: 'line',
    data: {
      labels: (payload?.hours || []).map(h => `${h}:00`),
      datasets: [
        { label: 'Weekday', data: payload?.weekday || [], borderColor: tc('#4f9cf9'), backgroundColor: tc('rgba(79,156,249,0.1)'), tension: 0.4, spanGaps: true, fill: true },
        { label: 'Weekend', data: payload?.weekend || [], borderColor: tc('#fbbf24'), backgroundColor: tc('rgba(251,191,36,0.1)'), tension: 0.4, spanGaps: true, fill: true },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: { x: commonScales().x, y: { ...commonScales('avg stress').y, min: 0, max: 100 } },
      plugins: commonPlugins(),
    },
  });
}

// 15. VO2 max / fitness age
function renderFitnessAge(rows) {
  const data = rows || [];
  destroyAux('fitnessAge');
  const ctx = document.getElementById('fitness-age-chart');
  if (!ctx) return;
  if (!data.length) {
    auxCharts.fitnessAge = new Chart(ctx, { type: 'line', data: { labels: [], datasets: [] }, options: { responsive: true, maintainAspectRatio: false } });
    return;
  }
  // Find numeric columns (excluding 'date')
  const numericKeys = Object.keys(data[0]).filter(k => k !== 'date' && typeof data[0][k] === 'number');
  auxCharts.fitnessAge = new Chart(ctx, {
    type: 'line',
    data: {
      labels: data.map(r => r.date.slice(5)),
      datasets: numericKeys.map((k, i) => ({
        label: k,
        data: data.map(r => r[k]),
        borderColor: [tc('#4f9cf9'), tc('#34d399'), tc('#fbbf24'), tc('#7c6af7')][i % 4],
        backgroundColor: 'transparent',
        tension: 0.3, spanGaps: true,
      })),
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: { x: commonScales().x, y: commonScales().y },
      plugins: commonPlugins(),
    },
  });
}

// 16b. Fitness Trajectory — VO2 max + modelled race times + endurance/hill
function renderFitnessTrajectory(payload) {
  const section = document.getElementById('fitness-trajectory-section');
  destroyAux('vo2Trajectory');
  destroyAux('racePrediction');
  if (!payload || payload.available === false) {
    if (section) section.style.display = 'none';
    return;
  }
  if (section) section.style.display = '';

  // VO2 max (running + cycling)
  const vo2 = payload.vo2_max || [];
  const vctx = document.getElementById('vo2-trajectory-chart');
  if (vctx) {
    const series = [
      { key: 'running', label: 'VO2 max (run)', color: tc('#4f9cf9') },
      { key: 'cycling', label: 'VO2 max (cycle)', color: tc('#34d399') },
    ].filter(s => vo2.some(r => r[s.key] != null));
    auxCharts.vo2Trajectory = new Chart(vctx, {
      type: 'line',
      data: {
        labels: vo2.map(r => r.date.slice(5)),
        datasets: series.map(s => ({
          label: s.label, data: vo2.map(r => r[s.key]),
          borderColor: s.color, backgroundColor: 'transparent', tension: 0.3, spanGaps: true,
        })),
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        scales: { x: commonScales().x, y: { ...commonScales().y, title: { display: true, text: 'ml/kg/min', color: tc('#8892a4') } } },
        plugins: { ...commonPlugins(), legend: { display: series.length > 1, labels: { color: tc('#8892a4') } } },
      },
    });
  }

  // Race predictions (minutes)
  const rp = payload.race_predictions || [];
  const rctx = document.getElementById('race-prediction-chart');
  if (rctx) {
    const dists = [
      { key: '5k', label: '5k', color: tc('#4f9cf9') },
      { key: '10k', label: '10k', color: tc('#34d399') },
      { key: 'half', label: 'Half', color: tc('#fbbf24') },
      { key: 'marathon', label: 'Marathon', color: tc('#7c6af7') },
    ].filter(d => rp.some(r => r[d.key] != null));
    auxCharts.racePrediction = new Chart(rctx, {
      type: 'line',
      data: {
        labels: rp.map(r => r.date.slice(5)),
        datasets: dists.map(d => ({
          label: d.label, data: rp.map(r => r[d.key]),
          borderColor: d.color, backgroundColor: 'transparent', tension: 0.3, spanGaps: true,
        })),
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        scales: { x: commonScales().x, y: { ...commonScales().y, title: { display: true, text: 'predicted minutes', color: tc('#8892a4') } } },
        plugins: {
          ...commonPlugins(),
          legend: { display: dists.length > 0, labels: { color: tc('#8892a4') } },
          tooltip: { callbacks: { label: c => `${c.dataset.label}: ${fmtMinutes(c.parsed.y)}` } },
        },
      },
    });
  }

  // Endurance + hill score stat chips
  const stats = document.getElementById('fitness-trajectory-stats');
  if (stats) {
    const bits = [];
    const endu = payload.endurance || [];
    if (endu.length) bits.push(`Endurance score: <b>${endu[endu.length - 1].value}</b>`);
    if (payload.hill_latest && payload.hill_latest.overall != null) {
      const h = payload.hill_latest;
      bits.push(`Hill score: <b>${h.overall}</b> (str ${h.strength ?? '–'} / end ${h.endurance ?? '–'})`);
    }
    stats.innerHTML = bits.join(' &nbsp;·&nbsp; ');
  }
}

// Render one Pearson correlation cell: r coloured by magnitude, with a
// significance marker. 'significant' = survived Benjamini-Hochberg FDR
// correction (q=0.05) across all pairs in that table. Non-significant r values
// are de-emphasised so multiple-comparison noise doesn't read as signal.
function corrCell(cell) {
  const r = cell?.r;
  if (r == null) return '<span class="muted">—</span>';
  const cls = Math.abs(r) >= 0.4 ? 'corr-strong' : Math.abs(r) >= 0.2 ? 'corr-moderate' : 'corr-weak';
  const val = `${r >= 0 ? '+' : ''}${r.toFixed(2)}`;
  if (cell.significant) {
    return `<span class="${cls}" title="p=${cell.p ?? '?'} · significant (FDR q=0.05)">${val}<sup>✓</sup></span>`;
  }
  const title = cell.p != null ? `p=${cell.p} · not significant (FDR q=0.05)` : 'too few points';
  return `<span class="muted" title="${title}">${val}</span>`;
}

// Format predicted minutes (float) as H:MM:SS / M:SS for race-time tooltips.
function fmtMinutes(min) {
  if (min == null) return '–';
  const total = Math.round(min * 60);
  const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
  return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : `${m}:${String(s).padStart(2, '0')}`;
}

// 17. Cycle Phase HRV / RHR / sleep + cycle-day curve
function renderCycleHrv(payload) {
  const phaseSection = document.getElementById('cycle-phase-section');
  const daySection = document.getElementById('cycle-day-section');
  if (!payload || payload.available === false) {
    // Hide the entire cycle group — covers non-tracking (male) users and the
    // case where the active user is switched away from a cycle-tracking one,
    // so calendar/sleep/stress don't linger with stale data.
    ['cycle-phase-section', 'cycle-day-section', 'cycle-calendar-section',
     'cycle-sleep-section', 'cycle-stress-section'].forEach(id => {
      const s = document.getElementById(id);
      if (s) s.style.display = 'none';
    });
    return;
  }

  // ---- Phase-stratified bars (multi-metric) ----
  const phaseRows = payload.phase_stratified || [];
  const phaseCtx = document.getElementById('cycle-phase-chart');
  destroyAux('cyclePhase');
  if (phaseSection && phaseCtx && phaseRows.length) {
    phaseSection.style.display = '';
    const labels = phaseRows.map(r => `${r.phase} (n=${r.n})`);
    auxCharts.cyclePhase = new Chart(phaseCtx, {
      type: 'bar',
      data: {
        labels,
        datasets: [
          { label: 'RHR (bpm)',          data: phaseRows.map(r => r.rhr),          backgroundColor: tc('#f87171'), yAxisID: 'y' },
          { label: 'HRV (ms)',           data: phaseRows.map(r => r.hrv),          backgroundColor: tc('#4f9cf9'), yAxisID: 'y' },
          { label: 'Sleep score',        data: phaseRows.map(r => r.sleep_score),  backgroundColor: tc('#34d399'), yAxisID: 'y' },
          { label: 'Body Battery (wake)',data: phaseRows.map(r => r.body_battery), backgroundColor: tc('#fbbf24'), yAxisID: 'y' },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        scales: { x: commonScales().x, y: commonScales().y },
        plugins: commonPlugins(),
      },
    });
    const meta = document.getElementById('cycle-phase-meta');
    if (meta && payload.latest) {
      const l = payload.latest;
      const parts = [];
      if (l.phase) parts.push(`Latest: <strong>${l.phase}</strong>`);
      if (l.day) parts.push(`day ${l.day}${l.cycle_length ? ` / ~${l.cycle_length}` : ''}`);
      if (payload.n_cycles_observed) parts.push(`${payload.n_cycles_observed} cycle starts in window`);
      meta.innerHTML = parts.join(' · ');
    }
  } else if (phaseSection) {
    phaseSection.style.display = 'none';
  }

  // ---- Cycle-day RHR & HRV line ----
  const byDay = payload.by_cycle_day || [];
  const dayCtx = document.getElementById('cycle-day-chart');
  destroyAux('cycleDay');
  if (daySection && dayCtx && byDay.length >= 3) {
    daySection.style.display = '';
    auxCharts.cycleDay = new Chart(dayCtx, {
      type: 'line',
      data: {
        labels: byDay.map(r => `D${r.day}`),
        datasets: [
          { label: 'RHR (bpm)', data: byDay.map(r => r.rhr), borderColor: tc('#f87171'), backgroundColor: tc('rgba(248,113,113,0.1)'), tension: 0.3, spanGaps: true, yAxisID: 'y' },
          { label: 'HRV (ms)', data: byDay.map(r => r.hrv), borderColor: tc('#4f9cf9'), backgroundColor: tc('rgba(79,156,249,0.1)'), tension: 0.3, spanGaps: true, yAxisID: 'y1' },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        scales: {
          x: commonScales('day of cycle').x,
          y:  { ...commonScales('RHR').y, position: 'left' },
          y1: { ...commonScales('HRV').y, position: 'right', grid: { drawOnChartArea: false } },
        },
        plugins: commonPlugins(),
      },
    });
  } else if (daySection) {
    daySection.style.display = 'none';
  }

  renderCycleCalendar(payload.cycle_calendar);
  renderCycleSleep(payload.sleep_by_phase);
  renderCycleStress(payload.stress_by_phase);
}

// Deliberately not passed through tc(): these are cell fills carrying dark
// flow marks (.cycle-cell is #0b0d12), and they must match the static legend
// chips in index.html. Deepened for the light theme, Luteal fell to ~1.6:1
// against the marks and no longer matched its legend chip.
const CYCLE_PHASE_COLORS = {
  Menstrual:  '#f87171',
  Follicular: '#34d399',
  Ovulatory:  '#fbbf24',
  Luteal:     '#a78bfa',
};

function renderCycleCalendar(entries) {
  const section = document.getElementById('cycle-calendar-section');
  const el = document.getElementById('cycle-calendar');
  if (!section || !el) return;
  if (!Array.isArray(entries) || entries.length === 0) {
    section.style.display = 'none';
    return;
  }
  section.style.display = '';
  el.innerHTML = '';
  const grid = document.createElement('div');
  grid.className = 'cycle-grid';
  entries.forEach(e => {
    const cell = document.createElement('div');
    cell.className = 'cycle-cell';
    cell.style.background = CYCLE_PHASE_COLORS[e.phase] || tc('#2a2d37');
    const flow = (e.flow || '').toString().toLowerCase();
    let mark = '';
    if (flow.includes('heavy')) mark = '⬤';
    else if (flow.includes('medium')) mark = '●';
    else if (flow.includes('light')) mark = '·';
    if (mark) {
      const m = document.createElement('span');
      m.className = 'cycle-flow';
      m.textContent = mark;
      cell.appendChild(m);
    }
    const flowText = e.flow ? ` · flow ${e.flow}` : '';
    const dayText = e.day != null ? ` · day ${e.day}` : '';
    cell.title = `${e.date} · ${e.phase || 'Unknown'}${dayText}${flowText}`;
    grid.appendChild(cell);
  });
  el.appendChild(grid);
}

function renderCycleSleep(rows) {
  const section = document.getElementById('cycle-sleep-section');
  const ctx = document.getElementById('cycle-sleep-chart');
  destroyAux('cycleSleep');
  if (!section || !ctx || !Array.isArray(rows) || rows.length === 0) {
    if (section) section.style.display = 'none';
    return;
  }
  section.style.display = '';
  const labels = rows.map(r => `${r.phase} (n=${r.n})`);
  const stage = sleepStageColors();
  auxCharts.cycleSleep = new Chart(ctx, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        { label: 'Deep',  data: rows.map(r => r.deep_min),  backgroundColor: stage.deep,  stack: 'sleep' },
        { label: 'REM',   data: rows.map(r => r.rem_min),   backgroundColor: stage.rem,   stack: 'sleep' },
        { label: 'Light', data: rows.map(r => r.light_min), backgroundColor: stage.light, stack: 'sleep' },
        { label: 'Awake', data: rows.map(r => r.awake_min), backgroundColor: stage.awake, stack: 'sleep' },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: {
        x: { ...commonScales().x, stacked: true },
        y: { ...commonScales('minutes').y, stacked: true, beginAtZero: true },
      },
      plugins: commonPlugins(),
    },
  });
}

function renderCycleStress(rows) {
  const section = document.getElementById('cycle-stress-section');
  const ctx = document.getElementById('cycle-stress-chart');
  destroyAux('cycleStress');
  if (!section || !ctx || !Array.isArray(rows) || rows.length === 0) {
    if (section) section.style.display = 'none';
    return;
  }
  section.style.display = '';
  const labels = rows.map(r => `${r.phase} (n=${r.n})`);
  auxCharts.cycleStress = new Chart(ctx, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        { label: 'Stress %',       data: rows.map(r => r.stress_pct),      backgroundColor: tc('#f87171'), yAxisID: 'y' },
        { label: 'High-stress %',  data: rows.map(r => r.high_stress_pct), backgroundColor: tc('#fbbf24'), yAxisID: 'y' },
        { label: 'BB lowest',      data: rows.map(r => r.bb_lowest),       backgroundColor: tc('#4f9cf9'), yAxisID: 'y1' },
        { label: 'BB drained/day', data: rows.map(r => r.bb_drained),      backgroundColor: tc('#a78bfa'), yAxisID: 'y1' },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: {
        x: commonScales().x,
        y:  { ...commonScales('%').y, position: 'left', beginAtZero: true, max: 100 },
        y1: { ...commonScales('Body Battery').y, position: 'right', grid: { drawOnChartArea: false }, beginAtZero: true },
      },
      plugins: commonPlugins(),
    },
  });
}

// 17b. Year-over-year cycle trends (always 365-day window)
function renderCycleYearly(payload) {
  const lengthSec = document.getElementById('cycle-length-history-section');
  const vitalsSec = document.getElementById('cycle-vitals-trend-section');
  const phaseDurSec = document.getElementById('cycle-phase-durations-section');
  destroyAux('cycleLengthHist');
  destroyAux('cycleVitalsTrend');
  destroyAux('cyclePhaseDur');
  if (!payload || payload.available === false) {
    [lengthSec, vitalsSec, phaseDurSec].forEach(s => { if (s) s.style.display = 'none'; });
    return;
  }
  renderCycleLengthHistory(payload.cycle_history, lengthSec);
  renderCycleVitalsTrend(payload.vitals_per_cycle, vitalsSec);
  renderCyclePhaseDurations(payload.phase_durations, phaseDurSec);
}

function renderCycleLengthHistory(rows, section) {
  if (!section) return;
  const ctx = document.getElementById('cycle-length-history-chart');
  if (!ctx || !Array.isArray(rows) || rows.length === 0) { section.style.display = 'none'; return; }
  section.style.display = '';
  const labels = rows.map(r => r.cycle_start);
  const actual = rows.map(r => r.cycle_length);
  const predicted = rows.map(r => r.predicted_length);
  const lo = labels.map(() => 21);
  const hi = labels.map(() => 35);
  auxCharts.cycleLengthHist = new Chart(ctx, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        { type: 'bar',  label: 'Cycle length (days)',     data: actual,    backgroundColor: tc('#a78bfa'), borderColor: tc('#a78bfa') },
        { type: 'line', label: 'Predicted',               data: predicted, borderColor: tc('#4f9cf9'), backgroundColor: tc('rgba(79,156,249,0.1)'), tension: 0.2, spanGaps: true },
        { type: 'line', label: 'Normal range (21–35 d)',  data: hi,        borderColor: tc('rgba(52,211,153,0.5)'), borderDash: [4,4], pointRadius: 0, fill: '+1' },
        { type: 'line', label: '',                         data: lo,        borderColor: tc('rgba(52,211,153,0.5)'), borderDash: [4,4], pointRadius: 0, backgroundColor: tc('rgba(52,211,153,0.08)') },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: {
        x: { ...commonScales('cycle start').x, ticks: { maxRotation: 60, minRotation: 45, font: { size: 10 } } },
        y: { ...commonScales('days').y, beginAtZero: false, suggestedMin: 15, suggestedMax: 45 },
      },
      plugins: {
        ...commonPlugins(),
        legend: { ...commonPlugins().legend, labels: { ...commonPlugins().legend.labels, filter: item => item.text !== '' } },
      },
    },
  });
  const meta = document.getElementById('cycle-length-history-meta');
  if (meta) {
    const observed = rows.map(r => r.cycle_length).filter(v => typeof v === 'number');
    if (observed.length) {
      const mean = observed.reduce((a,b) => a+b, 0) / observed.length;
      const min = Math.min(...observed);
      const max = Math.max(...observed);
      meta.textContent = `${rows.length} cycles · mean ${mean.toFixed(1)} d · range ${min}–${max} d`;
    } else {
      meta.textContent = `${rows.length} cycles`;
    }
  }
}

function _linearTrendline(yvals) {
  const n = yvals.length;
  if (n < 2) return null;
  let sumX = 0, sumY = 0, sumXY = 0, sumXX = 0, k = 0;
  yvals.forEach((y, i) => {
    if (y == null || !Number.isFinite(y)) return;
    sumX += i; sumY += y; sumXY += i*y; sumXX += i*i; k++;
  });
  if (k < 2) return null;
  const slope = (k*sumXY - sumX*sumY) / (k*sumXX - sumX*sumX);
  const intercept = (sumY - slope*sumX) / k;
  return yvals.map((_, i) => intercept + slope * i);
}

function renderCycleVitalsTrend(rows, section) {
  if (!section) return;
  const ctx = document.getElementById('cycle-vitals-trend-chart');
  if (!ctx || !Array.isArray(rows) || rows.length === 0) { section.style.display = 'none'; return; }
  section.style.display = '';
  const labels = rows.map(r => r.cycle_start);
  const rhr = rows.map(r => r.rhr);
  const hrv = rows.map(r => r.hrv);
  const sleep = rows.map(r => r.sleep_score);
  const bb = rows.map(r => r.body_battery);
  const rhrTrend = _linearTrendline(rhr);
  const hrvTrend = _linearTrendline(hrv);
  const datasets = [
    { label: 'RHR (bpm)',           data: rhr,   borderColor: tc('#f87171'), backgroundColor: tc('#f87171'), showLine: false, pointRadius: 4, yAxisID: 'y' },
    { label: 'HRV (ms)',            data: hrv,   borderColor: tc('#4f9cf9'), backgroundColor: tc('#4f9cf9'), showLine: false, pointRadius: 4, yAxisID: 'y1' },
    { label: 'Sleep score',         data: sleep, borderColor: tc('#34d399'), backgroundColor: tc('#34d399'), showLine: false, pointRadius: 4, yAxisID: 'y' },
    { label: 'Body Battery (wake)', data: bb,    borderColor: tc('#fbbf24'), backgroundColor: tc('#fbbf24'), showLine: false, pointRadius: 4, yAxisID: 'y' },
  ];
  if (rhrTrend) datasets.push({ label: 'RHR trend', data: rhrTrend, borderColor: tc('rgba(248,113,113,0.7)'), borderDash: [6,4], pointRadius: 0, fill: false, yAxisID: 'y' });
  if (hrvTrend) datasets.push({ label: 'HRV trend', data: hrvTrend, borderColor: tc('rgba(79,156,249,0.7)'), borderDash: [6,4], pointRadius: 0, fill: false, yAxisID: 'y1' });
  auxCharts.cycleVitalsTrend = new Chart(ctx, {
    type: 'line',
    data: { labels, datasets },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: {
        x:  { ...commonScales('cycle start').x, ticks: { maxRotation: 60, minRotation: 45, font: { size: 10 } } },
        y:  { ...commonScales('RHR / sleep / BB').y, position: 'left' },
        y1: { ...commonScales('HRV (ms)').y, position: 'right', grid: { drawOnChartArea: false } },
      },
      plugins: commonPlugins(),
    },
  });
}

function renderCyclePhaseDurations(rows, section) {
  if (!section) return;
  const ctx = document.getElementById('cycle-phase-durations-chart');
  if (!ctx || !Array.isArray(rows) || rows.length === 0) { section.style.display = 'none'; return; }
  section.style.display = '';
  const labels = rows.map(r => r.cycle_start);
  auxCharts.cyclePhaseDur = new Chart(ctx, {
    type: 'bar',
    data: {
      labels,
      datasets: [
        { label: 'Menstrual',  data: rows.map(r => r.menstrual_days),  backgroundColor: tc('#f87171'), stack: 'phases' },
        { label: 'Follicular', data: rows.map(r => r.follicular_days), backgroundColor: tc('#34d399'), stack: 'phases' },
        { label: 'Ovulatory',  data: rows.map(r => r.ovulatory_days),  backgroundColor: tc('#fbbf24'), stack: 'phases' },
        { label: 'Luteal',     data: rows.map(r => r.luteal_days),     backgroundColor: tc('#a78bfa'), stack: 'phases' },
      ],
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      scales: {
        x: { ...commonScales('cycle start').x, stacked: true, ticks: { maxRotation: 60, minRotation: 45, font: { size: 10 } } },
        y: { ...commonScales('days').y, stacked: true, beginAtZero: true },
      },
      plugins: commonPlugins(),
    },
  });
}

/* =========================================================
   Show / hide and collapse for chart sections
   ========================================================= */

const PREFS_KEY = 'garmin-chart-prefs-v1';

function slugify(s) {
  return (s || '').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 60);
}

function loadPrefs() {
  try { return JSON.parse(localStorage.getItem(PREFS_KEY)) || {}; }
  catch { return {}; }
}

function savePrefs(prefs) {
  try { localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); } catch {}
}

// Ordered semantic categories. A chart-section joins the FIRST category whose
// `match` list contains the section's own id or any descendant element id. The
// final 'more' category is a catch-all so a newly-added chart is never lost.
const CHART_CATEGORIES = [
  { id: 'overview',    name: 'Overview',              match: ['trend-chart', 'peak-time-section', 'research-scorecard'] },
  { id: 'sleep',       name: 'Sleep',                 match: ['sleep-architecture-chart', 'sleep-window-chart', 'sleep-timeline-chart', 'sri-chart', 'social-jetlag', 'overnight-quality-section'] },
  { id: 'recovery',    name: 'Recovery & Stress',     match: ['recovery-chart', 'stress-chart', 'intraday-heatmap', 'anomaly-calendar', 'correlation-matrix', 'illness-radar-chart', 'recovery-debt-chart', 'inflammation-chart', 'resilience-chart', 'bb-decay-chart', 'stress-fingerprint-chart', 'overnight-hr-section'] },
  { id: 'activity',    name: 'Activity & Training',   match: ['activity-chart', 'acwr-chart', 'readiness-chart', 'heat-acclimation-section', 'hr-zones-chart', 'activity-map-section', 'step-cdf-chart', 'who-target-chart', 'fitness-guidelines-section'] },
  { id: 'fitness',     name: 'Fitness & Body',        match: ['fitness-age-chart', 'fitness-trajectory-section', 'vo2-trajectory-chart', 'body-comp-chart', 'body-comp-detail-chart', 'scale-detail-section', 'scale-seg-muscle-section', 'scale-seg-fat-section', 'glucose-section', 'meal-response-section'] },
  { id: 'lifestyle',   name: 'Lifestyle & Behaviors', match: ['behavior-impact-chart', 'recovery-cost-chart', 'dose-container', 'caffeine-cutoff', 'habit-half-life', 'streak-calendar', 'cooccurrence-matrix', 'stress-triggers', 'migraine-root-cause'] },
  { id: 'environment', name: 'Environment',           match: ['environment-section', 'environment-aqi-chart', 'environment-pollen-chart', 'env-recovery-section', 'allergy-pollen-section', 'asthma-aq-section', 'ha-bedroom-section', 'bedroom-sleep-section'] },
  { id: 'cycle',       name: 'Menstrual Cycle',       match: ['menstrual-section', 'cycle-phase-section', 'cycle-day-section', 'cycle-calendar-section', 'cycle-sleep-section', 'cycle-stress-section', 'cycle-length-history-section', 'cycle-vitals-trend-section', 'cycle-phase-durations-section'] },
  { id: 'more',        name: 'More',                  match: [] },
];

function categoryForSection(section) {
  const ids = new Set();
  if (section.id) ids.add(section.id);
  section.querySelectorAll('[id]').forEach(el => ids.add(el.id));
  for (const cat of CHART_CATEGORIES) {
    if (cat.match.length && cat.match.some(m => ids.has(m))) return cat;
  }
  return CHART_CATEGORIES[CHART_CATEGORIES.length - 1]; // 'more'
}

// Hide category panels that currently have no visible charts (e.g. Environment
// when no home location is set, Menstrual Cycle for male users). A section
// counts as visible when neither it nor a customize toggle has hidden it.
function _sectionIsVisible(s) {
  if (s.style.display === 'none' || s.classList.contains('chart-hidden')) return false;
  // A kept two-up row (e.g. #environment-extra-row) is gated by id at the row
  // level, so a section can be live while its parent row is hidden.
  const row = s.closest('.charts-row');
  if (row && row.style.display === 'none') return false;
  return true;
}

function refreshCategoryVisibility() {
  document.querySelectorAll('#tab-dashboard .chart-group').forEach(panel => {
    let visible = 0;
    panel.querySelectorAll('.chart-section').forEach(s => {
      if (_sectionIsVisible(s)) visible++;
    });
    panel.classList.toggle('group-empty', visible === 0);
    const cnt = panel.querySelector('.chart-group-count');
    if (cnt) cnt.textContent = visible ? String(visible) : '';
  });
  renderCategoryTiles();
}

// Jump tiles under the bento: one per non-empty category. A click expands
// that category (persisting it like the header toggle) and scrolls to it.
function renderCategoryTiles() {
  const nav = document.getElementById('category-tiles');
  if (!nav) return;
  const panels = [...document.querySelectorAll('#tab-dashboard .chart-group')]
    .filter(p => !p.classList.contains('group-empty'));
  nav.innerHTML = panels.map(p => {
    const name = p.querySelector('.chart-group-title')?.textContent || '';
    const n = p.querySelector('.chart-group-count')?.textContent || '';
    return `<button type="button" class="cat-tile" data-group="${escapeHtml(p.dataset.groupId)}">` +
      `<span><b>${escapeHtml(name)}</b><small>${n} chart${n === '1' ? '' : 's'}</small></span>` +
      `<span class="orb" aria-hidden="true">↘</span></button>`;
  }).join('');
}
document.getElementById('category-tiles')?.addEventListener('click', e => {
  const tile = e.target.closest('.cat-tile');
  if (!tile) return;
  const panel = document.querySelector(`#tab-dashboard .chart-group[data-group-id="${tile.dataset.group}"]`);
  if (!panel) return;
  if (panel.classList.contains('group-collapsed')) {
    panel.classList.remove('group-collapsed');
    const updated = loadPrefs();
    updated[`groupCollapsed:${tile.dataset.group}`] = false;
    savePrefs(updated);
  }
  panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
});
window.refreshCategoryVisibility = refreshCategoryVisibility;

// Lay a category's blocks into the group grid without leaving holes.
// Cards from a two-up source row are tagged .chart-half, but the two halves
// often belong to different categories — so within one category the half-cards
// no longer fall two-by-two, and the rigid 2-col grid stranded the odd one out
// next to an empty cell (the misaligned gaps on the dashboard). Pair
// consecutive half-cards into .charts-row wrappers (equal-height, two-up); a
// half-card with no partner is promoted to full width so it never sits beside a
// blank cell. Full-width sections and kept rows pass through in document order.
function appendCategoryBlocks(body, items) {
  let pending = null; // a .chart-half awaiting a partner
  const flushSolo = () => {
    if (!pending) return;
    pending.classList.remove('chart-half'); // lone card → full width, no empty cell
    body.appendChild(pending);
    pending = null;
  };
  items.forEach(({ el }) => {
    const isHalf = el.classList.contains('chart-section') &&
                   el.classList.contains('chart-half');
    if (!isHalf) { flushSolo(); body.appendChild(el); return; }
    if (!pending) { pending = el; return; }
    const row = document.createElement('div');
    row.className = 'charts-row';
    row.append(pending, el);
    body.appendChild(row);
    pending = null;
  });
  flushSolo();
}

function initChartCustomization() {
  const dash = document.getElementById('tab-dashboard');
  if (!dash) return;

  const prefs = loadPrefs();

  // Summary metric cards (top of dashboard) — give each a stable id from its
  // element id so it can be hidden/shown alongside the charts.
  const cardItems = [];
  dash.querySelectorAll('#metrics-grid .metric-card').forEach(card => {
    const id = card.id;            // e.g. "card-sleepScore" — already unique
    if (!id) return;
    const labelEl = card.querySelector('.metric-label');
    let label = 'Card';
    if (labelEl) {
      const clone = labelEl.cloneNode(true);
      clone.querySelectorAll('.info-icon').forEach(n => n.remove());
      label = clone.textContent.trim();
    }
    card.dataset.chartId = id;
    if (prefs[id] === false) card.classList.add('chart-hidden');
    cardItems.push({ id, label, el: card });
  });

  // Collect the top-level dashboard blocks to re-home, in document order.
  // Anonymous two-up rows are unwrapped (their two cards often belong to
  // different categories), and each child is tagged .chart-half so the category
  // grid keeps it half-width. A row WITH an id (e.g. #environment-extra-row) is
  // kept intact and moved as a unit, because render code toggles it by id.
  const blocks = []; // { el, section } — `section` decides the category
  Array.from(dash.children).forEach(child => {
    if (child.classList.contains('chart-section')) {
      blocks.push({ el: child, section: child });
    } else if (child.classList.contains('charts-row')) {
      if (child.id) {
        const first = child.querySelector('.chart-section');
        if (first) blocks.push({ el: child, section: first });
      } else {
        child.querySelectorAll(':scope > .chart-section').forEach(sec => {
          sec.classList.add('chart-half');
          blocks.push({ el: sec, section: sec });
        });
      }
    }
  });

  // Bucket blocks into categories (document order preserved within each).
  const buckets = new Map();
  blocks.forEach(b => {
    const cat = categoryForSection(b.section);
    if (!buckets.has(cat.id)) buckets.set(cat.id, []);
    buckets.get(cat.id).push(b);
  });

  // Build collapsible category panels and move blocks into them.
  const anchor = dash.querySelector('.scan-section');
  const groups = new Map(); // group label -> [{id, label, el}] for the customize panel
  if (cardItems.length) groups.set('Summary Cards', cardItems);
  const idCounts = new Map();

  for (const cat of CHART_CATEGORIES) {
    const items = buckets.get(cat.id);
    if (!items || !items.length) continue;

    const panel = document.createElement('section');
    panel.className = 'chart-group';
    panel.dataset.groupId = cat.id;
    const header = document.createElement('button');
    header.type = 'button';
    header.className = 'chart-group-header';
    header.innerHTML =
      `<span class="chart-group-chevron">▾</span>` +
      `<span class="chart-group-title">${escapeHtml(cat.name)}</span>` +
      `<span class="chart-group-count"></span>`;
    const body = document.createElement('div');
    body.className = 'chart-group-body';
    appendCategoryBlocks(body, items); // pair halves cleanly; promote lone halves to full width
    panel.appendChild(header);
    panel.appendChild(body);
    if (prefs[`groupCollapsed:${cat.id}`]) panel.classList.add('group-collapsed');
    header.addEventListener('click', () => {
      const collapsed = panel.classList.toggle('group-collapsed');
      const updated = loadPrefs();
      updated[`groupCollapsed:${cat.id}`] = collapsed;
      savePrefs(updated);
    });
    if (anchor) dash.insertBefore(panel, anchor); else dash.appendChild(panel);

    // Per-chart ids + collapse/hide, plus customize-panel entries for this group.
    const groupItems = [];
    body.querySelectorAll('.chart-section').forEach(node => {
      const h2 = node.querySelector('.chart-header h2');
      const label = (h2 && h2.textContent.trim()) || 'Chart';
      let id = slugify(label);
      const n = (idCounts.get(id) || 0) + 1;
      idCounts.set(id, n);
      if (n > 1) id = `${id}-${n}`;
      node.dataset.chartId = id;
      if (prefs[id] === false) node.classList.add('chart-hidden');

      const chHeader = node.querySelector('.chart-header');
      if (chHeader) {
        chHeader.classList.add('collapsible-header');
        const collapseKey = `collapsed:${id}`;
        if (prefs[collapseKey] === true) node.classList.add('chart-collapsed');
        chHeader.addEventListener('click', e => {
          if (e.target.closest('button, input')) return;
          node.classList.toggle('chart-collapsed');
          const updated = loadPrefs();
          updated[collapseKey] = node.classList.contains('chart-collapsed');
          savePrefs(updated);
        });
      }
      groupItems.push({ id, label, el: node });
    });
    groups.set(cat.name, groupItems);
  }

  // Remove now-empty leftover rows and the old section dividers.
  dash.querySelectorAll('.charts-row').forEach(r => {
    if (!r.querySelector('.chart-section')) r.remove();
  });
  dash.querySelectorAll('h2.section-divider').forEach(d => d.remove());

  // One-time cleanup: clear stray "collapsed:*" entries from earlier sessions
  // so the entire dashboard expands by default after this update.
  const cleanupKey = 'garmin-collapse-reset-v1';
  if (!localStorage.getItem(cleanupKey)) {
    const cleaned = loadPrefs();
    let touched = false;
    for (const k of Object.keys(cleaned)) {
      if (k.startsWith('collapsed:')) { delete cleaned[k]; touched = true; }
    }
    if (touched) savePrefs(cleaned);
    document.querySelectorAll('.chart-collapsed').forEach(n => n.classList.remove('chart-collapsed'));
    localStorage.setItem(cleanupKey, '1');
  }

  // Build the customize panel (grouped by category)
  const list = document.getElementById('customize-list');
  if (list) {
    list.innerHTML = '';
    for (const [groupName, items] of groups) {
      if (!items.length) continue;
      const wrap = document.createElement('div');
      wrap.className = 'customize-group';
      wrap.innerHTML = `<div class="customize-group-title">${escapeHtml(groupName)}</div>`;
      const itemsEl = document.createElement('div');
      itemsEl.className = 'customize-items';
      items.forEach(({ id, label, el }) => {
        const lbl = document.createElement('label');
        lbl.className = 'customize-item';
        const checked = !el.classList.contains('chart-hidden');
        lbl.innerHTML = `<input type="checkbox" data-chart-id="${id}" ${checked ? 'checked' : ''}/> <span>${escapeHtml(label)}</span>`;
        itemsEl.appendChild(lbl);
      });
      wrap.appendChild(itemsEl);
      list.appendChild(wrap);
    }
    list.querySelectorAll('input[type="checkbox"]').forEach(cb => {
      cb.addEventListener('change', () => {
        const id = cb.dataset.chartId;
        const sec = dash.querySelector(`[data-chart-id="${id}"]`);
        if (!sec) return;
        sec.classList.toggle('chart-hidden', !cb.checked);
        const updated = loadPrefs();
        updated[id] = cb.checked;
        savePrefs(updated);
        refreshCategoryVisibility();
      });
    });
  }

  // Wire panel buttons
  document.getElementById('customize-btn')?.addEventListener('click', () => {
    document.getElementById('customize-panel')?.classList.toggle('hidden');
  });
  document.getElementById('customize-close-btn')?.addEventListener('click', () => {
    document.getElementById('customize-panel')?.classList.add('hidden');
  });
  document.getElementById('customize-all-btn')?.addEventListener('click', () => {
    setAllVisible(true);
  });
  document.getElementById('customize-none-btn')?.addEventListener('click', () => {
    setAllVisible(false);
  });
  document.getElementById('customize-expand-btn')?.addEventListener('click', () => {
    setAllCollapsed(false);
  });
  document.getElementById('customize-collapse-btn')?.addEventListener('click', () => {
    setAllCollapsed(true);
  });

  // Expand / collapse all — also toggles the category accordions.
  function setAllCollapsed(collapsed) {
    const updated = loadPrefs();
    dash.querySelectorAll('.chart-section').forEach(sec => {
      sec.classList.toggle('chart-collapsed', collapsed);
      if (sec.dataset.chartId) updated[`collapsed:${sec.dataset.chartId}`] = collapsed;
    });
    dash.querySelectorAll('.chart-group').forEach(panel => {
      panel.classList.toggle('group-collapsed', collapsed);
      if (panel.dataset.groupId) updated[`groupCollapsed:${panel.dataset.groupId}`] = collapsed;
    });
    savePrefs(updated);
  }

  function setAllVisible(visible) {
    const updated = loadPrefs();
    dash.querySelectorAll('[data-chart-id]').forEach(sec => {
      sec.classList.toggle('chart-hidden', !visible);
      updated[sec.dataset.chartId] = visible;
    });
    document.querySelectorAll('#customize-list input[type="checkbox"]').forEach(cb => {
      cb.checked = visible;
    });
    savePrefs(updated);
    refreshCategoryVisibility();
  }

  refreshCategoryVisibility();

  // Gated sections (Environment, Menstrual Cycle, etc.) toggle their display
  // asynchronously after data loads. Watch for those changes so a category that
  // becomes empty is hidden — and one that gains data reappears — automatically.
  let moTimer;
  const observer = new MutationObserver(muts => {
    const relevant = muts.some(m =>
      m.target.nodeType === 1 &&
      m.target.classList &&
      (m.target.classList.contains('chart-section') || m.target.classList.contains('charts-row')));
    if (!relevant) return;
    clearTimeout(moTimer);
    moTimer = setTimeout(refreshCategoryVisibility, 60);
  });
  observer.observe(dash, { attributes: true, attributeFilter: ['style', 'class'], subtree: true });
}

initChartCustomization();

// ---- Environmental context (Open-Meteo weather + air quality + pollen) ----
let envTempChart = null;
let envAqiChart = null;
let envPollenChart = null;

async function loadEnvironment(start, end) {
  const epoch = loadEpoch;
  const section = document.getElementById('environment-section');
  const extraRow = document.getElementById('environment-extra-row');
  if (!section) return;
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const res = await fetch(`/api/environment?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    if (!data.available || !data.entries?.length) {
      section.style.display = 'none';
      if (extraRow) extraRow.style.display = 'none';
      return;
    }
    section.style.display = '';
    if (extraRow) extraRow.style.display = '';
    renderEnvironment(data.entries);
  } catch (e) {
    console.error('Environment load failed:', e);
    section.style.display = 'none';
    if (extraRow) extraRow.style.display = 'none';
  }
}

function renderEnvironment(entries) {
  const latest = entries[entries.length - 1];
  const summaryEl = document.getElementById('environment-summary');
  if (summaryEl && latest) {
    const t = latest.temp_max_c != null ? `${latest.temp_max_c.toFixed(1)} °C max` : '—';
    const aqi = latest.european_aqi != null ? `AQI ${Math.round(latest.european_aqi)}` : '';
    const pm = latest.pm25 != null ? `PM2.5 ${latest.pm25.toFixed(1)} µg/m³` : '';
    const pollenVals = [latest.pollen_grass, latest.pollen_birch, latest.pollen_ragweed]
      .filter(v => typeof v === 'number');
    const maxPollen = pollenVals.length ? Math.max(...pollenVals) : null;
    const pollen = maxPollen != null ? `Pollen peak ${maxPollen.toFixed(0)} grains/m³` : '';
    const parts = [t, aqi, pm, pollen].filter(Boolean).join(' · ');
    summaryEl.innerHTML = `<div class="alert">${parts}</div>`;
  }

  const labels = entries.map(e => (e.date || '').slice(5));

  // ---- Temperature + precipitation ----
  const tempCtx = document.getElementById('environment-temp-chart');
  if (tempCtx) {
    if (envTempChart) envTempChart.destroy();
    envTempChart = new Chart(tempCtx, {
      data: {
        labels,
        datasets: [
          { type: 'line', label: 'Max °C', data: entries.map(e => e.temp_max_c), borderColor: tc('#f97316'), backgroundColor: tc('rgba(249,115,22,0.15)'), tension: 0.3, yAxisID: 'y' },
          { type: 'line', label: 'Min °C', data: entries.map(e => e.temp_min_c), borderColor: tc('#3b82f6'), backgroundColor: tc('rgba(59,130,246,0.15)'), tension: 0.3, yAxisID: 'y' },
          { type: 'line', label: 'Apparent max °C', data: entries.map(e => e.apparent_temp_max_c), borderColor: tc('#ef4444'), borderDash: [4, 4], pointRadius: 0, tension: 0.3, yAxisID: 'y' },
          { type: 'bar',  label: 'Precip (mm)', data: entries.map(e => e.precipitation_mm), backgroundColor: tc('rgba(56,189,248,0.5)'), yAxisID: 'y1' },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: {
          y:  { title: { display: true, text: 'Temperature (°C)' } },
          y1: { position: 'right', title: { display: true, text: 'Precipitation (mm)' }, grid: { drawOnChartArea: false }, beginAtZero: true },
        },
      },
    });
  }

  // ---- AQI + PM2.5 ----
  const aqiCtx = document.getElementById('environment-aqi-chart');
  if (aqiCtx) {
    if (envAqiChart) envAqiChart.destroy();
    envAqiChart = new Chart(aqiCtx, {
      data: {
        labels,
        datasets: [
          { type: 'line', label: 'European AQI (max)', data: entries.map(e => e.european_aqi), borderColor: tc('#a855f7'), backgroundColor: tc('rgba(168,85,247,0.15)'), tension: 0.3, yAxisID: 'y' },
          { type: 'line', label: 'PM2.5 (µg/m³)',      data: entries.map(e => e.pm25),         borderColor: tc('#f59e0b'), backgroundColor: tc('rgba(245,158,11,0.15)'), tension: 0.3, yAxisID: 'y1' },
          { type: 'line', label: 'O₃ (µg/m³)',         data: entries.map(e => e.o3),           borderColor: tc('#22d3ee'), borderDash: [4, 4], pointRadius: 0, tension: 0.3, yAxisID: 'y1' },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        scales: {
          y:  { title: { display: true, text: 'AQI' }, beginAtZero: true },
          y1: { position: 'right', title: { display: true, text: 'µg/m³' }, grid: { drawOnChartArea: false }, beginAtZero: true },
        },
      },
    });
  }

  // Pollen chart uses its own ±day window — delegate to loadPollenChart().
  loadPollenChart();
}

let haBedroomChart = null;

async function loadHABedroom(start, end) {
  const epoch = loadEpoch;
  const section = document.getElementById('ha-bedroom-section');
  if (!section) return;
  const params = new URLSearchParams();
  if (start) params.set('start', start);
  if (end)   params.set('end', end);
  addUserParam(params);
  try {
    const res = await fetch(`/api/ha_sensors?${params.toString()}`);
    if (!res.ok) return;
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    const entries = (data.entries || []).filter(e => e.entity_id === 'sensor.bedroom_temp_xi_temperature');
    if (!data.available || !entries.length) { section.style.display = 'none'; return; }
    section.style.display = '';
    renderHABedroom(entries);
  } catch (e) {
    console.error('HA bedroom load failed:', e);
    section.style.display = 'none';
  }
}

function renderHABedroom(entries) {
  const ctx = document.getElementById('ha-bedroom-chart');
  if (!ctx) return;
  if (haBedroomChart) haBedroomChart.destroy();

  const labels   = entries.map(e => (e.date || '').slice(5));
  const overnight = entries.map(e => e.overnight_mean);
  const minVals  = entries.map(e => e.min_value);
  const maxVals  = entries.map(e => e.max_value);
  const unit     = entries[0]?.unit || '°C';

  // Reference band plugin: ≈18–24 °C optimal sleep temperature
  // (cooler ~18 °C general guidance; Baniassadi 2023 found 20–25 °C optimal in older adults).
  const optimalBand = {
    id: 'bedroomOptimal',
    beforeDraw(chart) {
      const { ctx: c, scales: { x, y }, chartArea } = chart;
      const y1 = y.getPixelForValue(24);
      const y2 = y.getPixelForValue(18);
      c.save();
      c.fillStyle = tc('rgba(34,197,94,0.08)');
      c.fillRect(chartArea.left, Math.min(y1, y2), chartArea.width, Math.abs(y2 - y1));
      // label
      c.fillStyle = tc('rgba(34,197,94,0.5)');
      c.font = '11px sans-serif';
      c.fillText('Optimal ≈18–24 °C', chartArea.left + 6, Math.min(y1, y2) - 4);
      c.restore();
    },
  };

  haBedroomChart = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: `Daily min (${unit})`,
          data: minVals,
          borderColor: tc('#38bdf8'),
          backgroundColor: tc('rgba(56,189,248,0.08)'),
          borderDash: [3, 3],
          borderWidth: 1.5,
          pointRadius: 0,
          fill: false,
          tension: 0.3,
          spanGaps: true,
        },
        {
          label: `Overnight mean (${unit})`,
          data: overnight,
          borderColor: tc('#a78bfa'),
          backgroundColor: tc('rgba(167,139,250,0.15)'),
          borderWidth: 2,
          pointRadius: 3,
          fill: true,
          tension: 0.3,
          spanGaps: true,
        },
        {
          label: `Daily max (${unit})`,
          data: maxVals,
          borderColor: tc('#fb923c'),
          backgroundColor: tc('rgba(251,146,60,0.08)'),
          borderDash: [3, 3],
          borderWidth: 1.5,
          pointRadius: 0,
          fill: false,
          tension: 0.3,
          spanGaps: true,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: { grid: { color: tc('rgba(255,255,255,0.06)') }, ticks: { color: tc('#8892a4') } },
        y: {
          title: { display: true, text: unit, color: tc('#8892a4') },
          grid: { color: tc('rgba(255,255,255,0.06)') },
          ticks: { color: tc('#8892a4') },
        },
      },
      plugins: {
        legend: { display: true, labels: { color: tc('#8892a4') } },
        tooltip: { mode: 'index', intersect: false },
      },
    },
    plugins: [optimalBand],
  });
}

async function loadPollenChart() {
  const ctx = document.getElementById('environment-pollen-chart');
  if (!ctx) return;
  const today = new Date();
  const pad = d => localDateStr(d);
  const s = new Date(today); s.setDate(today.getDate() - 3);
  const e = new Date(today); e.setDate(today.getDate() + 5);
  const params = new URLSearchParams({ start: pad(s), end: pad(e) });
  addUserParam(params);
  const epoch = loadEpoch;
  try {
    const res = await fetch(`/api/environment?${params.toString()}`);
    if (!res.ok) return;
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    if (!data.available || !data.entries?.length) return;
    renderPollenChart(data.entries);
  } catch (err) {
    console.error('Pollen chart load failed:', err);
  }
}

function renderPollenChart(entries) {
  const ctx = document.getElementById('environment-pollen-chart');
  if (!ctx) return;
  if (envPollenChart) envPollenChart.destroy();

  const todayStr = localDateStr(new Date());
  const labels = entries.map(e => (e.date || '').slice(5));
  const todayLabel = todayStr.slice(5);
  const todayIdx = labels.indexOf(todayLabel);

  const species = [
    { key: 'pollen_grass',   label: 'Grass',   color: tc('#4ade80') },
    { key: 'pollen_birch',   label: 'Birch',   color: tc('#38bdf8') },
    { key: 'pollen_alder',   label: 'Alder',   color: tc('#fb923c') },
    { key: 'pollen_olive',   label: 'Olive',   color: tc('#c084fc') },
    { key: 'pollen_mugwort', label: 'Mugwort', color: tc('#fbbf24') },
    { key: 'pollen_ragweed', label: 'Ragweed', color: tc('#f43f5e') },
  ];

  // Only render species that have at least one non-zero reading.
  const active = species.filter(s => entries.some(e => e[s.key] != null && e[s.key] > 0));

  const datasets = active.map(s => ({
    label: s.label,
    data: entries.map(e => e[s.key] ?? null),
    borderColor: s.color,
    backgroundColor: s.color + '28',
    fill: true,
    tension: 0.35,
    pointRadius: 3,
    pointHoverRadius: 5,
    borderWidth: 2,
  }));

  // Traffic-light background bands. Applied to daily-PEAK pollen (the fetcher
  // stores the daily max per species, matching how Google/CAMS report an index).
  // Bands approximate the CAMS grass-pollen risk levels, broadly applicable
  // across species for relative comparison. Low < 10, Moderate 10–50, High > 50 grains/m³.
  const BANDS = [
    { lo: 50,  hi: Infinity, color: tc('rgba(239,68,68,0.10)'),   label: 'High',     badge: tc('#ef4444') },
    { lo: 10,  hi: 50,       color: tc('rgba(234,179,8,0.10)'),   label: 'Moderate', badge: tc('#eab308') },
    { lo: 0,   hi: 10,       color: tc('rgba(34,197,94,0.07)'),   label: 'Low',      badge: tc('#22c55e') },
  ];
  const trafficBands = {
    id: 'pollenBands',
    beforeDraw(chart) {
      const { ctx: c, scales: { x, y }, chartArea } = chart;
      for (const { lo, hi, color } of BANDS) {
        const yTop = y.getPixelForValue(Math.min(hi, y.max + 1));
        const yBot = y.getPixelForValue(lo);
        const top  = Math.max(yTop, chartArea.top);
        const bot  = Math.min(yBot, chartArea.bottom);
        if (bot <= top) continue;
        c.save();
        c.fillStyle = color;
        c.fillRect(chartArea.left, top, chartArea.width, bot - top);
        c.restore();
      }
    },
  };

  // Populate the traffic-light status badges above the chart.
  const statusEl = document.getElementById('pollen-status');
  if (statusEl) {
    const todayEntry = entries.find(e => (e.date || '').slice(0, 10) === todayStr) || entries[entries.length - 1];
    const badges = active.map(s => {
      const val = todayEntry ? (todayEntry[s.key] ?? 0) : 0;
      const band = BANDS.find(b => val >= b.lo && val < b.hi) || BANDS[BANDS.length - 1];
      return `<span style="background:${band.badge}22;border:1px solid ${band.badge};color:${band.badge};border-radius:4px;padding:2px 7px;font-weight:600;">${s.label}: ${band.label} (${val.toFixed(1)})</span>`;
    });
    statusEl.innerHTML = badges.join('') || '';
  }

  // Inline plugins: shaded forecast region + "Today" dashed line.
  const forecastBg = {
    id: 'pollenForecastBg',
    beforeDraw(chart) {
      if (todayIdx < 0) return;
      const { ctx: c, scales: { x, y }, chartArea } = chart;
      const xStart = x.getPixelForValue(todayIdx + 0.5);
      c.save();
      c.fillStyle = tc('rgba(255,255,255,0.04)');
      c.fillRect(xStart, chartArea.top, chartArea.right - xStart, chartArea.height);
      c.restore();
    },
  };
  const todayLine = {
    id: 'pollenTodayLine',
    afterDraw(chart) {
      if (todayIdx < 0) return;
      const { ctx: c, scales: { x, y } } = chart;
      const xPos = x.getPixelForValue(todayIdx);
      c.save();
      c.strokeStyle = tc('rgba(255,255,255,0.4)');
      c.lineWidth = 1.5;
      c.setLineDash([4, 4]);
      c.beginPath();
      c.moveTo(xPos, y.top);
      c.lineTo(xPos, y.bottom);
      c.stroke();
      c.fillStyle = tc('rgba(255,255,255,0.45)');
      c.font = '11px sans-serif';
      c.fillText('Today', xPos + 5, y.top + 14);
      c.restore();
    },
  };

  envPollenChart = new Chart(ctx, {
    type: 'line',
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: { grid: { color: tc('rgba(255,255,255,0.06)') } },
        y: {
          title: { display: true, text: 'grains/m³' },
          beginAtZero: true,
          grid: { color: tc('rgba(255,255,255,0.06)') },
        },
      },
      plugins: {
        legend: { display: true },
        tooltip: { mode: 'index', intersect: false },
      },
    },
    plugins: [trafficBands, forecastBg, todayLine],
  });
}

// ---- Environment ↔ Recovery overlay (Buekers 2023, Niu 2020, Cokorudy 2024) ----
let envRecoveryChart = null;

async function loadEnvironmentRecovery(start, end) {
  const epoch = loadEpoch;
  const section = document.getElementById('env-recovery-section');
  if (!section) return;
  try {
    const params = new URLSearchParams();
    if (start) params.set('start', start);
    if (end) params.set('end', end);
    addUserParam(params);
    const res = await fetch(`/api/environment/recovery?${params.toString()}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    if (!data.available || !data.entries?.length) {
      section.style.display = 'none';
      return;
    }
    section.style.display = '';
    renderEnvironmentRecovery(data);
  } catch (e) {
    console.error('Environment-recovery load failed:', e);
    section.style.display = 'none';
  }
}

function renderEnvironmentRecovery(data) {
  const entries = data.entries || [];
  const labels = entries.map(e => (e.date || '').slice(5));
  const ctx = document.getElementById('env-recovery-chart');
  if (!ctx) return;
  if (envRecoveryChart) envRecoveryChart.destroy();

  // Two y-axes: y (physiological — bpm / ms / br/min / score) and
  // y1 (environmental — °C / AQI / µg/m³ / grains/m³). Pollen is plotted
  // shifted +1 day relative to the date label so it aligns visually with
  // the next-day RHR effect from Buekers 2023.
  const pollenShifted = entries.map((_, i) => i === 0 ? null : entries[i - 1]?.pollen_peak ?? null);

  envRecoveryChart = new Chart(ctx, {
    data: {
      labels,
      datasets: [
        // Physiology (left axis)
        { type: 'line', label: 'RHR (bpm)',           data: entries.map(e => e.restingHeartRate),         borderColor: tc('#ef4444'), backgroundColor: tc('rgba(239,68,68,0.12)'),  tension: 0.3, yAxisID: 'y',  pointRadius: 2 },
        { type: 'line', label: 'Overnight HRV (ms)',  data: entries.map(e => e.avgOvernightHrv),          borderColor: tc('#10b981'), backgroundColor: tc('rgba(16,185,129,0.12)'), tension: 0.3, yAxisID: 'y',  pointRadius: 2 },
        { type: 'line', label: 'Respiration (br/min)', data: entries.map(e => e.averageRespirationValue), borderColor: tc('#0ea5e9'), backgroundColor: tc('rgba(14,165,233,0.12)'), tension: 0.3, yAxisID: 'y',  pointRadius: 2 },
        // Environment (right axis), drawn lighter / dashed so the eye groups them
        { type: 'line', label: 'Apparent T max (°C)',  data: entries.map(e => e.apparent_temp_max_c),     borderColor: tc('#f97316'), borderDash: [4, 4], pointRadius: 0, tension: 0.3, yAxisID: 'y1' },
        { type: 'line', label: 'European AQI',         data: entries.map(e => e.european_aqi),            borderColor: tc('#a855f7'), borderDash: [4, 4], pointRadius: 0, tension: 0.3, yAxisID: 'y1' },
        { type: 'line', label: 'PM2.5 (µg/m³)',        data: entries.map(e => e.pm25),                    borderColor: tc('#f59e0b'), borderDash: [4, 4], pointRadius: 0, tension: 0.3, yAxisID: 'y1' },
        { type: 'line', label: 'Pollen peak (lag-1, grains/m³)', data: pollenShifted,                     borderColor: tc('#22c55e'), borderDash: [2, 4], pointRadius: 0, tension: 0.3, yAxisID: 'y1' },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        y:  { title: { display: true, text: 'Physiology' } },
        y1: { position: 'right', title: { display: true, text: 'Environment' }, grid: { drawOnChartArea: false }, beginAtZero: true },
      },
    },
  });

  // Correlation table — group by driver, one row per recovery marker.
  const corrEl = document.getElementById('env-recovery-correlations');
  if (corrEl) {
    const cors = data.correlations || [];
    if (!cors.length) {
      corrEl.innerHTML = '';
    } else {
      const driverLabels = {
        apparent_temp_max_c: 'Apparent T max',
        european_aqi:        'European AQI',
        pm25:                'PM2.5',
        pollen_peak_lag1:    'Pollen peak (next-day)',
      };
      const markerLabels = {
        restingHeartRate:        'RHR',
        avgOvernightHrv:         'HRV',
        averageRespirationValue: 'Respiration',
        sleepScore:              'Sleep score',
      };
      const drivers = Array.from(new Set(cors.map(c => c.driver)));
      const markers = Array.from(new Set(cors.map(c => c.marker)));

      const fmtR = (r) => {
        if (r === null || r === undefined) return '<span class="muted">—</span>';
        const cls = Math.abs(r) >= 0.4 ? 'corr-strong'
                  : Math.abs(r) >= 0.2 ? 'corr-moderate'
                  : 'corr-weak';
        return `<span class="${cls}">${r >= 0 ? '+' : ''}${r.toFixed(2)}</span>`;
      };

      let html = '<table class="env-corr-table"><thead><tr><th>Driver (lag)</th>';
      for (const m of markers) html += `<th>${markerLabels[m] || m}</th>`;
      html += '<th>N</th></tr></thead><tbody>';
      for (const d of drivers) {
        const rowCors = cors.filter(c => c.driver === d);
        const lag = rowCors[0]?.lag || '';
        const nMax = Math.max(...rowCors.map(c => c.n || 0));
        html += `<tr><td><b>${driverLabels[d] || d}</b> <span class="muted small">(${lag})</span></td>`;
        for (const m of markers) {
          const cell = rowCors.find(c => c.marker === m);
          html += `<td>${corrCell(cell)}</td>`;
        }
        html += `<td class="muted">${nMax}</td></tr>`;
      }
      html += '</tbody></table>';
      corrEl.innerHTML = html;
    }
  }

  const notesEl = document.getElementById('env-recovery-notes');
  if (notesEl) notesEl.textContent = data.notes || '';
}

// ---------------------------------------------------------------------------
// Behavior × environment cross-tab (allergy/pollen, asthma/AQ)
// ---------------------------------------------------------------------------
const _behaviorEnvCharts = {};

async function loadBehaviorEnvironment(key, behavior, drivers, start, end) {
  const section = document.getElementById(`${key === 'allergy' ? 'allergy-pollen' : 'asthma-aq'}-section`);
  if (!section) return;
  const params = new URLSearchParams({
    behavior, drivers: drivers.join(','),
  });
  if (start) params.set('start', start);
  if (end)   params.set('end', end);
  addUserParam(params);
  const epoch = loadEpoch;
  try {
    const res = await fetch(`/api/behavior-environment?${params.toString()}`);
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    if (!res.ok) { section.style.display = 'none'; return; }
    const data = await res.json();
    if (epoch !== loadEpoch) return;
    if (!data.available || !data.entries?.length || data.n_logged === 0) {
      section.style.display = 'none';
      return;
    }
    section.style.display = '';
    renderBehaviorEnvironment(key, data, drivers);
  } catch (e) {
    console.error(`Behavior×env load failed for ${behavior}:`, e);
    section.style.display = 'none';
  }
}

function renderBehaviorEnvironment(key, data, drivers) {
  const canvasId = key === 'allergy' ? 'allergy-pollen-chart' : 'asthma-aq-chart';
  const deltasId = key === 'allergy' ? 'allergy-pollen-deltas' : 'asthma-aq-deltas';
  const ctx = document.getElementById(canvasId);
  if (!ctx) return;
  if (_behaviorEnvCharts[key]) _behaviorEnvCharts[key].destroy();

  const labels = data.entries.map(e => (e.date || '').slice(5));
  // Stack pollen / AQ drivers as bars; highlight logged days with a dot overlay on RHR
  const palette = [tc('#fbbf24'),tc('#a78bfa'),tc('#f87171'),tc('#22d3ee'),tc('#34d399'),tc('#fb923c'),tc('#4f9cf9')];
  const driverSets = drivers.map((d, i) => ({
    label: entityLabel(`env_${d}`) || d,
    data: data.entries.map(e => e[d] ?? null),
    backgroundColor: palette[i % palette.length] + 'cc',
    borderColor: palette[i % palette.length],
    borderWidth: 1,
    stack: 'env',
    type: 'bar',
    yAxisID: 'y',
  }));
  const rhrSet = {
    label: 'RHR (logged day = filled)',
    data: data.entries.map(e => e.restingHeartRate ?? null),
    borderColor: tc('#fff'),
    backgroundColor: data.entries.map(e => e.logged ? tc('#f87171') : tc('rgba(255,255,255,0.15)')),
    pointBackgroundColor: data.entries.map(e => e.logged ? tc('#f87171') : tc('rgba(255,255,255,0.25)')),
    pointBorderColor: data.entries.map(e => e.logged ? tc('#f87171') : tc('#888')),
    pointRadius: data.entries.map(e => e.logged ? 5 : 3),
    type: 'line',
    yAxisID: 'y2',
    tension: 0.2,
    spanGaps: true,
    fill: false,
  };

  _behaviorEnvCharts[key] = new Chart(ctx, {
    type: 'bar',
    data: { labels, datasets: [...driverSets, rhrSet] },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: { stacked: true, grid: { color: tc('rgba(255,255,255,0.06)') }, ticks: { color: tc('#8892a4') } },
        y: { stacked: true, position: 'left', grid: { color: tc('rgba(255,255,255,0.06)') }, ticks: { color: tc('#8892a4') }, title: { display: true, text: 'Environment driver', color: tc('#8892a4') } },
        y2: { position: 'right', grid: { drawOnChartArea: false }, ticks: { color: tc('#f87171') }, title: { display: true, text: 'RHR (bpm)', color: tc('#f87171') } },
      },
      plugins: {
        legend: { labels: { color: tc('#8892a4') } },
        tooltip: { mode: 'index', intersect: false },
      },
    },
  });

  // Deltas table
  const el = document.getElementById(deltasId);
  if (el) {
    const d = data.deltas || {};
    const markers = [
      ['restingHeartRate', 'RHR (bpm)'],
      ['avgOvernightHrv', 'HRV (ms)'],
      ['averageRespirationValue', 'Resp (rpm)'],
      ['sleepScore', 'Sleep score'],
    ];
    let html = `<div class="muted small">On-day mean vs off-day mean — n=${data.n_logged} logged, ${data.n_unlogged} unlogged</div>`;
    html += '<table class="env-corr-table"><thead><tr><th>Marker</th><th>On</th><th>Off</th><th>Δ</th></tr></thead><tbody>';
    for (const [k, label] of markers) {
      const row = d[k] || {};
      const sign = row.delta == null ? '' : (row.delta > 0 ? '↑' : (row.delta < 0 ? '↓' : ''));
      const color = row.delta == null ? '' : (
        (k === 'restingHeartRate' || k === 'averageRespirationValue') ?
          (row.delta > 0 ? tc('#f87171') : tc('#34d399')) :
          (row.delta > 0 ? tc('#34d399') : tc('#f87171'))
      );
      html += `<tr><td>${label}</td><td>${row.on ?? '—'}</td><td>${row.off ?? '—'}</td><td style="color:${color}">${sign} ${row.delta ?? '—'}</td></tr>`;
    }
    html += '</tbody></table>';
    el.innerHTML = html;
  }
}

// ---------------------------------------------------------------------------
// Bedroom temp × sleep overlay
// ---------------------------------------------------------------------------
let bedroomSleepChart = null;

async function loadBedroomSleep(start, end) {
  const section = document.getElementById('bedroom-sleep-section');
  if (!section) return;
  const params = new URLSearchParams();
  if (start) params.set('start', start);
  if (end)   params.set('end', end);
  addUserParam(params);
  const epoch = loadEpoch;
  try {
    const res = await fetch(`/api/bedroom-temp-sleep?${params.toString()}`);
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    if (!res.ok) { section.style.display = 'none'; return; }
    const data = await res.json();
    if (epoch !== loadEpoch) return;
    if (!data.available || !data.entries?.length) { section.style.display = 'none'; return; }
    // Overnight bedroom temp depends on the HA sensor logging samples between
    // 22:00–08:00. Home Assistant's recorder only retains recent detailed
    // history, so most days have a single daytime reading and no overnight
    // value — collapsing the chart to a meaningless flat micro-range. Hide the
    // section until there are enough real overnight points to plot a trend.
    const overnightPts = data.entries.filter(e => e.bedroom_overnight_c != null).length;
    if (overnightPts < 3) { section.style.display = 'none'; return; }
    section.style.display = '';
    renderBedroomSleep(data);
  } catch (e) {
    console.error('Bedroom-sleep load failed:', e);
    section.style.display = 'none';
  }
}

function renderBedroomSleep(data) {
  const ctx = document.getElementById('bedroom-sleep-chart');
  if (!ctx) return;
  if (bedroomSleepChart) bedroomSleepChart.destroy();

  const labels = data.entries.map(e => (e.date || '').slice(5));
  bedroomSleepChart = new Chart(ctx, {
    type: 'line',
    data: {
      labels,
      datasets: [
        {
          label: 'Bedroom overnight (°C)',
          data: data.entries.map(e => e.bedroom_overnight_c ?? null),
          borderColor: tc('#a78bfa'),
          backgroundColor: tc('rgba(167,139,250,0.12)'),
          yAxisID: 'y',
          tension: 0.3,
          spanGaps: true,
          fill: true,
        },
        {
          label: 'Sleep score',
          data: data.entries.map(e => e.sleepScore ?? null),
          borderColor: tc('#34d399'),
          yAxisID: 'y2',
          tension: 0.3,
          spanGaps: true,
          fill: false,
        },
        {
          label: 'Overnight HRV (ms)',
          data: data.entries.map(e => e.avgOvernightHrv ?? null),
          borderColor: tc('#22d3ee'),
          yAxisID: 'y3',
          tension: 0.3,
          spanGaps: true,
          fill: false,
          hidden: false,
          borderDash: [4, 4],
        },
        {
          label: 'Awake count',
          data: data.entries.map(e => e.awakeCount ?? null),
          borderColor: tc('#fbbf24'),
          yAxisID: 'y4',
          tension: 0.3,
          spanGaps: true,
          fill: false,
          hidden: true,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      scales: {
        x: { grid: { color: tc('rgba(255,255,255,0.06)') }, ticks: { color: tc('#8892a4') } },
        y:  { position: 'left',  ticks: { color: tc('#a78bfa') }, title: { display: true, text: 'Bedroom T (°C)', color: tc('#a78bfa') }, grid: { color: tc('rgba(255,255,255,0.06)') } },
        y2: { position: 'right', ticks: { color: tc('#34d399') }, title: { display: true, text: 'Sleep score', color: tc('#34d399') }, grid: { drawOnChartArea: false } },
        y3: { display: false },
        y4: { display: false },
      },
      plugins: {
        legend: { labels: { color: tc('#8892a4') } },
        tooltip: { mode: 'index', intersect: false },
      },
    },
  });

  // Correlation table
  const el = document.getElementById('bedroom-sleep-correlations');
  if (el) {
    const drivers = ['bedroom_overnight_c', 'bedroom_mean_c'];
    const markers = ['sleepScore', 'avgOvernightHrv', 'awakeCount', 'restingHeartRate'];
    const labelMap = {
      bedroom_overnight_c: 'Overnight (°C)',
      bedroom_mean_c: 'All-day mean (°C)',
      sleepScore: 'Sleep score',
      avgOvernightHrv: 'HRV',
      awakeCount: 'Awakenings',
      restingHeartRate: 'RHR',
    };
    let html = '<table class="env-corr-table"><thead><tr><th>Driver</th>';
    for (const m of markers) html += `<th>${labelMap[m]}</th>`;
    html += '<th>n</th></tr></thead><tbody>';
    const fmtR = v => (v == null) ? '—' : `<span style="color:${Math.abs(v)>0.4?tc('#fbbf24'):(Math.abs(v)>0.2?tc('#a78bfa'):tc('#8892a4'))}">${v.toFixed(2)}</span>`;
    for (const d of drivers) {
      const rowCors = (data.correlations || []).filter(c => c.driver === d);
      const nMax = Math.max(0, ...rowCors.map(c => c.n || 0));
      html += `<tr><td><b>${labelMap[d]}</b></td>`;
      for (const m of markers) {
        const cell = rowCors.find(c => c.marker === m);
        html += `<td>${corrCell(cell)}</td>`;
      }
      html += `<td class="muted">${nMax}</td></tr>`;
    }
    html += '</tbody></table>';
    if (data.notes) html += `<p class="muted small">${escapeHtml(data.notes)}</p>`;
    el.innerHTML = html;
  }
}

// ---------------------------------------------------------------------------
// Behavior root-cause (migraine 48h confounders)
// ---------------------------------------------------------------------------
async function loadBehaviorRootCause(key, behavior, lookbackHours, start, end) {
  const section = document.getElementById(`${key}-root-cause-section`);
  if (!section) return;
  const params = new URLSearchParams({ behavior, lookback_hours: String(lookbackHours) });
  if (start) params.set('start', start);
  if (end)   params.set('end', end);
  addUserParam(params);
  const epoch = loadEpoch;
  try {
    const res = await fetch(`/api/behavior-root-cause?${params.toString()}`);
    if (epoch !== loadEpoch) return; // stale — a newer load owns the UI
    if (!res.ok) { section.style.display = 'none'; return; }
    const data = await res.json();
    if (epoch !== loadEpoch) return;
    if (!data.available || !data.events?.length) { section.style.display = 'none'; return; }
    section.style.display = '';
    renderBehaviorRootCause(key, data);
  } catch (e) {
    console.error(`Root-cause load failed for ${behavior}:`, e);
    section.style.display = 'none';
  }
}

function renderBehaviorRootCause(key, data) {
  const el = document.getElementById(`${key}-root-cause`);
  if (!el) return;
  let html = `<div class="muted small">${data.events.length} logged event(s) · ${data.lookback_hours}h lookback</div>`;
  for (const ev of data.events) {
    const prior = (ev.prior_behaviors || []).map(b => `<li>${escapeHtml(b)}</li>`).join('');
    const same  = (ev.same_day_behaviors || []).map(b => `<li>${escapeHtml(b)}</li>`).join('');
    const env = ev.env || {};
    const envBits = [];
    if (env.apparent_temp_max_c != null) envBits.push(`Apparent T: ${env.apparent_temp_max_c}°C`);
    if (env.european_aqi != null) envBits.push(`EU AQI: ${env.european_aqi}`);
    if (env.pm25 != null) envBits.push(`PM2.5: ${env.pm25}`);
    if (env.humidity_mean != null) envBits.push(`Humidity: ${env.humidity_mean}%`);
    if (env.precipitation_mm != null) envBits.push(`Precip: ${env.precipitation_mm}mm`);
    const rec = ev.recovery_today || {};
    const recPrev = ev.recovery_prev_day || {};
    const recBits = [];
    if (rec.restingHeartRate != null) recBits.push(`RHR ${rec.restingHeartRate}${recPrev.restingHeartRate != null ? ` (prev ${recPrev.restingHeartRate})` : ''}`);
    if (rec.avgOvernightHrv != null)  recBits.push(`HRV ${rec.avgOvernightHrv}${recPrev.avgOvernightHrv != null ? ` (prev ${recPrev.avgOvernightHrv})` : ''}`);
    if (rec.sleepScore != null)       recBits.push(`Sleep ${rec.sleepScore}${recPrev.sleepScore != null ? ` (prev ${recPrev.sleepScore})` : ''}`);

    html += `
      <details class="root-cause-event" open>
        <summary><b>${escapeHtml(ev.date)}</b></summary>
        <div class="root-cause-grid">
          <div><h4>Prior 48h behaviors</h4>${prior ? `<ul>${prior}</ul>` : '<em class="muted">None logged</em>'}</div>
          <div><h4>Same-day behaviors</h4>${same ? `<ul>${same}</ul>` : '<em class="muted">None logged</em>'}</div>
          <div><h4>Environment</h4>${envBits.length ? `<ul>${envBits.map(b => `<li>${escapeHtml(b)}</li>`).join('')}</ul>` : '<em class="muted">No env data</em>'}</div>
          <div><h4>Recovery</h4>${recBits.length ? `<ul>${recBits.map(b => `<li>${escapeHtml(b)}</li>`).join('')}</ul>` : '<em class="muted">No data</em>'}</div>
        </div>
      </details>
    `;
  }
  el.innerHTML = html;
}

// ============================================
// Journal (user-authored daily notes)
// ============================================
let _journalInit = false;

function journalToday() {
  return localDateStr(new Date());
}

function ensureJournalTab() {
  if (!_journalInit) {
    const dateEl = document.getElementById('journal-date');
    if (dateEl) {
      dateEl.value = journalToday();
      dateEl.addEventListener('change', () => {
        loadJournalNote(dateEl.value);
        syncCalendarToDate(dateEl.value); // jump the calendar to the picked month
      });
    }
    document.getElementById('journal-save')?.addEventListener('click', saveJournalNote);
    document.getElementById('journal-delete')?.addEventListener('click', clearJournalNote);
    document.getElementById('weighin-submit')?.addEventListener('click', submitWeighIn);
    document.getElementById('weighin-scan-btn')?.addEventListener('click', scanScale);
    initWeighInProfile();
    initWeighInTimestamp();
    initScaleDebugCapture();
    initJournalCalendarNav();
    _journalInit = true;
  }
  const dateEl = document.getElementById('journal-date');
  if (dateEl) loadJournalNote(dateEl.value);
  loadJournalRecent();
  renderJournalCalendar();
  if (localStorage.getItem('journal-subtab') === 'food') loadFood();
  if (localStorage.getItem('journal-subtab') === 'myday') loadMyDay();
}

function journalSetStatus(msg, isError) {
  const el = document.getElementById('journal-status');
  if (!el) return;
  el.textContent = msg || '';
  el.style.color = isError ? 'var(--red, #c0392b)' : 'var(--muted, #888)';
  if (msg && !isError) {
    setTimeout(() => { if (el.textContent === msg) el.textContent = ''; }, 2500);
  }
}

// ---- Supplements (one-tap Morning / Night sets on the Daily Note tab) ----
const SUPP_DEFAULT_SETS = {
  morning: ['Creatine', 'Vitamin D', 'Electrolytes'],
  night: ['Magnesium'],
};
const SUPP_PAST_TIMES = { morning: '08:00', night: '22:00' };
let _suppEntries = [];
let _suppDate = null;

function _suppSetsKey() { return `supp-sets:${activeUser}`; }

function _suppSets() {
  try {
    const saved = JSON.parse(localStorage.getItem(_suppSetsKey()) || 'null');
    if (saved && Array.isArray(saved.morning) && Array.isArray(saved.night)) return saved;
  } catch (e) { /* fall through to defaults */ }
  return SUPP_DEFAULT_SETS;
}

function _suppStatus(msg, isError = false) {
  const el = document.getElementById('supp-status');
  if (!el) return;
  el.textContent = msg || '';
  el.style.color = isError ? 'var(--red, #c0392b)' : 'var(--muted, #888)';
  if (msg && !isError) setTimeout(() => { if (el.textContent === msg) el.textContent = ''; }, 2500);
}

// Today → now; a past date (picked in the note's date field) → a sensible
// default time for the set, so a forgotten evening can still be logged.
function _suppTakenAt(kind) {
  const date = _suppDate || journalToday();
  if (date === journalToday()) return _localNowInput();
  return `${date}T${SUPP_PAST_TIMES[kind] || '12:00'}`;
}

async function loadSupplements(date) {
  if (!document.getElementById('supp-card') || !date) return;
  _suppDate = date;
  try {
    const res = await fetch(withUser(`/api/supplements?start=${date}&end=${date}`), { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (_suppDate !== date) return; // a newer date was picked meanwhile
    _suppEntries = data.supplements || [];
  } catch (e) {
    _suppEntries = [];
    _suppStatus('Could not load supplements', true);
  }
  renderSupplements();
}

function renderSupplements() {
  const sets = _suppSets();
  const takenBy = {};
  for (const e of _suppEntries) takenBy[e.name.toLowerCase()] = e; // latest wins
  for (const kind of ['morning', 'night']) {
    const btn = document.querySelector(`.supp-preset[data-preset="${kind}"]`);
    const sub = document.getElementById(`supp-sub-${kind}`);
    if (!btn || !sub) continue;
    const names = sets[kind] || [];
    const taken = names.filter(n => takenBy[n.toLowerCase()]);
    const done = names.length > 0 && taken.length === names.length;
    btn.classList.toggle('done', done);
    btn.setAttribute('aria-pressed', done ? 'true' : 'false');
    if (!names.length) sub.textContent = 'Tap Edit to add';
    else if (done) sub.textContent = `✓ Logged ${taken.map(n => takenBy[n.toLowerCase()].taken_at).sort().pop().slice(11, 16)}`;
    else sub.textContent = names.join(' · ');
  }
  const chips = document.getElementById('supp-chips');
  if (!chips) return;
  const all = [];
  for (const n of [...(sets.morning || []), ...(sets.night || []), ..._suppEntries.map(e => e.name)]) {
    if (!all.some(x => x.toLowerCase() === n.toLowerCase())) all.push(n);
  }
  chips.innerHTML = all.map(n => {
    const t = takenBy[n.toLowerCase()];
    return t
      ? `<span class="meal-chip supp-chip taken">✓ ${escapeHtml(n)} <small>${escapeHtml(t.taken_at.slice(11, 16))}</small>` +
        `<button type="button" class="supp-undo" data-id="${t.id}" aria-label="Undo ${escapeHtml(n)}" title="Undo">✕</button></span>`
      : `<button type="button" class="meal-chip supp-chip" data-name="${escapeHtml(n)}" title="Log ${escapeHtml(n)} now">+ ${escapeHtml(n)}</button>`;
  }).join('');
}

async function logSupplements(names, kind) {
  if (!names.length) return;
  try {
    const res = await fetch('/api/supplements', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user: activeUser, names, taken_at: _suppTakenAt(kind) }),
    });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
    _suppStatus(names.length > 1 ? `Logged ${names.length} supplements` : `Logged ${names[0]}`);
    await loadSupplements(_suppDate);
  } catch (e) {
    _suppStatus(`Could not log: ${e.message}`, true);
  }
}

async function undoSupplement(id) {
  try {
    const res = await fetch(withUser(`/api/supplements/${id}`), { method: 'DELETE' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    _suppStatus('Removed');
    await loadSupplements(_suppDate);
  } catch (e) {
    _suppStatus('Could not remove', true);
  }
}

(function initSupplements() {
  const card = document.getElementById('supp-card');
  if (!card) return;
  card.querySelectorAll('.supp-preset').forEach(btn => {
    btn.addEventListener('click', () => {
      const kind = btn.dataset.preset;
      const taken = new Set(_suppEntries.map(e => e.name.toLowerCase()));
      // Only what's not logged yet, so a second tap never double-logs.
      const todo = (_suppSets()[kind] || []).filter(n => !taken.has(n.toLowerCase()));
      if (!todo.length) { _suppStatus('Already logged — tap ✕ on a chip to undo'); return; }
      logSupplements(todo, kind);
    });
  });
  document.getElementById('supp-chips')?.addEventListener('click', ev => {
    const undo = ev.target.closest('.supp-undo');
    if (undo) { undoSupplement(undo.dataset.id); return; }
    const chip = ev.target.closest('button.supp-chip[data-name]');
    if (chip) {
      const sets = _suppSets();
      const kind = (sets.night || []).some(n => n.toLowerCase() === chip.dataset.name.toLowerCase()) ? 'night' : 'morning';
      logSupplements([chip.dataset.name], kind);
    }
  });
  const toggle = document.getElementById('supp-edit-toggle');
  const edit = document.getElementById('supp-edit');
  toggle?.addEventListener('click', () => {
    const open = edit.hidden;
    edit.hidden = !open;
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    toggle.textContent = open ? 'Done' : 'Edit';
    if (open) {
      const sets = _suppSets();
      document.getElementById('supp-edit-morning').value = (sets.morning || []).join(', ');
      document.getElementById('supp-edit-night').value = (sets.night || []).join(', ');
    }
  });
  document.getElementById('supp-edit-save')?.addEventListener('click', () => {
    const parse = id => (document.getElementById(id).value || '')
      .split(',').map(x => x.trim()).filter(Boolean).slice(0, 12);
    localStorage.setItem(_suppSetsKey(), JSON.stringify({
      morning: parse('supp-edit-morning'), night: parse('supp-edit-night'),
    }));
    edit.hidden = true;
    toggle.setAttribute('aria-expanded', 'false');
    toggle.textContent = 'Edit';
    _suppStatus('Sets saved');
    renderSupplements();
  });
})();

async function loadJournalNote(date) {
  const ta = document.getElementById('journal-text');
  loadSupplements(date);
  if (!ta || !date) return;
  try {
    const res = await fetch(withUser(`/api/notes?start=${date}&end=${date}`), { cache: 'no-store' });
    const data = await res.json();
    ta.value = (data.entries && data.entries[date]) || '';
  } catch (e) {
    journalSetStatus('Could not load note', true);
  }
}

async function saveJournalNote() {
  const date = document.getElementById('journal-date')?.value;
  const note = document.getElementById('journal-text')?.value || '';
  if (!date) { journalSetStatus('Pick a date first', true); return; }
  try {
    const res = await fetch('/api/notes', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user: activeUser, date, note }),
    });
    const data = await res.json();
    journalSetStatus(data.deleted ? 'Note cleared' : 'Saved', false);
    loadJournalRecent();
    renderJournalCalendar(); // reflect the new/removed note marker
  } catch (e) {
    journalSetStatus('Save failed', true);
  }
}

async function clearJournalNote() {
  const ta = document.getElementById('journal-text');
  if (ta) ta.value = '';
  await saveJournalNote();
}

// ---- Manual weigh-in → Garmin Connect upload ----

function initWeighInTimestamp() {
  const el = document.getElementById('wi-timestamp');
  if (!el) return;
  const now = new Date();
  now.setMinutes(now.getMinutes() - now.getTimezoneOffset()); // local, not UTC
  el.value = now.toISOString().slice(0, 16);
}

function weighInSetStatus(msg, isError) {
  const el = document.getElementById('weighin-status');
  if (!el) return;
  el.textContent = msg || '';
  el.style.color = isError ? 'var(--red, #c0392b)' : 'var(--muted, #888)';
}

function _wiNum(id) {
  const raw = document.getElementById(id)?.value ?? '';
  if (raw.trim() === '') return null;
  const n = Number(raw);
  return Number.isFinite(n) ? n : null;
}

// ---- BLE scale scan (Web Bluetooth) ----
// The browser is a dumb BLE pipe: it fetches the adapter descriptor from
// GET /api/scale/adapters, connects, runs the handshake the descriptor
// asks for, and relays every notification frame to POST /api/scale/frames
// as hex. All protocol knowledge (GATT UUIDs, handshake bytes, frame
// layout) and all body-composition maths live server-side in
// garmin_insights/scales/ — nothing here decodes a byte.

function _profileKey() { return `weighin-profile:${activeUser || 'default'}`; }

// Server-configured profile (HEIGHT_CM / BIRTH_DATE in users/<id>.env) fills
// any empty field; a value the user typed (persisted in localStorage) wins.
function prefillWeighInProfile() {
  const h = document.getElementById('wi-height');
  const a = document.getElementById('wi-age');
  if (h && !h.value && userProfileHeight) h.value = userProfileHeight;
  if (a && !a.value && userProfileAge != null) a.value = userProfileAge;
}

// (Re)load the scan-profile fields for the CURRENT active user. Assignments
// are unconditional: on a user switch, the previous user's height/age/sex
// must never linger — the sex term alone shifts the computed body fat by
// ~10 points, and the result uploads to the new user's real Garmin account.
function loadWeighInProfileFields() {
  const h = document.getElementById('wi-height');
  const a = document.getElementById('wi-age');
  const s = document.getElementById('wi-sex');
  if (!h && !a && !s) return; // Journal tab not built yet
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(_profileKey()) || '{}'); } catch { /* ignore */ }
  if (h) h.value = saved.height || '';
  if (a) a.value = saved.age || '';
  if (s) s.value = saved.sex || (userBiologicalSex === 'female' ? 'female' : 'male');
  prefillWeighInProfile();
}

function initWeighInProfile() {
  loadWeighInProfileFields();
  const h = document.getElementById('wi-height');
  const a = document.getElementById('wi-age');
  const s = document.getElementById('wi-sex');
  for (const el of [h, a, s]) {
    el?.addEventListener('change', () => {
      localStorage.setItem(_profileKey(), JSON.stringify({
        height: h?.value || '', age: a?.value || '', sex: s?.value || '',
      }));
    });
  }
}

// Full scan readout. Garmin Connect only stores a subset, so anything it has
// no field for is shown and kept locally rather than quietly dropped.
const _SCAN_ROWS = [
  ['Weight', m => m.weight_kg, 'kg', 2, false],
  ['BMI', m => m.bmi, '', 1, false],
  ['Body fat', m => m.body_fat_pct, '%', 1, false],
  ['Fat mass', (m, x) => x.fat_mass_kg, 'kg', 2, true],
  ['Fat-free mass', (m, x) => x.fat_free_mass_kg, 'kg', 2, true],
  ['Muscle mass', m => m.muscle_mass_kg, 'kg', 2, false],
  ['Muscle rate', (m, x) => x.muscle_rate_pct, '%', 1, true],
  ['Skeletal muscle', (m, x) => x.skeletal_muscle_pct, '%', 1, true],
  ['Body water', m => m.body_water_pct, '%', 1, false],
  ['Protein', (m, x) => x.protein_pct, '%', 1, true],
  ['Bone mass', m => m.bone_mass_kg, 'kg', 2, false],
  ['Subcutaneous fat', (m, x) => x.subcutaneous_fat_pct, '%', 1, true],
  ['Visceral fat', m => m.visceral_fat, '', 1, false],
  ['BMR', (m, x) => x.bmr_kcal, 'kcal', 0, false],
  ['Metabolic age', m => m.metabolic_age, 'yrs', 0, false],
  ['Body score', (m, x) => x.body_score, '/100', 0, true],
  ['Body type', (m, x) => x.body_type, '', 0, true],
  ['Ideal weight', (m, x) => x.ideal_weight_kg, 'kg', 1, true],
];
const _SCAN_LIMBS = [
  ['left_arm', 'Left arm'], ['right_arm', 'Right arm'], ['trunk', 'Trunk'],
  ['left_leg', 'Left leg'], ['right_leg', 'Right leg'],
];

// Row label -> key in extras.ratings (Fitdays-style Low/Standard/High).
const _SCAN_RATING_KEYS = {
  'BMI': 'bmi', 'Body fat': 'body_fat_pct', 'Muscle rate': 'muscle_rate_pct',
  'Skeletal muscle': 'skeletal_muscle_pct', 'Body water': 'body_water_pct',
  'Protein': 'protein_pct', 'Subcutaneous fat': 'subcutaneous_fat_pct',
  'Visceral fat': 'visceral_fat', 'Metabolic age': 'metabolic_age',
};
function _ratingChip(r) {
  return r ? ` <span class="scan-rating scan-rating-${r.toLowerCase()}">${r}</span>` : '';
}

function hideScanResults() {
  document.getElementById('scan-results')?.setAttribute('hidden', '');
}

function renderScanResults(result) {
  const panel = document.getElementById('scan-results');
  if (!panel) return;
  const m = result.metrics || {};
  const x = result.extras || {};
  const weight = { ...m, weight_kg: result.weight_kg };

  const rows = _SCAN_ROWS
    .map(([label, get, unit, dp, localOnly]) => [label, get(weight, x), unit, dp, localOnly])
    .filter(([, v]) => v != null && v !== '');
  if (!rows.length) { hideScanResults(); return; }
  // Body water shifts through the day and bio-impedance reads it as fat
  // change, so later-in-the-day scans aren't comparable with morning ones.
  const timing = document.getElementById('scan-timing-note');
  if (timing) timing.hidden = new Date().getHours() < 11;
  document.getElementById('scan-results-grid').innerHTML = rows.map(
    ([label, v, unit, dp, localOnly]) =>
      `<div class="scan-row${localOnly ? ' is-local' : ''}"><span>${label}</span>` +
      `<b>${Number(v).toFixed(dp)}${unit ? ` ${unit}` : ''}` +
      `${_ratingChip((x.ratings || {})[_SCAN_RATING_KEYS[label]])}</b>` +
      `${localOnly ? '<span class="scan-local-tag">local</span>' : ''}</div>`
  ).join('');

  const segs = x.segments || {};
  const limbs = _SCAN_LIMBS.filter(([k]) => segs[k]);
  document.getElementById('scan-results-limbs').innerHTML = limbs.length ? (
    '<table><thead><tr><th></th><th>Muscle</th><th>Fat</th></tr></thead><tbody>' +
    limbs.map(([k, label]) => {
      const s = segs[k];
      const val = (pct, kg, r) => (pct == null ? '—'
        : `${Number(pct).toFixed(1)}%${kg != null ? ` <small>(${Number(kg).toFixed(2)} kg)</small>` : ''}` +
          _ratingChip(r));
      return `<tr><td>${label}</td><td>${val(s.muscle_pct, s.muscle_mass_kg, s.muscle_rating)}</td>` +
             `<td>${val(s.fat_pct, s.fat_mass_kg, s.fat_rating)}</td></tr>`;
    }).join('') + '</tbody></table>'
  ) : '';

  const imp = x.impedance_segments_ohm || result.impedance_segments_ohm || {};
  const impRows = _SCAN_LIMBS.filter(([k]) => imp[k]);
  document.getElementById('scan-results-impedance').innerHTML = impRows.length ? (
    '<table><thead><tr><th></th><th>Low freq</th><th>High freq</th></tr></thead><tbody>' +
    impRows.map(([k, label]) =>
      `<tr><td>${label}</td><td>${imp[k].f1.toFixed(1)} Ω</td><td>${imp[k].f2.toFixed(1)} Ω</td></tr>`
    ).join('') + '</tbody></table>'
  ) : '';

  document.querySelectorAll('#scan-results h4').forEach(h => {
    h.style.display = (h.nextElementSibling?.innerHTML ? '' : 'none');
  });
  panel.removeAttribute('hidden');
}

function scanSetStatus(msg, isError) {
  const el = document.getElementById('weighin-scan-status');
  if (!el) return;
  el.textContent = msg || '';
  el.style.color = isError ? 'var(--red, #c0392b)' : 'var(--muted, #888)';
}

let _scaleDevice = null;
let _scaleNotifyChar = null;
let _scaleIndicateChar = null;
let _scaleWriteQueue = Promise.resolve(); // server-planned writes, strictly in order
let _scaleWriteChar = null;
let _scalePollTimer = null;
let _scaleFlushTimer = null;
let _scaleTimeoutTimer = null;
let _scaleSessionId = null;
let _scaleAdapterId = null;
let _scaleServerWrites = false;
let _scalePendingFrames = [];   // hex frames not yet POSTed
let _scaleReadingId = null;     // stashed for submitWeighIn once a final reading lands
const _SCALE_FLUSH_MS = 500;
const _SCALE_TIMEOUT_MS = 90000;

// ---- Debug capture ----
// At least three Lefu FFB0 firmware layouts are known and this unit's is not
// confirmed — when the decode looks wrong, the user ticks this box, scans
// again, and pastes the log back so a new variant can be added server-side.
let _scaleDebugLog = [];
const _SCALE_DEBUG_MAX = 500;

function _scaleDebugEnabled() {
  return !!document.getElementById('weighin-debug-capture')?.checked;
}

function _scaleDebugLine(direction, hex) {
  if (!_scaleDebugEnabled()) return;
  const t = new Date().toISOString().slice(11, 23); // HH:MM:SS.mmm
  _scaleDebugLog.push(`[${t}] ${direction} ${hex}`);
  if (_scaleDebugLog.length > _SCALE_DEBUG_MAX) {
    _scaleDebugLog = _scaleDebugLog.slice(-_SCALE_DEBUG_MAX);
  }
  const el = document.getElementById('weighin-debug-log');
  if (el) {
    el.textContent = _scaleDebugLog.join('\n');
    el.scrollTop = el.scrollHeight;
  }
}

function initScaleDebugCapture() {
  const checkbox = document.getElementById('weighin-debug-capture');
  const panel = document.getElementById('weighin-debug');
  checkbox?.addEventListener('change', () => {
    if (panel) panel.hidden = !checkbox.checked;
    if (checkbox.checked) {
      _scaleDebugLog = [];
      const el = document.getElementById('weighin-debug-log');
      if (el) el.textContent = '';
    }
  });
  document.getElementById('weighin-debug-copy')?.addEventListener('click', async () => {
    const ok = await copyToClipboard(_scaleDebugLog.join('\n'));
    showCopyToast(ok ? 'Debug log copied.' : 'Copy failed.', !ok);
  });
}

function _hexToBytes(hex) {
  const clean = hex.replace(/[^0-9a-f]/gi, '');
  const out = new Uint8Array(clean.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(clean.substr(i * 2, 2), 16);
  return out;
}

function _bytesToHex(buf) {
  return Array.from(buf).map(b => b.toString(16).padStart(2, '0')).join('');
}

async function _scaleWriteHex(hex) {
  const bytes = _hexToBytes(hex);
  _scaleDebugLine('↑', hex);
  try {
    await _scaleWriteChar.writeValueWithoutResponse(bytes);
  } catch {
    await _scaleWriteChar.writeValue(bytes);
  }
}

async function stopScaleScan() {
  clearInterval(_scalePollTimer);
  clearInterval(_scaleFlushTimer);
  clearTimeout(_scaleTimeoutTimer);
  _scalePollTimer = null;
  _scaleFlushTimer = null;
  _scaleTimeoutTimer = null;
  try { await _scaleNotifyChar?.stopNotifications(); } catch { /* already gone */ }
  try { await _scaleIndicateChar?.stopNotifications(); } catch { /* already gone */ }
  _scaleIndicateChar = null;
  try { _scaleDevice?.gatt?.disconnect(); } catch { /* already gone */ }
  _scaleNotifyChar = null;
  _scaleWriteChar = null;
  _scaleDevice = null;
  const btn = document.getElementById('weighin-scan-btn');
  if (btn) btn.disabled = false;
}

function _setWi(id, value, decimals = 2) {
  const el = document.getElementById(id);
  if (el != null && value != null) el.value = Number(value).toFixed(decimals);
}

// Server-planned writes (the Fitdays full-BIA handshake): each must be
// acknowledged, in order, with a short gap, or the scale drops the sweep.
function _scaleQueueWrites(hexes) {
  for (const hex of hexes || []) {
    _scaleWriteQueue = _scaleWriteQueue.then(async () => {
      if (!_scaleWriteChar) return;
      _scaleDebugLine('↑', hex);
      try { await _scaleWriteChar.writeValueWithResponse(_hexToBytes(hex)); } catch (e) { console.warn('Scale write failed', e); }
      await new Promise(r => setTimeout(r, 150));
    });
  }
  return _scaleWriteQueue;
}

async function _scaleFlushFrames() {
  if (!_scalePendingFrames.length && !_scaleServerWrites) return null;
  const frames = _scalePendingFrames;
  _scalePendingFrames = [];
  try {
    const res = await fetch('/api/scale/frames', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        user: activeUser, session_id: _scaleSessionId, adapter: _scaleAdapterId, frames,
        // Fallback profile for users without HEIGHT_CM / BIRTH_DATE in their env.
        height_cm: _wiNum('wi-height'),
        age: _wiNum('wi-age') != null ? Math.round(_wiNum('wi-age')) : null,
        sex: document.getElementById('wi-sex')?.value || null,
      }),
    });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null; // a dropped batch just gets picked up decoding the next one
  }
}

async function scanScale() {
  if (!navigator.bluetooth) {
    scanSetStatus('Bluetooth scanning needs a secure context — open the dashboard over HTTPS ' +
      '(e.g. tailscale serve) or localhost, or allow this origin in ' +
      'chrome://flags/#unsafely-treat-insecure-origin-as-secure.', true);
    return;
  }

  const btn = document.getElementById('weighin-scan-btn');
  if (btn) btn.disabled = true;
  _scalePendingFrames = [];
  _scaleReadingId = null;
  hideScanResults(); // a previous scan's numbers must never linger

  try {
    scanSetStatus('Looking up scale protocol…', false);
    const adaptersRes = await fetch('/api/scale/adapters');
    if (!adaptersRes.ok) throw new Error(`HTTP ${adaptersRes.status}`);
    const { adapters } = await adaptersRes.json();
    const d = adapters?.[0];
    if (!d) throw new Error('No scale adapter configured on the server.');
    _scaleAdapterId = d.id;
    if (d.server_writes && !userProfileHeight && _wiNum('wi-height') == null) {
      // No HEIGHT_CM for this user: ask for it in the form (saved per user)
      // rather than connecting to a scale that will never start measuring.
      await stopScaleScan();
      const h = document.getElementById('wi-height');
      h?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      h?.focus();
      scanSetStatus('Enter your height (and age / sex) in the scan profile below, then press Scan scale again — ' +
        'the scale needs it to start measuring. It is remembered for this user.', true);
      return;
    }
    _scaleSessionId = crypto.randomUUID();

    scanSetStatus('Requesting Bluetooth device… pick your scale in the browser prompt.', false);
    const requestOpts = _scaleDebugEnabled()
      ? { acceptAllDevices: true, optionalServices: [d.service_uuid] }
      : {
          filters: [{ services: [d.service_uuid] }, ...d.name_prefixes.map(p => ({ namePrefix: p }))],
          optionalServices: [d.service_uuid],
        };
    _scaleDevice = await navigator.bluetooth.requestDevice(requestOpts);

    scanSetStatus('Connecting…', false);
    const server = await _scaleDevice.gatt.connect();
    const service = await server.getPrimaryService(d.service_uuid);
    _scaleNotifyChar = await service.getCharacteristic(d.notify_uuid);
    _scaleWriteChar = await service.getCharacteristic(d.write_uuid);

    const relay = (event) => {
      const v = event.target.value;
      const hex = _bytesToHex(new Uint8Array(v.buffer, v.byteOffset, v.byteLength));
      _scaleDebugLine('↓', hex);
      _scalePendingFrames.push(hex);
    };
    _scaleServerWrites = !!d.server_writes;
    _scaleWriteQueue = Promise.resolve();
    // Results arrive as indications on a second characteristic; the vendor
    // app subscribes to it before the notify one, so do the same.
    if (d.indicate_uuid) {
      _scaleIndicateChar = await service.getCharacteristic(d.indicate_uuid);
      _scaleIndicateChar.addEventListener('characteristicvaluechanged', relay);
      await _scaleIndicateChar.startNotifications();
    }
    _scaleNotifyChar.addEventListener('characteristicvaluechanged', relay);
    await _scaleNotifyChar.startNotifications();

    scanSetStatus(_scaleServerWrites
      ? 'Connected — stand on the scale barefoot and keep still while it measures.'
      : 'Connected — step on the scale (barefoot for impedance).', false);
    for (const frame of d.handshake || []) {
      await _scaleWriteHex(frame);
      await new Promise(r => setTimeout(r, 60));
    }
    if (d.poll) {
      _scalePollTimer = setInterval(() => { _scaleWriteHex(d.poll.frame); }, d.poll.interval_ms);
    }

    _scaleTimeoutTimer = setTimeout(async () => {
      await stopScaleScan();
      scanSetStatus('Scan timed out after 90s with no stable reading — try again.', true);
    }, _SCALE_TIMEOUT_MS);

    _scaleFlushTimer = setInterval(async () => {
      const result = await _scaleFlushFrames();
      if (!result) return;
      if (result.writes?.length && result.state !== 'final') _scaleQueueWrites(result.writes);
      if (result.state === 'waiting') {
        scanSetStatus(result.note ? `Waiting for the scale… ⚠ ${result.note}` : 'Waiting for the scale…', !!result.note);
      } else if (result.state === 'reading') {
        _setWi('wi-weight', result.weight_kg, 2);
        scanSetStatus(`Reading… ${result.weight_kg.toFixed(1)} kg — hold still for the impedance measurement.` +
          (result.note ? ` ⚠ ${result.note}` : ''), false);
      } else if (result.state === 'final') {
        const m = result.metrics || {};
        _setWi('wi-weight', result.weight_kg, 2);
        _setWi('wi-bmi', m.bmi);
        _setWi('wi-fat', m.body_fat_pct);
        _setWi('wi-water', m.body_water_pct);
        _setWi('wi-muscle', m.muscle_mass_kg);
        _setWi('wi-bone', m.bone_mass_kg);
        _setWi('wi-visceral', m.visceral_fat);
        _setWi('wi-metabolic', m.metabolic_age, 1);
        _scaleReadingId = result.reading_id ?? null;
        initWeighInTimestamp(); // stamp the reading with "now"
        const x = result.extras || {};
        _setWi('wi-bmr', x.bmr_kcal, 0); // Garmin stores this as basal_met
        renderScanResults(result);
        const extra = [
          m.body_fat_pct != null ? `fat ${m.body_fat_pct}%` : null,
          x.bmr_kcal != null ? `BMR ${x.bmr_kcal} kcal` : null,
          x.protein_pct != null ? `protein ${x.protein_pct}%` : null,
        ].filter(Boolean).join(', ');
        const done = `Done — ${result.weight_kg.toFixed(2)} kg` +
          (extra ? ` (${extra})` : '') +
          (result.impedance_ohm ? `, impedance ${Math.round(result.impedance_ohm)} Ω` : '') +
          '. Saved with the per-limb breakdown — check the numbers, then Upload to Garmin.';
        scanSetStatus(result.note ? `${done} ⚠ ${result.note}` : done, false);
        clearInterval(_scaleFlushTimer); // stop polling before the final writes
        _scaleFlushTimer = null;
        await _scaleQueueWrites(result.writes); // let the scale store the new weight
        await stopScaleScan();
        loadScaleDetail();
      }
    }, _SCALE_FLUSH_MS);
  } catch (err) {
    await stopScaleScan();
    // The user closing the device chooser is a normal path, not a failure.
    const cancelled = err && (err.name === 'NotFoundError');
    scanSetStatus(cancelled ? 'Scan cancelled.' : `Scan failed: ${err.message || err}`, cancelled ? false : true);
  }
}

async function submitWeighIn() {
  const weight = _wiNum('wi-weight');
  if (weight == null) { weighInSetStatus('Weight is required', true); return; }
  const payload = {
    user: activeUser,
    timestamp: document.getElementById('wi-timestamp')?.value || null,
    weight_kg: weight,
    bmi: _wiNum('wi-bmi'),
    body_fat_pct: _wiNum('wi-fat'),
    body_water_pct: _wiNum('wi-water'),
    muscle_mass_kg: _wiNum('wi-muscle'),
    bone_mass_kg: _wiNum('wi-bone'),
    visceral_fat: _wiNum('wi-visceral'),
    metabolic_age: _wiNum('wi-metabolic'),
    physique_rating: _wiNum('wi-physique'),
    basal_met_kcal: _wiNum('wi-bmr'),
    // Links this upload to a prior Bluetooth scan's local reading row instead
    // of creating a duplicate one; null for a purely manual entry.
    reading_id: _scaleReadingId,
  };
  const btn = document.getElementById('weighin-submit');
  if (btn) btn.disabled = true;
  weighInSetStatus('Uploading to Garmin Connect…', false);
  try {
    const res = await fetch('/api/weigh-in', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      weighInSetStatus(data.detail || `Upload failed (HTTP ${res.status})`, true);
      return;
    }
    // Submitted — a later manual entry must not re-link to this stale reading.
    _scaleReadingId = null;
    // The fetch loop only advances when the watch pushes new data, so a
    // manual weigh-in can take an hour or more to flow back — don't promise ~5 min.
    // The server sends a note when the reading is backdated beyond the
    // fetcher's re-scan window (it uploads fine but never syncs back locally).
    weighInSetStatus(data.note
      ? `Uploaded ${weight} kg. ⚠ ${data.note}`
      : `Uploaded ${weight} kg to Garmin Connect — it will appear on the dashboard after your watch next syncs (this can take an hour or more).`, false);
  } catch (e) {
    weighInSetStatus('Upload failed — is the server reachable?', true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ---- Journal month calendar ----
// Highlights days that have a note and lets the user click any day to view or
// add one. Currently displayed month is held in _calYear / _calMonth (0-based).
let _calYear = null;
let _calMonth = null;
let _calNavInit = false;
const _CAL_MONTHS = ['January', 'February', 'March', 'April', 'May', 'June',
  'July', 'August', 'September', 'October', 'November', 'December'];

// Local YYYY-MM-DD (avoids the UTC day-shift that toISOString can introduce).
function ymdLocal(y, m, d) {
  return `${y}-${String(m + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
}

function initJournalCalendarNav() {
  if (_calNavInit) return;
  document.getElementById('cal-prev')?.addEventListener('click', () => {
    if (_calMonth === 0) { _calMonth = 11; _calYear -= 1; } else { _calMonth -= 1; }
    renderJournalCalendar();
  });
  document.getElementById('cal-next')?.addEventListener('click', () => {
    if (_calMonth === 11) { _calMonth = 0; _calYear += 1; } else { _calMonth += 1; }
    renderJournalCalendar();
  });
  _calNavInit = true;
}

// Move the calendar view to the month containing `dateStr` (YYYY-MM-DD).
function syncCalendarToDate(dateStr) {
  if (!dateStr) return;
  const [y, m] = dateStr.split('-').map(Number);
  if (!y || !m) return;
  _calYear = y;
  _calMonth = m - 1;
  renderJournalCalendar();
}

async function renderJournalCalendar() {
  const grid = document.getElementById('cal-grid');
  const title = document.getElementById('cal-title');
  if (!grid || !title) return;

  if (_calYear == null || _calMonth == null) {
    const now = new Date();
    _calYear = now.getFullYear();
    _calMonth = now.getMonth();
  }
  const year = _calYear;
  const month = _calMonth;
  title.textContent = `${_CAL_MONTHS[month]} ${year}`;

  const daysInMonth = new Date(year, month + 1, 0).getDate();
  const start = ymdLocal(year, month, 1);
  const end = ymdLocal(year, month, daysInMonth);

  let entries = {};
  try {
    const res = await fetch(withUser(`/api/notes?start=${start}&end=${end}`), { cache: 'no-store' });
    const data = await res.json();
    entries = data.entries || {};
  } catch (e) {
    // Render the grid anyway, just without note markers.
  }

  const todayStr = journalToday();
  const selected = document.getElementById('journal-date')?.value;
  const firstWeekday = (new Date(year, month, 1).getDay() + 6) % 7; // 0 = Monday

  let html = ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su']
    .map(d => `<div class="cal-dow">${d}</div>`).join('');
  for (let i = 0; i < firstWeekday; i++) html += '<div class="cal-cell blank"></div>';
  for (let d = 1; d <= daysInMonth; d++) {
    const ds = ymdLocal(year, month, d);
    const cls = ['cal-cell'];
    if (entries[ds]) cls.push('has-note');
    if (ds === todayStr) cls.push('today');
    if (ds === selected) cls.push('selected');
    const tip = entries[ds] ? ` title="${escapeHtml(String(entries[ds]).slice(0, 80))}"` : '';
    html += `<button type="button" class="${cls.join(' ')}" data-date="${ds}"${tip}>${d}<span class="cal-dot"></span></button>`;
  }
  grid.innerHTML = html;

  grid.querySelectorAll('.cal-cell[data-date]').forEach(cell => {
    cell.addEventListener('click', () => {
      const ds = cell.dataset.date;
      const dateEl = document.getElementById('journal-date');
      if (dateEl) { dateEl.value = ds; loadJournalNote(ds); }
      grid.querySelectorAll('.cal-cell.selected').forEach(c => c.classList.remove('selected'));
      cell.classList.add('selected');
      document.getElementById('journal-text')?.focus();
    });
  });
}

async function loadJournalRecent() {
  const list = document.getElementById('journal-list');
  if (!list) return;
  try {
    // The date picker allows future days, so the list must look ahead too —
    // capping `end` at today silently hid any note dated in the future.
    const start = new Date(Date.now() - 30 * 86400000).toISOString().slice(0, 10);
    const end = new Date(Date.now() + 365 * 86400000).toISOString().slice(0, 10);
    const res = await fetch(withUser(`/api/notes?start=${start}&end=${end}`), { cache: 'no-store' });
    const data = await res.json();
    const entries = data.entries || {};
    const dates = Object.keys(entries).sort().reverse();
    list.innerHTML = '';
    if (dates.length === 0) {
      const empty = document.createElement('p');
      empty.className = 'journal-empty';
      empty.textContent = 'No notes yet for the last 30 days.';
      list.appendChild(empty);
      return;
    }
    for (const d of dates) {
      const item = document.createElement('div');
      item.className = 'journal-item';
      const head = document.createElement('div');
      head.className = 'journal-item-date';
      head.textContent = d;
      const body = document.createElement('div');
      body.className = 'journal-item-text';
      body.textContent = entries[d];
      item.appendChild(head);
      item.appendChild(body);
      item.addEventListener('click', () => {
        const dateEl = document.getElementById('journal-date');
        if (dateEl) { dateEl.value = d; loadJournalNote(d); }
        document.getElementById('journal-text')?.focus();
      });
      list.appendChild(item);
    }
  } catch (e) {
    list.innerHTML = '';
  }
}

// ---- Journal → Food: the day's meals vs targets + plants per week ----
const FOOD_BARS = [
  ['protein_g', 'Protein'], ['fibre_g', 'Fibre'], ['carbs_g', 'Carbs'],
  ['fat_g', 'Fat'], ['sugar_g', 'Sugars'],
];
const PLANT_CATS = {
  vegetable: { label: 'Vegetables', color: '#34d399' },
  fruit: { label: 'Fruit', color: '#f87171' },
  wholegrain: { label: 'Wholegrains', color: '#fbbf24' },
  legume: { label: 'Beans & pulses', color: '#a78bfa' },
  nut_seed: { label: 'Nuts & seeds', color: '#f472b6' },
  herb_spice: { label: 'Herbs & spices', color: '#38bdf8' },
};
let _foodInit = false;
let _foodDate = null;

function _esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function _fmtNum(v, unit) {
  const n = unit === 'kcal' ? Math.round(v).toLocaleString() : (Math.round(v * 10) / 10).toString();
  return unit === 'kcal' ? n : `${n} g`;
}

// good / warn / over / progress — "progress" = still building towards it.
function _foodStatus(kind, v, t) {
  if (!t) return 'progress';
  if (kind === 'min') return v >= t ? 'good' : 'progress';
  if (kind === 'max') return v > t ? 'over' : (v > 0.85 * t ? 'warn' : 'good');
  if (v > 1.1 * t) return 'over';
  return v >= 0.9 * t ? 'good' : 'progress';
}

function _foodRemaining(kind, v, t, unit) {
  const diff = t - v;
  if (kind === 'min') return diff <= 0 ? '✓ reached' : `${_fmtNum(diff, unit)} to go`;
  if (kind === 'max') return diff < 0 ? `${_fmtNum(-diff, unit)} over` : `${_fmtNum(diff, unit)} left`;
  if (v > 1.1 * t) return `${_fmtNum(-diff, unit)} over`;
  return diff <= 0 ? '✓ on target' : `${_fmtNum(diff, unit)} to go`;
}

function _foodBar(label, v, tgt) {
  const t = tgt.value, kind = tgt.kind, unit = tgt.unit;
  const scale = Math.max(t * 1.2, v) || 1;
  const fill = Math.min(100, (v / scale) * 100);
  const mark = (t / scale) * 100;
  const sym = kind === 'min' ? '≥' : kind === 'max' ? '≤' : '~';
  const st = _foodStatus(kind, v, t);
  return `<div class="food-bar-row" title="${_esc(tgt.source)}">
    <div class="food-bar-label"><b>${_esc(label)}</b><span>${_fmtNum(v, unit)} <small>/ ${sym}${_fmtNum(t, unit)}</small></span></div>
    <div class="food-track"><div class="food-fill ${st}" style="width:${fill}%"></div><div class="food-mark" style="left:${mark}%"></div></div>
    <div class="food-bar-foot ${st}">${_foodRemaining(kind, v, t, unit)}</div>
  </div>`;
}

function _foodShiftDate(days) {
  const el = document.getElementById('food-date');
  if (!el?.value) return;
  const d = new Date(`${el.value}T12:00:00`);
  d.setDate(d.getDate() + days);
  const iso = d.toISOString().slice(0, 10);
  if (iso > journalToday()) return;
  el.value = iso;
  loadFood();
}

function initFoodTab() {
  if (_foodInit) return;
  const el = document.getElementById('food-date');
  if (!el) return;
  el.value = journalToday();
  el.max = journalToday();
  el.addEventListener('change', loadFood);
  document.getElementById('food-prev')?.addEventListener('click', () => _foodShiftDate(-1));
  document.getElementById('food-next')?.addEventListener('click', () => _foodShiftDate(1));
  // Straight from the day's totals to the form. Looking at an earlier day
  // means backfilling it, so the form opens on that day rather than on now.
  document.getElementById('food-log-btn')?.addEventListener('click', () => {
    setJournalSubtab('experiment');
    const day = el.value;
    if (day && day !== journalToday()) { _resetMealForm(); _setMealTime(`${day}T12:00`, false); }
    else _refreshMealTime();
    const desc = document.getElementById('meal-desc');
    document.getElementById('meal-form')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    desc?.focus({ preventScroll: true });
  });
  _foodInit = true;
}

async function loadFood() {
  initFoodTab();
  const el = document.getElementById('food-date');
  if (!el) return;
  const day = el.value || journalToday();
  _foodDate = day;
  const user = activeUser;
  document.getElementById('food-next').disabled = day >= journalToday();
  try {
    const res = await fetch(withUser(`/api/nutrition?date=${day}`), { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (_foodDate !== day || user !== activeUser) return;
    renderFood(data);
  } catch (e) {
    document.getElementById('food-kcal').innerHTML = `<span class="journal-hint">Could not load food (${_esc(e.message)}).</span>`;
  }
}

function renderFood(data) {
  const t = data.targets || {}, tot = data.totals || {}, meals = data.meals || [];
  const kcalT = t.kcal || { value: 0, kind: 'target', unit: 'kcal' };
  const kcal = tot.kcal || 0;
  const kst = _foodStatus('target', kcal, kcalT.value);
  const kFill = Math.min(100, kcalT.value ? (kcal / Math.max(kcalT.value * 1.2, kcal)) * 100 : 0);
  const kMark = kcalT.value ? (kcalT.value / Math.max(kcalT.value * 1.2, kcal)) * 100 : 0;
  document.getElementById('food-kcal').innerHTML = meals.length ? `
    <div class="food-kcal-top"><span class="food-kcal-num">${Math.round(kcal).toLocaleString()}</span>
      <span class="food-kcal-of">/ ${Math.round(kcalT.value).toLocaleString()} kcal</span>
      <span class="food-bar-foot ${kst}">${_foodRemaining('target', kcal, kcalT.value, 'kcal')}</span></div>
    <div class="food-track food-track-lg" title="${_esc(kcalT.source)}"><div class="food-fill ${kst}" style="width:${kFill}%"></div><div class="food-mark" style="left:${kMark}%"></div></div>`
    : `<span class="journal-hint">No meals logged for this day yet — tap ＋ Log food.</span>`;
  document.getElementById('food-bars').innerHTML = meals.length
    ? FOOD_BARS.filter(([k]) => t[k]).map(([k, label]) => _foodBar(label, tot[k] || 0, t[k])).join('') : '';

  const miss = data.missing || {};
  const missBits = [['kcal', 'calories'], ['protein_g', 'protein'], ['fibre_g', 'fibre'], ['carbs_g', 'carbs'], ['sugar_g', 'sugars'], ['fat_g', 'fat']]
    .filter(([k]) => miss[k]).map(([k, w]) => `${miss[k]} without ${w}`);
  const missEl = document.getElementById('food-missing');
  missEl.hidden = !missBits.length;
  missEl.textContent = missBits.length ? `Totals may read low: ${missBits.join(', ')}.` : '';

  document.getElementById('food-meals').innerHTML = meals.map(m => {
    const bits = [];
    if (m.kcal != null) bits.push(`${Math.round(m.kcal)} kcal`);
    if (m.protein_g != null) bits.push(`${m.protein_g} g protein`);
    if (m.fibre_g != null) bits.push(`${m.fibre_g} g fibre`);
    if (m.carbs_g != null) bits.push(`${m.carbs_g} g carbs`);
    const plants = (m.plants || []).map(p => `<span class="plant-chip sm">${_esc(p)}</span>`).join('');
    return `<div class="food-meal"><span class="food-meal-time">${_esc(m.time)}</span>
      <div class="food-meal-body"><div class="food-meal-desc">${_esc(m.description)}</div>
      <div class="food-meal-macros">${bits.join(' · ')}</div>${plants ? `<div class="food-meal-plants">${plants}</div>` : ''}</div></div>`;
  }).join('');

  const g = data.garmin_goal;
  document.getElementById('food-source').textContent = g
    ? `Calorie target from your Garmin Connect nutrition goal (${Math.round(g.calories || 0).toLocaleString()} kcal${g.adjusted ? `, ${Math.round(g.adjusted).toLocaleString()} with today's activity` : ''}).`
    : 'Calorie target: UK average requirement (no Garmin Connect nutrition goal found).';

  renderPlants(data.plants || {});
}

function renderPlants(p) {
  const wk = p.this_week || { points: 0, count: 0, items: [] };
  const target = p.target_points || 30;
  const pct = Math.min(100, (wk.points / target) * 100);
  const st = wk.points >= target ? 'good' : 'progress';
  document.getElementById('plants-score').innerHTML = `
    <div class="food-kcal-top"><span class="food-kcal-num">${wk.points}</span>
      <span class="food-kcal-of">/ ${target} points</span>
      <span class="food-bar-foot ${st}">${wk.count} plant${wk.count === 1 ? '' : 's'} · ${wk.points >= target ? '✓ goal reached' : `${Math.round((target - wk.points) * 4) / 4} to go`}</span></div>
    <div class="food-track food-track-lg"><div class="food-fill ${st}" style="width:${pct}%"></div></div>`;
  const byCat = {};
  for (const it of wk.items || []) (byCat[it.category] ||= []).push(it.name);
  document.getElementById('plants-chips').innerHTML = Object.keys(PLANT_CATS).filter(c => byCat[c]).map(c =>
    `<div class="plants-cat"><span class="plants-cat-label"><i style="background:${tc(PLANT_CATS[c].color)}"></i>${PLANT_CATS[c].label}</span>${byCat[c].map(n => `<span class="plant-chip">${_esc(n)}</span>`).join('')}</div>`
  ).join('') || '<span class="journal-hint">No plants found in this week\'s meals yet.</span>';

  const weeks = p.weeks || [];
  const canvas = document.getElementById('plants-chart');
  destroyAux('plantsWeekly');
  if (!canvas || !weeks.length || typeof Chart === 'undefined') return;
  const hsp = p.herb_spice_points ?? 0.25;
  const thisWeek = (document.documentElement.lang || '').startsWith('zh') ? '本周' : 'This week';
  const labels = weeks.map((w, i) => i === weeks.length - 1 ? thisWeek
    : new Date(`${w.start}T12:00:00`).toLocaleDateString(undefined, { day: 'numeric', month: 'short' }));
  const datasets = Object.entries(PLANT_CATS).map(([c, meta]) => ({
    type: 'bar', label: meta.label, stack: 'plants',
    data: weeks.map(w => (w.by_category?.[c] || 0) * (c === 'herb_spice' ? hsp : 1)),
    backgroundColor: tc(meta.color), borderRadius: 3, maxBarThickness: 34,
  }));
  datasets.push({
    type: 'line', label: `Goal (${target})`, data: weeks.map(() => target),
    borderColor: tc('#8892a4'), borderDash: [5, 4], borderWidth: 1.5, pointRadius: 0, fill: false,
  });
  auxCharts.plantsWeekly = new Chart(canvas, {
    data: { labels, datasets },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: { position: 'bottom', labels: { color: tc('#8892a4'), boxWidth: 10, font: { size: 11 } } },
        tooltip: {
          callbacks: {
            footer: items => {
              const w = weeks[items[0].dataIndex];
              return w ? `${w.points} points · ${w.count} plants · ${w.days_logged} day(s) logged` : '';
            },
          },
        },
      },
      scales: {
        x: { stacked: true, ticks: { color: tc('#8892a4'), maxRotation: 0, autoSkip: true, font: { size: 10 } }, grid: { display: false } },
        y: { stacked: true, beginAtZero: true, suggestedMax: target + 5, ticks: { color: tc('#8892a4') }, grid: { color: tc('#2e3350') },
             title: { display: true, text: 'Plant points', color: tc('#8892a4') } },
      },
    },
  });
}

// ---- Journal → My Day: moments, questions, recap, calendar ----
const MYDAY_ICONS = {
  stress: '⚡', hr: '💓', glucose_rise: '🩸', glucose_low: '⬇️', moving: '🚶',
  activity: '🏃', meal: '🍽️', sleep: '🌙', wake: '⏰', night: '🌡️', recovery: '🔋',
};
let _mydayInit = false;
let _mydayDate = null;
let _mydayData = null;
let _mydayCal = { year: null, month: null, days: {} };
const _mydayCalSeen = {}; // `${user}|YYYY-MM` → days, for instant repaints

function _mydayShift(days) {
  const el = document.getElementById('myday-date');
  if (!el?.value) return;
  const d = new Date(`${el.value}T12:00:00`);
  d.setDate(d.getDate() + days);
  const iso = d.toISOString().slice(0, 10);
  if (iso > journalToday()) return;
  openMyDay(iso);
}

function initMyDay() {
  if (_mydayInit) return;
  const el = document.getElementById('myday-date');
  if (!el) return;
  el.value = journalToday();
  el.max = journalToday();
  el.addEventListener('change', () => el.value && openMyDay(el.value));
  document.getElementById('myday-prev')?.addEventListener('click', () => _mydayShift(-1));
  document.getElementById('myday-next')?.addEventListener('click', () => _mydayShift(1));
  document.getElementById('myday-cal-prev')?.addEventListener('click', () => _mydayMoveMonth(-1));
  document.getElementById('myday-cal-next')?.addEventListener('click', () => _mydayMoveMonth(1));
  document.getElementById('myday-timeline')?.addEventListener('click', _mydayTimelineClick);
  document.getElementById('myday-timeline')?.addEventListener('keydown', e => {
    if (e.key === 'Enter' && e.target.classList.contains('myday-note')) { e.preventDefault(); e.target.blur(); }
  });
  document.getElementById('myday-timeline')?.addEventListener('focusout', e => {
    if (e.target.classList.contains('myday-note')) _mydaySaveNote(e.target);
  });
  _mydayInit = true;
}

function loadMyDay() {
  initMyDay();
  const el = document.getElementById('myday-date');
  openMyDay(el?.value || journalToday());
}

async function openMyDay(day) {
  initMyDay();
  _mydayDate = day;
  const el = document.getElementById('myday-date');
  if (el) el.value = day;
  document.getElementById('myday-next').disabled = day >= journalToday();
  const [y, m] = day.split('-').map(Number);
  if (_mydayCal.year !== y || _mydayCal.month !== m - 1) {
    _mydayCal.year = y; _mydayCal.month = m - 1;
    renderMyDayCalendar();
  } else {
    _mydayMarkSelected();
  }
  const user = activeUser;
  try {
    const res = await fetch(withUser(`/api/day-review?date=${day}`), { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (_mydayDate !== day || user !== activeUser) return;
    _mydayData = data;
    renderMyDay();
  } catch (e) {
    document.getElementById('myday-recap').innerHTML = `<span class="journal-hint">Could not load this day (${_esc(e.message)}).</span>`;
    document.getElementById('myday-timeline').innerHTML = '';
  }
}

function _mydaySpark(series) {
  if (!series || series.length < 3) return '';
  const vals = series.map(p => p[1]);
  const w = 220, h = 34, lo = 0, hi = 100;
  const pts = vals.map((v, i) => `${(i / (vals.length - 1) * w).toFixed(1)},${(h - (v - lo) / (hi - lo) * h).toFixed(1)}`).join(' ');
  const y75 = (h - 0.75 * h).toFixed(1);
  return `<svg class="myday-spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" aria-hidden="true">
    <line x1="0" x2="${w}" y1="${y75}" y2="${y75}" class="myday-spark-ref"/>
    <polyline points="${pts}" fill="none" stroke="${tc('#f87171')}" stroke-width="1.6" vector-effect="non-scaling-stroke"/></svg>`;
}

// Moment details mix fixed phrases with meal names, so they're translated
// fragment by fragment here rather than through the global catalogue.
function _mydayL(text) {
  if (!text || !(document.documentElement.lang || '').startsWith('zh')) return text;
  const dur = d => d.replace(/(\d+) h (\d+) min/, '$1 小时 $2 分钟').replace(/^(\d+) min$/, '$1 分钟');
  const rules = [
    [/^(\d+ h \d+ min|\d+ min) after (.+?)( \(post-meal dip\))?$/, (_, d, w, dip) => `${w}后 ${dur(d)}${dip ? '（餐后回落）' : ''}`],
    [/^sitting still$/, () => '静坐'],
    [/^([\d,]+) steps$/, (_, n) => `${n} 步`],
    [/^([\d,]+) steps, not recorded as an activity$/, (_, n) => `${n} 步，未记录为活动`],
    [/^Body Battery (\d+) → (\d+)$/, (_, a, b) => `身体电量 ${a} → ${b}`],
    [/^heart rate up to (\d+) bpm$/, (_, v) => `心率最高 ${v} bpm`],
    [/^No activity recorded$/, () => '未记录活动'],
    [/^during or just after activity$/, () => '运动期间或刚结束后'],
    [/^sensor's first day — readings can run low$/, () => '传感器第一天 — 读数可能偏低'],
    [/^Up ([\d.]+) mmol\/L in (.+)$/, (_, v, d) => `${dur(d)}内上升 ${v} mmol/L`],
    [/^(.+) asleep$/, (_, d) => `睡眠 ${dur(d)}`],
    [/^score (\d+)$/, (_, v) => `评分 ${v}`],
    [/^woke on Body Battery (\d+)$/, (_, v) => `醒来时身体电量 ${v}`],
    [/^([\d.]+) g carbs$/, (_, v) => `${v} g 碳水`],
    [/^glucose ([\d.]+) → ([\d.]+)$/, (_, a, b) => `血糖 ${a} → ${b}`],
    [/^avg (\d+) bpm$/, (_, v) => `平均 ${v} bpm`],
    [/^(.+) at ≥ (\d+) bpm \(resting (\d+)\)$/, (_, d, v, r) => `${dur(d)} ≥ ${v} bpm（静息 ${r}）`],
    [/^little movement$/, () => '几乎未活动'],
    [/^(\d+ h \d+ min|\d+ min)$/, (_, d) => dur(d)],
    [/^(.+) under ([\d.]+)$/, (_, d, v) => `低于 ${v} 共 ${dur(d)}`],
    [/^(.+) after falling asleep$/, (_, d) => `入睡后 ${dur(d)}`],
    [/^sleep stress (\d+) \(usually (\d+)\)$/, (_, v, u) => `睡眠压力 ${v}（平时 ${u}）`],
    [/^resting HR (\d+) \(usually (\d+)\)$/, (_, v, u) => `静息心率 ${v}（平时 ${u}）`],
    [/^HRV (\d+) \(usually (\d+)\)$/, (_, v, u) => `HRV ${v}（平时 ${u}）`],
    [/^likely: (.+)$/, (_, c) => `可能原因：${c.split(', ').map(_mydayCause).join('、')}`],
  ];
  return text.split(' · ').map(part => {
    for (const [re, fn] of rules) if (re.test(part)) return part.replace(re, fn);
    return part;
  }).join(' · ');
}

const _MYDAY_CAUSES_ZH = {
  alcohol: '饮酒', 'late meal': '晚餐太晚', 'heavy meal': '吃得太多', 'late caffeine': '晚间咖啡因',
  illness: '生病', 'late workout': '睡前运动',
};
function _mydayCause(c) {
  return (document.documentElement.lang || '').startsWith('zh') ? (_MYDAY_CAUSES_ZH[c] || c) : c;
}

// The day summary arrives as fixed sentences ({id, p, text}); English uses
// `text`, Chinese is rebuilt from the same parameters.
const _MYDAY_SUMMARY_ZH = {
  glucose_artefact: p => `已排除你标记为传感器受压的 ${_mydayL(p.dur)} 数据。`,
  sleep: p => `你睡了 ${_mydayL(p.dur)}${p.score ? `（睡眠评分 ${p.score}）` : ''}。`,
  sleep_short: p => `睡眠偏短：只睡了 ${_mydayL(p.dur)}${p.score ? `（睡眠评分 ${p.score}）` : ''}。`,
  sleep_wakes: p => `你在 ${p.times.join('、')} 左右醒了一段时间。`,
  night_restless: p => `昨晚睡得不安稳：${p.evidence.map(_mydayL).join('，')}。`,
  recovery_strain: p => `今早身体显示出疲劳迹象：${p.evidence.map(_mydayL).join('，')}。`,
  night_causes: p => `可能原因：${p.causes.map(_mydayCause).join('、')}。`,
  you_said: p => `你的回答：${p.what.split(' — ').map(w => (window.i18n ? window.i18n.tr(w) : w)).join(' — ')}。`,
  recovery_ok: p => `恢复情况正常（静息心率 ${p.rhr}，HRV ${p.hrv}）。`,
  bb: p => `身体电量最高 ${p.hi}，结束时为 ${p.lo}。`,
  bb_now: p => `身体电量最高 ${p.hi}，现在为 ${p.lo}。`,
  stress_peaks: p => `压力偏高 ${p.n} 次，最高 ${p.peak}，在 ${p.time} 左右。`,
  stress_calm: () => '没有明显的压力高峰。',
  acts: p => `你完成了：${p.acts.map(a => a.replace(/\s*\(([^)]+)\)$/, (_, d) => `（${_mydayL(d)}）`)).join('、')}。`,
  acts_none: () => '没有记录运动。',
  steps: p => `${p.today ? '目前' : '共'} ${p.steps} 步。`,
  glucose: p => `血糖 ${p.tir}% 的时间在范围内（${p.lo}–${p.hi} mmol/L）。`,
  glucose_rise: p => `最大升幅为 +${p.rise}，在 ${p.time} 左右${p.after ? `（${p.after}之后）` : ''}。`,
  glucose_lows: p => `${p.n} 次低于 3.9。`,
  q_left: p => `还有 ${p.n} 个时刻待解释。`,
  q_done: () => '所有时刻都已解释。',
};
function _mydaySentence(x) {
  const zh = (document.documentElement.lang || '').startsWith('zh');
  const fn = zh && _MYDAY_SUMMARY_ZH[x.id];
  if (!fn) return x.text;
  try { return fn(x.p || {}); } catch (e) { return x.text; }
}

function renderMyDay() {
  const d = _mydayData || {};
  const r = d.recap || {};
  const recapEl = document.getElementById('myday-recap');
  const isToday = d.date === journalToday();
  if (!d.has_data) {
    recapEl.innerHTML = `<p class="journal-hint">No Garmin data for this day${isToday ? ' yet' : ''}.</p>`;
  } else {
    const q = r.questions || 0, a = r.answered || 0;
    const pct = q ? Math.round(a / q * 100) : 100;
    const st = q && a >= q ? 'good' : 'progress';
    recapEl.innerHTML = `
      <p class="myday-headline">${_esc(r.headline || '')}</p>
      ${r.summary && r.summary.length
        ? `<ul class="myday-summary-bullets">${r.summary
            .map(x => `<li>${_esc(_mydaySentence(x))}</li>`).join('')}</ul>`
        : `<ul class="myday-lines">${(r.lines || []).map(l => `<li>${_esc(l)}</li>`).join('')}</ul>`}
      ${q ? `<div class="myday-progress">
        <div class="food-track"><div class="food-fill ${st}" style="width:${pct}%"></div></div>
        <span class="food-bar-foot ${st}">${a >= q ? '✓ All answered' : `${a} of ${q} answered`}</span></div>`
        : '<p class="journal-hint myday-none">Nothing unexplained — no questions for this day.</p>'}`;
  }
  renderMyDayPatterns(d.patterns);
  const moments = d.moments || [];
  const orphans = d.orphan_answers || [];
  const tl = document.getElementById('myday-timeline');
  if (!moments.length && !orphans.length) {
    tl.innerHTML = `<p class="journal-hint">${d.has_data ? 'A quiet day — nothing stood out in the data.' : 'Nothing to show for this day.'}</p>`;
    return;
  }
  tl.innerHTML = moments.map((m, i) => _mydayMoment(m, i)).join('') + orphans.map(o => `
    <div class="myday-item tone-neutral"><span class="myday-time">${_esc(o.moment_time)}</span>
      <span class="myday-node" aria-hidden="true">📝</span>
      <div class="myday-body"><p class="myday-title">${_esc(o.label || 'Your note')}</p>
      <p class="myday-detail">${_esc([o.choice, o.note].filter(Boolean).join(' — '))}</p></div></div>`).join('');
}

// What answering is actually for: the causes behind each kind of moment,
// grouped across every answer so far.
function renderMyDayPatterns(p) {
  const el = document.getElementById('myday-patterns');
  if (!el) return;
  if (!p || !p.answers) {
    el.innerHTML = '<p class="journal-hint">Answer a few moments and your repeat causes show up here.</p>';
    return;
  }
  const lines = p.lines || [];
  el.innerHTML = (lines.length
      ? `<ul class="myday-pattern-lines">${lines.map(l => `<li>${_esc(l)}</li>`).join('')}</ul>`
      : '<p class="journal-hint">Not enough answers yet to call anything a pattern.</p>')
    + `<p class="journal-hint myday-pattern-foot">${p.answers} answer${p.answers === 1 ? '' : 's'} in the last ${p.days} days · the AI reads these too.</p>`;
}

function _mydayMoment(m, i) {
  const ans = m.answer || {};
  const asked = !!m.question;
  const chips = asked ? (m.choices || []).map(c =>
    `<button type="button" class="meal-chip myday-choice${ans.choice === c ? ' active' : ''}" data-i="${i}" data-choice="${_esc(c)}">${_esc(c)}</button>`).join('') : '';
  const answered = asked && (ans.choice || ans.note);
  const time = m.end_time && m.end_time !== m.time && ['stress', 'hr', 'moving', 'activity', 'glucose_low'].includes(m.kind)
    ? `${m.time}<small>–${m.end_time}</small>` : m.time;
  return `<div class="myday-item tone-${m.tone || 'neutral'}${asked ? ' asked' : ''}${answered ? ' answered' : ''}" data-i="${i}">
    <span class="myday-time">${time}</span>
    <span class="myday-node" aria-hidden="true">${MYDAY_ICONS[m.kind] || '•'}</span>
    <div class="myday-body">
      <p class="myday-title">${_esc(m.title)}</p>
      ${m.detail ? `<p class="myday-detail">${_esc(_mydayL(m.detail))}</p>` : ''}
      ${m.kind === 'stress' ? _mydaySpark(m.series) : ''}
      ${asked ? `<div class="myday-ask">
        <p class="myday-question">${_esc(m.question)}${answered ? ' <span class="myday-saved">✓ Saved</span>' : ''}</p>
        <div class="myday-choices">${chips}</div>
        <input type="text" class="myday-note" data-i="${i}" maxlength="500" value="${_esc(ans.note || '')}" placeholder="Add a detail (optional)">
        ${m.can_log_meal ? `<button type="button" class="myday-log-meal" data-i="${i}">🍽️ Log what you ate</button>` : ''}
      </div>` : ''}
    </div></div>`;
}

async function _mydaySave(i, patch) {
  const d = _mydayData;
  const m = d?.moments?.[i];
  if (!m) return;
  const ans = { choice: '', note: '', ...(m.answer || {}), ...patch };
  const body = {
    user: activeUser, date: d.date, moment_key: (m.answer && m.answer.key) || m.key, kind: m.kind,
    moment_time: m.time, label: m.label || m.title, choice: ans.choice || '', note: ans.note || '',
  };
  // Optimistic: a chip tap right after typing a note must build on both.
  const prev = m.answer;
  m.answer = (ans.choice || ans.note) ? { ...ans, key: body.moment_key } : undefined;
  _mydayRecount();
  renderMyDay();
  try {
    const res = await fetch('/api/day-review/answer', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    const out = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(out.detail || `HTTP ${res.status}`);
    _mydayCal.days[d.date] = { ...(_mydayCal.days[d.date] || {}), questions: d.recap.questions, answered: d.recap.answered };
    _mydayPaintCalendar();
  } catch (e) {
    m.answer = prev;
    _mydayRecount();
    renderMyDay();
    const item = document.querySelector(`.myday-item[data-i="${i}"] .myday-question`);
    if (item) item.insertAdjacentHTML('beforeend', ` <span class="myday-error">Could not save: ${_esc(e.message)}</span>`);
  }
}

function _mydayRecount() {
  const asked = (_mydayData.moments || []).filter(m => m.question);
  _mydayData.recap.questions = asked.length;
  _mydayData.recap.answered = asked.filter(m => m.answer && (m.answer.choice || m.answer.note)).length;
}

function _mydayTimelineClick(e) {
  const log = e.target.closest('.myday-log-meal');
  if (log) { _mydayLogMeal(Number(log.dataset.i)); return; }
  const btn = e.target.closest('.myday-choice');
  if (!btn) return;
  const i = Number(btn.dataset.i);
  const m = _mydayData?.moments?.[i];
  const choice = btn.dataset.choice;
  _mydaySave(i, { choice: m?.answer?.choice === choice ? '' : choice });
}

function _mydaySaveNote(input) {
  const i = Number(input.dataset.i);
  const m = _mydayData?.moments?.[i];
  if (!m) return;
  const note = input.value.trim();
  if (note === ((m.answer && m.answer.note) || '')) return;
  _mydaySave(i, { note });
}

// A rise the user said they ate for: open the meal form at that time so the
// answer turns into a logged meal (which then explains the rise for good).
function _mydayLogMeal(i) {
  const m = _mydayData?.moments?.[i];
  if (!m?.meal_at) return;
  setJournalSubtab('experiment');  // the meal form lives in that panel
  _resetMealForm();
  _setMealTime(m.meal_at, false);
  loadMealLog();
  const form = document.getElementById('meal-form');
  form?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  const desc = document.getElementById('meal-desc');
  if (desc) { desc.value = ''; desc.focus({ preventScroll: true }); }
  _mealStatus(`Logging what you ate around ${m.meal_at.slice(11, 16)} — type it, then Get stats.`);
}

function _mydayMoveMonth(delta) {
  let { year, month } = _mydayCal;
  month += delta;
  if (month < 0) { month = 11; year -= 1; }
  if (month > 11) { month = 0; year += 1; }
  const now = new Date();
  if (year > now.getFullYear() || (year === now.getFullYear() && month > now.getMonth())) return;
  _mydayCal.year = year; _mydayCal.month = month;
  renderMyDayCalendar();
}

async function renderMyDayCalendar() {
  const { year, month } = _mydayCal;
  const title = document.getElementById('myday-cal-title');
  if (title) title.textContent = `${_CAL_MONTHS[month]} ${year}`;
  const key = `${year}-${String(month + 1).padStart(2, '0')}`;
  const user = activeUser;
  // Paint the last copy of this month at once, then refresh it quietly.
  _mydayCal.days = { ...(_mydayCalSeen[`${user}|${key}`] || {}) };
  _mydayPaintCalendar();
  try {
    const res = await fetch(withUser(`/api/day-review/calendar?month=${key}`), { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (_mydayCal.year !== year || _mydayCal.month !== month || user !== activeUser) return;
    _mydayCal.days = data.days || {};
    _mydayCalSeen[`${user}|${key}`] = data.days || {};
    if (_mydayData && _mydayData.recap && _mydayCal.days[_mydayData.date]) {
      Object.assign(_mydayCal.days[_mydayData.date], { questions: _mydayData.recap.questions, answered: _mydayData.recap.answered });
    }
  } catch (e) { /* grid still renders, just unmarked */ }
  _mydayPaintCalendar();
}

function _mydayPaintCalendar() {
  const grid = document.getElementById('myday-cal-grid');
  if (!grid) return;
  const { year, month, days } = _mydayCal;
  const daysInMonth = new Date(year, month + 1, 0).getDate();
  const firstWeekday = (new Date(year, month, 1).getDay() + 6) % 7;
  const today = journalToday();
  let html = ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su'].map(d => `<div class="cal-dow">${d}</div>`).join('');
  for (let i = 0; i < firstWeekday; i++) html += '<div class="cal-cell blank"></div>';
  for (let d = 1; d <= daysInMonth; d++) {
    const ds = ymdLocal(year, month, d);
    const info = days[ds];
    const cls = ['cal-cell'];
    let tip = '';
    if (ds > today) cls.push('future');
    if (info) {
      if (info.questions && info.answered < info.questions) { cls.push('myday-open'); tip = `${info.questions - info.answered} question(s) waiting`; }
      else if (info.questions) { cls.push('has-note'); tip = 'All answered'; }
      else { cls.push('myday-quiet'); tip = 'Nothing to ask'; }
    }
    if (ds === today) cls.push('today');
    if (ds === _mydayDate) cls.push('selected');
    html += `<button type="button" class="${cls.join(' ')}" data-date="${ds}"${tip ? ` title="${tip}"` : ''}${ds > today ? ' disabled' : ''}>${d}<span class="cal-dot"></span></button>`;
  }
  grid.innerHTML = html;
  grid.querySelectorAll('.cal-cell[data-date]:not([disabled])').forEach(cell =>
    cell.addEventListener('click', () => openMyDay(cell.dataset.date)));

  const pending = Object.entries(days).filter(([, v]) => v.questions && v.answered < v.questions)
    .sort((a, b) => b[0].localeCompare(a[0]));
  const list = document.getElementById('myday-pending');
  if (list) {
    const more = pending.length - 5;
    list.innerHTML = pending.length ? pending.slice(0, 5).map(([ds, v]) => {
      const label = new Date(`${ds}T12:00:00`).toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' });
      return `<button type="button" class="myday-pending-row" data-date="${ds}"><span>${_esc(label)}</span><span class="myday-pending-count">${v.questions - v.answered} to answer</span></button>`;
    }).join('') + (more > 0 ? `<p class="journal-hint myday-more">+ ${more} more days with questions — pick them on the calendar.</p>` : '')
      : '<p class="journal-hint">Every day this month is answered.</p>';
    list.querySelectorAll('.myday-pending-row').forEach(b => b.addEventListener('click', () => openMyDay(b.dataset.date)));
  }
}

function _mydayMarkSelected() {
  document.querySelectorAll('#myday-cal-grid .cal-cell').forEach(c =>
    c.classList.toggle('selected', c.dataset.date === _mydayDate));
}

// ---------------------------------------------------------------------------
// A tab left open keeps running the code it loaded with, so an update on the
// server stayed invisible until a manual refresh. Compare the asset hashes in
// a fresh copy of the page with the ones this page loaded, and offer a reload.
// ---------------------------------------------------------------------------
(function watchForNewVersion() {
  const REF = /static\/[\w./-]+\?v=\w+/g;
  const sig = refs => [...new Set(refs)].sort().join('|');
  const mine = sig([...document.querySelectorAll('script[src],link[href]')]
    .map(e => ((e.getAttribute('src') || e.getAttribute('href') || '').match(REF) || [])[0])
    .filter(Boolean));
  if (!mine) return;
  let lastCheck = Date.now();
  let shown = false;
  async function check() {
    if (shown || document.hidden || Date.now() - lastCheck < 2 * 60 * 1000) return;
    lastCheck = Date.now();
    try {
      const res = await fetch('/', { cache: 'no-store' });
      if (!res.ok) return;
      const theirs = sig((await res.text()).match(REF) || []);
      if (!theirs || theirs === mine) return;
      shown = true;
      const bar = document.createElement('div');
      bar.className = 'update-banner';
      bar.setAttribute('role', 'status');
      const text = document.createElement('span');
      text.textContent = 'The dashboard has been updated.';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.textContent = 'Reload';
      btn.addEventListener('click', () => location.reload());
      bar.append(text, btn);
      document.body.appendChild(bar);
    } catch (e) { /* offline: try again next time */ }
  }
  document.addEventListener('visibilitychange', check);
  window.addEventListener('focus', check);
  setInterval(check, 10 * 60 * 1000);
})();
