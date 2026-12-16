// QUANT TERMINAL — 단일 페이지 화면. 서버(/scanner, /paper, /terminal/*) 응답만 표시하며 주문 기능은 없다.
const el = id => document.getElementById(id);
const finite = v => typeof v === 'number' && Number.isFinite(v);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const DAY = 86_400_000;

/* ── 설정 저장 ───────────────────────────────────────── */
const prefs = (() => { try { return JSON.parse(localStorage.getItem('terminal-preferences') || '{}') || {}; } catch { return {}; } })();
const savePrefs = () => { try { localStorage.setItem('terminal-preferences', JSON.stringify(prefs)); } catch {} };

/* ── 숫자·시간 표시 ──────────────────────────────────── */
const nf = (min, max) => new Intl.NumberFormat('ko-KR', {minimumFractionDigits: min, maximumFractionDigits: max});
const formatters = {};
const fixed = (v, d) => (formatters[d] ??= nf(d, d)).format(v);
const num = (v, d = 2) => finite(v) ? fixed(v, d) : '—';
const price = v => {
  if (!finite(v)) return '—';
  const a = Math.abs(v);
  return a >= 1000 ? fixed(v, 2) : a >= 10 ? fixed(v, 3) : a >= 1 ? fixed(v, 4)
    : new Intl.NumberFormat('ko-KR', {maximumSignificantDigits: 5}).format(v);
};
const pct = (v, d = 2) => finite(v) ? fixed(v * 100, d) + '%' : '—';
const spct = (v, d = 2) => finite(v) ? (v > 0 ? '+' : '') + fixed(v * 100, d) + '%' : '—';
const usd = v => finite(v) ? fixed(v, 2) : '—';
const susd = v => finite(v) ? (v > 0 ? '+' : '') + fixed(v, 2) : '—';
const compact = v => finite(v) ? new Intl.NumberFormat('en-US', {notation: 'compact', maximumFractionDigits: 1}).format(v) : '—';
const tone = v => finite(v) ? v > 0 ? 'gain' : v < 0 ? 'loss' : '' : '';
const zone = () => prefs.tz === 'utc' ? 'UTC' : 'Asia/Seoul';
const zoneName = () => prefs.tz === 'utc' ? 'UTC' : 'KST';
const timeParts = ms => Object.fromEntries(new Intl.DateTimeFormat('en-GB', {timeZone: zone(), year: 'numeric', month: '2-digit',
  day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23'}).formatToParts(ms).map(p => [p.type, p.value]));
const when = (ms, {seconds = false, date = true} = {}) => {
  if (!finite(ms)) return '—';
  const p = timeParts(ms);
  return (date ? p.month + '-' + p.day + ' ' : '') + p.hour + ':' + p.minute + (seconds ? ':' + p.second : '');
};
const dateOnly = ms => { const p = timeParts(ms); return p.month + '-' + p.day; };
const duration = ms => {
  if (!finite(ms)) return '—';
  const m = Math.max(0, Math.round(ms / 60000));
  return m >= 1440 ? Math.floor(m / 1440) + '일 ' + Math.floor(m % 1440 / 60) + '시간'
    : m >= 60 ? Math.floor(m / 60) + '시간 ' + (m % 60) + '분' : m + '분';
};
const ago = ms => {
  if (!finite(ms)) return '—';
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  return s < 60 ? s + '초 전' : s < 3600 ? Math.floor(s / 60) + '분 전' : duration(s * 1000) + ' 전';
};

/* ── 용어 ──────────────────────────────────────────── */
const frames = ['1m', '5m', '15m', '1H'];
const names = {momentum: 'Momentum', mean_reversion: 'Mean Reversion', volume_breakout: 'Breakout', vwap: 'VWAP',
  ema_cross: 'EMA Cross', volume_spike: 'Volume Spike', orderflow: 'Order Flow', open_interest: 'Open Interest',
  pair: 'Statistical Arbitrage', ma_cross: 'SMA Cross', bollinger: 'Bollinger Bands', rsi_divergence: 'RSI Divergence',
  liquidations: 'Liquidations', probability: 'Logistic Probability', regime_switch: 'HMM Regime Switch',
  trend_pullback: 'Trend Pullback', aura_ml: 'AURA ML'};
const modelKinds = {historical_median: '과거 중앙값', momentum_k: '모멘텀-K', momentum_extrapolation: '모멘텀 외삽',
  gbm_regressor: 'GBM 회귀', gbm_classifier: 'GBM 분류 + 크기'};
const reasons = {'entry conditions unmet': '진입 조건 미충족', 'missing or stale ticker': '최신 시세 없음',
  'liquidity shortlist limit': '1차 후보 한도 밖', 'strategy shortlist limit': '2차 후보 한도 밖',
  'precision shortlist limit': '정밀 후보 한도 밖', 'liquidity or spread filter': '유동성·스프레드 미달',
  'missing or stale confirmed candle': '확정 봉 수집 대기', 'held monitoring': '보유 감시',
  'insufficient observations or out-of-sample validation': '데이터·검증 부족'};
const exits = {stop: '손절', take: '익절', emergency: '비상 정지', daily_loss: '일일 한도', timeout: '시간 만료',
  signal: '신호 청산', liquidation: '강제청산', unlisted: '거래 목록 제외', end: '평가 종료', pair_exit: '쌍 청산'};
const decisionText = {opened: ['진입', 'long'], held: ['보유 중', 'info'], closed: ['청산', ''],
  daily_loss: ['일일 한도 차단', 'warn'], position_limit: ['포지션 한도', 'warn'], correlation_limit: ['상관관계 한도', 'warn'],
  exposure_or_liquidity: ['노출·유동성 한도', 'warn'], halted: ['정지 중', 'short'], awaiting_quote: ['시세 대기', ''],
  invalid_quote: ['호가 오류', 'warn'], spread_limit: ['스프레드 초과', 'warn'], already_used: ['같은 봉 사용됨', ''],
  cooldown: ['재진입 대기', '']};
const regimes = {low_volatility: '저변동', high_volatility: '고변동'};
const feeds = {starting: ['대기', 'warn'], collecting: ['수집 중', 'good'], ready: ['정상', 'good'], partial: ['일부 실패', 'warn'],
  error: ['오류', 'bad'], external: ['외부 수집기', '']};
const sockets = {connected: ['연결', 'good'], connecting: ['연결 중', 'warn'], reconnecting: ['재접속 중', 'warn'],
  stale: ['갱신 끊김', 'warn'], stopped: ['중지', ''], unreported: ['미사용', '']};
const label = (dict, key) => dict[key] || key || '—';
const reasonOf = r => r?.decision_detail || label(reasons, r?.reason?.endsWith('entry conditions met') ? '' : r?.reason) || '신호';
const sideOf = s => s === 1 || s === 'LONG' ? 'LONG' : s === -1 || s === 'SHORT' ? 'SHORT' : 'WAIT';
const badge = (text, kind = '') => ({html: '<span class="badge ' + kind + '">' + esc(text) + '</span>'});
const sideBadge = s => { const d = sideOf(s); return badge(d, d === 'LONG' ? 'long' : d === 'SHORT' ? 'short' : ''); };

/* ── 상태 ──────────────────────────────────────────── */
let scan = {rows: [], filters: {}}, paper = {enabled: false}, detail = null, strategies = null;
let view = '', selectedSymbol = '', page = 0, sort = {key: 'rank', sign: 1}, timer, detailRequest, refreshBusy = false;
let lastOk = 0, lastDetailRefresh = 0, haltArmed = false;
const backtestByStrategy = {};

async function request(path, options) {
  const response = await fetch(path, {cache: 'no-store', ...options});
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === 'string' ? error.detail : '요청 실패 (' + response.status + ')');
  }
  return response.json();
}
function setText(id, value, cls) {
  const node = el(id), text = String(value ?? '—');
  if (node.textContent !== text) node.textContent = text;
  if (cls !== undefined && node.className !== cls) node.className = cls;
}
function setHTML(node, html) {
  if (typeof node === 'string') node = el(node);
  if (node.dataset.sig !== html) { node.dataset.sig = html; node.innerHTML = html; }
}
let toastTimer;
function toast(message, kind = '') {
  const node = el('toast');
  node.textContent = message; node.className = 'toast ' + kind; node.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { node.hidden = true; }, 3500);
}

/* ── 표 ────────────────────────────────────────────── */
// columns: [{label, key?, cls?}] · rows: {cells:[...], symbol?} · cell: 값 | {text, cls} | {html}
function table(id, columns, rows, {sortBy, empty = '표시할 기록이 없습니다.'} = {}) {
  const head = '<thead><tr>' + columns.map(c => {
    const sorted = sortBy && c.key && sortBy.key === c.key;
    const inner = c.key && sortBy ? '<button type="button" data-sort="' + esc(c.key) + '">' + esc(c.label) +
      (sorted ? (sortBy.sign === 1 ? ' ↑' : ' ↓') : '') + '</button>' : esc(c.label);
    return '<th scope="col" class="' + (c.cls || '') + '"' + (sorted ? ' aria-sort="' + (sortBy.sign === 1 ? 'ascending' : 'descending') + '"' : '') + '>' + inner + '</th>';
  }).join('') + '</tr></thead>';
  const body = rows.length ? rows.map(row => '<tr' + (row.symbol ? ' data-symbol="' + esc(row.symbol) + '" tabindex="0"' : '') + '>' +
    row.cells.map((cell, i) => {
      const item = cell !== null && typeof cell === 'object' ? cell : {text: cell};
      const cls = [columns[i]?.cls, item.cls].filter(Boolean).join(' ');
      return '<td' + (cls ? ' class="' + cls + '"' : '') + '>' + (item.html ?? esc(item.text ?? '—')) + '</td>';
    }).join('') + '</tr>').join('')
    : '<tr><td class="empty" colspan="' + columns.length + '">' + esc(empty) + '</td></tr>';
  setHTML(id, head + '<tbody>' + body + '</tbody>');
}
function kv(id, pairs) {
  setHTML(id, pairs.map(([k, v, cls]) => '<dt>' + esc(k) + '</dt><dd' + (cls ? ' class="' + cls + '"' : '') + '>' + esc(v ?? '—') + '</dd>').join(''));
}
function kpis(id, items) {
  setHTML(id, items.map(([title, value, cls, small]) => '<div class="kpi"><span>' + esc(title) + '</span><strong class="' + (cls || '') + '">' +
    esc(value ?? '—') + '</strong>' + (small ? '<small>' + esc(small) + '</small>' : '') + '</div>').join(''));
}
const symCell = (symbol, sub) => ({html: esc(symbol) + (sub ? '<small>' + esc(sub) + '</small>' : ''), cls: 'sym'});

/* ── 차트 ──────────────────────────────────────────── */
const palette = {grid: '#1c2530', axis: '#6b7987', blue: '#6cb6ff', gold: '#f2c46d', up: '#3ddc97', down: '#ff6b7a', cross: '#8b9aab'};
function niceTicks(min, max, count = 4) {
  const span = max - min || Math.abs(max) || 1, raw = span / count, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(s => s >= raw) || raw;
  const ticks = [];
  for (let t = Math.ceil(min / step) * step; t <= max + step * 1e-9; t += step) ticks.push(+t.toPrecision(12));
  return ticks;
}
function plot(id, cfg) {
  const canvas = el(id);
  if (!canvas || !canvas.clientWidth || !canvas.clientHeight) return;
  canvas._cfg = cfg;
  const width = canvas.clientWidth, height = canvas.clientHeight, ratio = Math.min(window.devicePixelRatio || 1, 2);
  const signature = JSON.stringify([width, height, cfg.series.map(s => s.values), cfg.hover, cfg.labels?.length]);
  if (canvas._sig === signature) return;
  canvas._sig = signature;
  canvas.width = Math.round(width * ratio); canvas.height = Math.round(height * ratio);
  const ctx = canvas.getContext('2d');
  ctx.scale(ratio, ratio);
  ctx.font = '11px ' + getComputedStyle(document.documentElement).getPropertyValue('--mono');
  const values = cfg.series.flatMap(s => s.values.flatMap(v => s.kind === 'candle' ? (v ? [v.high, v.low] : []) : [v])).filter(finite);
  if (!values.length) {
    ctx.fillStyle = palette.axis; ctx.textAlign = 'center';
    ctx.fillText(cfg.empty || '데이터 없음', width / 2, height / 2); return;
  }
  const extent = [...values, ...(cfg.guides || []), ...(cfg.zero ? [0] : [])];
  let min = Math.min(...extent), max = Math.max(...extent);
  if (min === max) { min -= Math.abs(min) * .01 || 1; max += Math.abs(max) * .01 || 1; }
  const pad = (max - min) * .06; min -= cfg.zero && min === 0 ? 0 : pad; max += pad;
  const axis = cfg.axis || (v => num(v, 2));
  const ticks = niceTicks(min, max, height < 120 ? 2 : 4);
  const labelWidth = Math.max(...ticks.map(t => ctx.measureText(axis(t)).width)) + 12;
  const left = 8, right = width - labelWidth, top = 8, bottom = height - (cfg.labels ? 20 : 6);
  const count = Math.max(...cfg.series.map(s => s.values.length));
  const step = (right - left) / Math.max(1, count);
  const x = i => left + (i + .5) * step;
  const y = v => bottom - (v - min) / (max - min) * (bottom - top);
  canvas._geom = {left, right, step, count};
  ctx.lineWidth = 1;
  ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
  for (const t of ticks) {
    if (y(t) < top - 1 || y(t) > bottom + 1) continue;
    ctx.strokeStyle = palette.grid; ctx.beginPath(); ctx.moveTo(left, Math.round(y(t)) + .5); ctx.lineTo(right, Math.round(y(t)) + .5); ctx.stroke();
    ctx.fillStyle = palette.axis; ctx.fillText(axis(t), right + 6, y(t));
  }
  ctx.setLineDash([3, 3]);
  for (const g of [...(cfg.guides || []), ...(cfg.zero ? [0] : [])]) {
    ctx.strokeStyle = '#3a4757'; ctx.beginPath(); ctx.moveTo(left, Math.round(y(g)) + .5); ctx.lineTo(right, Math.round(y(g)) + .5); ctx.stroke();
  }
  ctx.setLineDash([]);
  for (const s of cfg.series) {
    if (s.kind === 'candle') {
      s.values.forEach((c, i) => {
        if (!c) return;
        const color = c.close >= c.open ? palette.up : palette.down, body = Math.max(1, step * .64);
        ctx.strokeStyle = ctx.fillStyle = color;
        ctx.beginPath(); ctx.moveTo(Math.round(x(i)) + .5, y(c.high)); ctx.lineTo(Math.round(x(i)) + .5, y(c.low)); ctx.stroke();
        ctx.fillRect(x(i) - body / 2, Math.min(y(c.open), y(c.close)), body, Math.max(1, Math.abs(y(c.open) - y(c.close))));
      });
    } else if (s.kind === 'bar') {
      const w = Math.max(1, step * (s.width || .64));
      s.values.forEach((v, i) => {
        if (!finite(v)) return;
        ctx.fillStyle = s.color || (v < 0 ? palette.down : palette.up);
        ctx.globalAlpha = s.alpha ?? 1;
        const base = y(Math.max(min, Math.min(max, 0)));
        ctx.fillRect(x(i) - w / 2 + (s.shift || 0) * w, Math.min(base, y(v)), w, Math.max(1, Math.abs(y(v) - base)));
        ctx.globalAlpha = 1;
      });
    } else {
      const color = s.color || palette.blue;
      const path = new Path2D(); let started = false, first = null, lastX = null;
      s.values.forEach((v, i) => {
        if (!finite(v)) { started = false; return; }
        if (!started) { path.moveTo(x(i), y(v)); first ??= x(i); } else path.lineTo(x(i), y(v));
        started = true; lastX = x(i);
      });
      if (s.area && first !== null) {
        const fill = new Path2D(path), base = y(Math.max(min, Math.min(max, 0)));
        fill.lineTo(lastX, base); fill.lineTo(first, base); fill.closePath();
        const gradient = ctx.createLinearGradient(0, top, 0, bottom);
        gradient.addColorStop(0, color + '40'); gradient.addColorStop(1, color + '05');
        ctx.fillStyle = gradient; ctx.fill(fill);
      }
      ctx.strokeStyle = color; ctx.lineWidth = s.width || 1.5; ctx.lineJoin = 'round'; ctx.stroke(path); ctx.lineWidth = 1;
    }
  }
  if (cfg.labels) {
    ctx.fillStyle = palette.axis; ctx.textBaseline = 'alphabetic'; ctx.textAlign = 'center';
    const stride = Math.max(1, Math.ceil(count / Math.max(2, Math.floor((right - left) / 80))));
    cfg.labels.forEach((text, i) => { if (text && i % stride === 0) ctx.fillText(text, Math.min(right - 20, Math.max(left + 20, x(i))), height - 5); });
  }
  if (Number.isInteger(cfg.hover) && cfg.hover >= 0 && cfg.hover < count) {
    ctx.strokeStyle = palette.cross; ctx.setLineDash([2, 3]);
    ctx.beginPath(); ctx.moveTo(Math.round(x(cfg.hover)) + .5, top); ctx.lineTo(Math.round(x(cfg.hover)) + .5, bottom); ctx.stroke();
    ctx.setLineDash([]);
    for (const s of cfg.series) {
      const v = s.values[cfg.hover];
      if (s.kind || !finite(v)) continue;
      ctx.fillStyle = s.color || palette.blue; ctx.beginPath(); ctx.arc(x(cfg.hover), y(v), 3, 0, Math.PI * 2); ctx.fill();
    }
  }
}
function hoverable(id, onHover) {
  const canvas = el(id);
  const pick = event => {
    const g = canvas._geom;
    if (!g || !g.count) return null;
    const rect = canvas.getBoundingClientRect();
    const i = Math.floor((event.clientX - rect.left - g.left) / g.step);
    return i >= 0 && i < g.count ? i : null;
  };
  canvas.addEventListener('mousemove', event => onHover(pick(event), event));
  canvas.addEventListener('mouseleave', () => onHover(null));
}
function tip(canvasId, html, event) {
  const wrap = el(canvasId).parentElement;
  let node = wrap.querySelector('.tip');
  if (!node) { node = document.createElement('div'); node.className = 'tip'; wrap.append(node); }
  if (!html || !event) { node.hidden = true; return; }
  node.innerHTML = html; node.hidden = false;
  const rect = wrap.getBoundingClientRect(), px = event.clientX - rect.left, py = event.clientY - rect.top;
  node.style.left = Math.min(rect.width - node.offsetWidth - 4, px + 14) + 'px';
  node.style.top = Math.max(4, py - node.offsetHeight - 10) + 'px';
}

/* ── 공통 상단·상태 ─────────────────────────────────── */
const capital = () => paper.settings?.capital;
const nextReset = () => (Math.floor(Date.now() / DAY) + 1) * DAY;
function todayChange() {
  return finite(paper.equity) && finite(paper.day_equity) && paper.day_equity > 0 ? paper.equity - paper.day_equity : null;
}
function renderChrome() {
  const freshest = scan.pipeline?.market_timestamp || Math.max(0, ...scan.rows.map(r => r.timestamp).filter(finite)) || null;
  const ticker = scan.collection?.tickers;
  const fresh = finite(freshest) && Date.now() - freshest < 60_000;
  const apiState = ticker === 'error' ? ['오류', 'bad'] : fresh ? ['정상', 'good'] : finite(freshest) ? ['지연', 'warn'] : ['대기', 'warn'];
  setText('api-state', apiState[0]); el('dot-api').className = 'dot ' + apiState[1];
  const candle = feeds[scan.collection?.candles] || ['—', ''];
  setText('collect-state', candle[0]); el('dot-candle').className = 'dot ' + candle[1];
  const ws = sockets[scan.websocket] || ['—', ''];
  setText('ws-state', ws[0]); el('dot-ws').className = 'dot ' + ws[1];
  setText('updated', lastOk ? ago(lastOk) : '—');

  const cap = capital(), change = todayChange();
  setText('top-equity', paper.enabled ? usd(paper.equity) + ' USDT' : '—');
  setText('top-net', paper.enabled ? susd(paper.net_pnl) + ' (' + spct(paper.net_pnl / cap) + ')' : '—', tone(paper.net_pnl));
  setText('top-today', paper.enabled && finite(change) ? susd(change) + ' (' + spct(change / paper.day_equity) + ')' : '—', tone(change));
  const state = !paper.enabled ? ['모의매매 꺼짐', ''] : paper.halted ? ['정지됨', 'bad'] : paper.daily_locked ? ['일일 한도 도달', 'warn'] : ['자동매매 실행 중', 'good'];
  setText('paper-state', state[0], 'pill ' + state[1]);
  const halt = el('halt');
  halt.disabled = !paper.enabled;
  setText('halt', paper.halted ? '모의매매 재개' : '비상 정지');
  halt.className = paper.halted ? 'primary' : 'danger';
  if (paper.halted && haltArmed) armHalt(false);

  const held = Object.keys(paper.positions || {}).length, signals = scan.rows.filter(r => r.direction !== 'WAIT').length;
  el('nav-positions').hidden = !held; setText('nav-positions', held);
  el('nav-signals').hidden = !signals; setText('nav-signals', signals);

  const lock = el('lock-banner');
  if (paper.enabled && paper.halted) {
    lock.className = 'banner bad'; lock.hidden = false;
    setHTML(lock, '<span><b>비상 정지 상태입니다.</b> 신규 진입이 중단되었습니다. 상단의 <b>모의매매 재개</b>로 다시 시작할 수 있습니다.</span>');
  } else if (paper.enabled && paper.daily_locked) {
    lock.className = 'banner warn'; lock.hidden = false;
    setHTML(lock, '<span><b>일일 손실 한도(−' + pct(paper.settings?.max_daily_loss, 1) + ')에 도달</b>해 보유 포지션을 정리하고 오늘 신규 진입을 멈췄습니다. ' +
      when(nextReset(), {date: false}) + ' ' + zoneName() + '에 자동 해제됩니다 (' + duration(nextReset() - Date.now()) + ' 남음).</span>');
  } else lock.hidden = true;
}

/* ── 개요 ──────────────────────────────────────────── */
function renderDashboard() {
  const s = paper.summary || {}, cfg = paper.settings || {}, cap = cfg.capital;
  const positions = Object.entries(paper.positions || {});
  const gross = positions.reduce((sum, [, p]) => sum + p.qty * (p.mark ?? p.price), 0);
  const metrics = s.strategy_metrics?.[scan.scanned_strategy || scan.strategy];
  kpis('kpis', paper.enabled ? [
    ['평가자산', usd(paper.equity), '', '초기 ' + usd(cap) + ' USDT'],
    ['누적 수익률', spct(paper.net_pnl / cap), tone(paper.net_pnl), susd(paper.net_pnl) + ' USDT'],
    ['승률', pct(s.win_rate, 1), '', (s.closed_trades ?? 0) + '건 청산' + (finite(metrics?.payoff_ratio) ? ' · 손익비 ' + num(metrics.payoff_ratio) : '')],
    ['최대 낙폭', pct(s.realized_mdd), s.realized_mdd > 0 ? 'loss' : '', '실현 손익 기준'],
    ['누적 수수료', usd(s.total_fees), '', finite(s.total_fees) && paper.net_pnl < 0 ? '순손실의 ' + pct(s.total_fees / -paper.net_pnl, 0) : 'USDT'],
    ['포지션', positions.length + ' / ' + (cfg.max_positions ?? '—'), '', '노출 ' + pct(gross / paper.equity, 0) + ' · 오늘 진입 ' + (s.today_entries ?? 0) + '건'],
  ] : [['모의매매', '비활성', '', '--paper 옵션으로 서버를 시작하세요.']]);

  const curve = s.equity_curve || [];
  setText('equity-caption', curve.length ? curve.length + '개 청산 지점 · 초기자본 대비' : '청산 기록 없음');
  const eq = [cap, ...curve.map(p => p[1])].map(v => finite(cap) ? v / cap - 1 : null);
  const stamps = [curve[0]?.[0], ...curve.map(p => p[0])];
  const last = eq.at(-1);
  plot('performance-chart', {series: [{values: eq, area: true, color: last < 0 ? palette.down : palette.up, width: 2}],
    zero: true, axis: v => spct(v, 1), labels: stamps.map(t => finite(t) ? dateOnly(t) : ''), hover: el('performance-chart')._hover,
    empty: '아직 청산된 거래가 없습니다'});

  // 일일 손실 한도 게이지
  const change = todayChange(), limit = cfg.max_daily_loss;
  if (paper.enabled && finite(change) && !limit) {
    setHTML('limit-gauge', '<div class="gauge-row"><span>오늘 손익 <b class="' + tone(change) + '">' + susd(change) + '</b> (' + spct(change / paper.day_equity) +
      ')</span><span>한도 <b>없음</b></span></div><div class="gauge-row"><span>일일 손실 한도를 사용하지 않아 손실이 나도 매매를 계속합니다.</span></div>');
  } else if (paper.enabled && finite(change) && finite(limit)) {
    const used = Math.max(0, -change / paper.day_equity) / limit;
    const cls = used >= 1 ? 'bad' : used >= .6 ? 'warn' : '';
    setHTML('limit-gauge', '<div class="gauge-row"><span>오늘 손익 <b class="' + tone(change) + '">' + susd(change) + '</b></span><span>한도 <b>−' +
      usd(paper.day_equity * limit) + '</b></span></div><div class="gauge-track"><span class="' + cls + '" style="width:' + Math.min(100, used * 100).toFixed(1) +
      '%"></span></div><div class="gauge-row"><span>사용 ' + pct(Math.min(used, 9.99), 0) + '</span><span>초기화까지 ' + duration(nextReset() - Date.now()) + '</span></div>');
  } else setHTML('limit-gauge', '<div class="gauge-row"><span>계좌 정보 없음</span></div>');
  setText('limit-caption', limit ? when(nextReset(), {date: false}) + ' ' + zoneName() + ' 초기화' : '사용 안 함');

  // 청산 사유
  const groups = s.by_reason || [];
  const scale = Math.max(1, ...groups.map(g => Math.abs(g.pnl)));
  setHTML('reason-bars', groups.length ? groups.map(g => '<div class="reason"><span>' + esc(label(exits, g.reason)) + '</span><div class="track"><em>' + g.trades +
    '건 · 승률 ' + pct(g.wins / g.trades, 0) + '</em><i class="' + (g.pnl >= 0 ? 'gain' : 'loss') + '" style="width:' + (Math.abs(g.pnl) / scale * 50).toFixed(1) +
    '%"></i></div><b class="' + tone(g.pnl) + '">' + susd(g.pnl) + '</b></div>').join('') : '<div class="empty-state">청산 기록이 없습니다.</div>');

  // 보유 포지션 카드
  setHTML('position-cards', positions.length ? positions.map(([symbol, p]) => positionCard(symbol, p, cfg)).join('')
    : '<div class="empty-state"><b>보유 포지션 없음</b>' + (paper.daily_locked ? '일일 손실 한도로 오늘은 신규 진입을 하지 않습니다.' : paper.halted ? '비상 정지 중입니다.' : '조건을 충족한 신호가 나오면 자동 진입합니다.') + '</div>');

  // 후보
  const frame = scan.scanned_timeframe || scan.timeframe;
  const candidates = scan.rows.filter(r => r.direction !== 'WAIT');
  const decisions = scan.decisions || {};
  const longs = candidates.filter(r => r.direction === 'LONG').length;
  setText('candidate-count', label(names, scan.scanned_strategy || scan.strategy) + ' · ' + (frame || '—') + ' · LONG ' + longs + ' · SHORT ' + (candidates.length - longs));
  const analyzed = scan.rows.filter(r => r.available_ms != null).length;
  table('candidates', [{label: '종목'}, {label: '방향'}, {label: '현재가'}, {label: '근거', cls: 'text'}, {label: '처리 결과'}],
    candidates.slice(0, 10).map(r => {
      const d = decisionText[decisions[r.symbol]];
      return {symbol: r.symbol, cells: [symCell(r.symbol), sideBadge(r.direction), price(r.price), reasonOf(r), d ? badge(d[0], d[1]) : badge('검토 대기')]};
    }), {empty: analyzed ? '지금은 진입 조건을 충족한 종목이 없습니다.' : '시장 분석 결과를 기다리는 중입니다.'});

  table('recent', [{label: '종목'}, {label: '방향'}, {label: '수익률'}, {label: '손익'}, {label: '사유'}, {label: '청산'}],
    (paper.journal || []).slice(0, 8).map(t => ({symbol: t.symbol, cells: [symCell(t.symbol), sideBadge(t.side),
      {text: spct(tradeReturn(t)), cls: tone(t.pnl)}, {text: susd(t.pnl), cls: tone(t.pnl)}, label(exits, t.reason), when(t.closed)]})));

  renderBreadth();
  const states = scan.rows.map(r => r.regime).filter(Boolean);
  const highs = states.filter(x => x === 'high_volatility').length;
  setHTML('market-kpis', [['전체 선물', scan.rows.length], ['분석 종목', analyzed], ['신호', candidates.length],
    ['변동성', states.length ? (highs >= states.length / 2 ? '고변동' : '저변동') + ' ' + pct(highs / states.length, 0) : '—']]
    .map(([k, v]) => '<div><span>' + esc(k) + '</span><b>' + esc(v) + '</b></div>').join(''));
  setText('overview', 'Bitget USDT 무기한 선물 · ' + label(names, scan.scanned_strategy || scan.strategy) + ' · ' + (frame || '—') + ' · 시간 표시 ' + zoneName());
}
const tradeReturn = t => finite(t.entry) && finite(t.qty) && t.entry * t.qty > 0 ? t.pnl / (t.entry * t.qty) : null;
function stopTake(p, cfg) {
  const stopPrice = finite(p.stop_price) ? p.stop_price : p.price * (1 - p.side * cfg.stop);
  const takePrice = finite(p.take_price) ? p.take_price : p.price * (1 + p.side * cfg.take);
  return [stopPrice, takePrice];
}
function positionCard(symbol, p, cfg) {
  const mark = p.mark ?? p.price, ret = p.side * (mark / p.price - 1), [stopPrice, takePrice] = stopTake(p, cfg);
  const lo = Math.min(stopPrice, takePrice), hi = Math.max(stopPrice, takePrice);
  const where = hi > lo ? Math.max(0, Math.min(1, (mark - lo) / (hi - lo))) : .5;
  const position = p.side === 1 ? where : 1 - where;
  const held = Date.now() - p.opened, left = cfg.hold_minutes * 60000 - held;
  return '<div class="pos" data-symbol="' + esc(symbol) + '" tabindex="0"><div class="pos-top"><strong>' + esc(symbol) + '</strong>' +
    sideBadge(p.side).html + '<span class="muted">' + esc(label(names, p.strategy)) + '</span><span class="pnl ' + tone(p.unrealized) + '">' +
    susd(p.unrealized) + ' · ' + spct(ret) + '</span></div><div class="range" title="손절 ↔ 익절"><i style="left:' + (position * 100).toFixed(1) +
    '%"></i></div><div class="range-labels"><span class="loss">손절 ' + price(stopPrice) + '</span><span>현재 ' + price(mark) +
    '</span><span class="gain">익절 ' + price(takePrice) + '</span></div><div class="pos-meta"><span>진입 <b>' + price(p.price) + '</b></span><span>명목 <b>' +
    usd(p.qty * mark) + '</b></span><span>보유 <b>' + duration(held) + '</b></span><span>만료까지 <b>' + duration(left) + '</b></span></div></div>';
}
function renderBreadth() {
  const changes = scan.rows.map(r => r.change_24h).filter(finite);
  if (!changes.length) { setHTML('breadth', '<div class="empty-state">시세 대기 중</div>'); return; }
  const counts = [changes.filter(v => v > 0).length, changes.filter(v => v < 0).length, changes.filter(v => v === 0).length];
  const median = [...changes].sort((a, b) => a - b)[Math.floor(changes.length / 2)];
  setHTML('breadth', '<div class="breadth-track">' + counts.map(c => '<span style="width:' + (c / changes.length * 100).toFixed(2) + '%"></span>').join('') +
    '</div><div class="breadth-legend">' + ['상승', '하락', '보합'].map((name, i) => '<span>' + name + ' ' + counts[i] + '<b class="' + ['gain', 'loss', ''][i] + '">' +
    pct(counts[i] / changes.length, 0) + '</b></span>').join('') + '<span>중앙값<b class="' + tone(median) + '">' + spct(median) + '</b></span></div>');
}

/* ── 스캐너 ────────────────────────────────────────── */
const columns = [
  {key: 'symbol', label: '종목', read: r => r.symbol, show: r => symCell(r.symbol)},
  {key: 'rank', label: '순위', read: r => r.candidate_rank, show: v => v ?? '—'},
  {key: 'direction', label: '신호', read: r => r.direction, show: v => sideBadge(v)},
  {key: 'price', label: '현재가', read: r => r.price, show: price},
  ...frames.map(f => ({key: f, label: f + ' 변동', read: r => r.changes?.[f], show: v => ({text: spct(v), cls: tone(v)})})),
  {key: 'change_24h', label: '24H 변동', read: r => r.change_24h, show: v => ({text: spct(v), cls: tone(v)})},
  {key: 'turnover', label: '24H 거래대금', read: r => r.turnover, show: v => finite(v) ? '$' + compact(v) : '—'},
  {key: 'rvol', label: 'RVOL', read: r => r.rvol, show: v => finite(v) ? num(v) + '×' : '—'},
  {key: 'rsi', label: 'RSI', read: r => r.rsi, show: v => ({text: num(v, 1), cls: v >= 70 ? 'loss' : v <= 30 ? 'gain' : ''})},
  {key: 'atr_pct', label: 'ATR %', read: r => r.atr_pct, show: v => pct(v)},
  {key: 'vwap_gap', label: 'VWAP 괴리', read: r => r.vwap_gap, show: v => ({text: spct(v), cls: tone(v)})},
  {key: 'zscore', label: 'Z-Score', read: r => r.zscore, show: v => num(v)},
  {key: 'cvd', label: 'CVD', read: r => r.cvd, show: v => ({text: compact(v), cls: tone(v)})},
  {key: 'imbalance', label: '호가 불균형', read: r => r.imbalance, show: v => ({text: spct(v, 1), cls: tone(v)})},
  {key: 'oi_change', label: 'OI 변화', read: r => r.oi_change, show: v => ({text: spct(v), cls: tone(v)})},
  {key: 'funding', label: '펀딩', read: r => r.funding_rate, show: v => ({text: spct(v, 4), cls: tone(v)})},
  {key: 'spread', label: '스프레드', read: r => r.spread_bps, show: v => finite(v) ? num(v, 1) + 'bp' : '—'},
  {key: 'regime', label: '변동성', read: r => r.regime, show: v => label(regimes, v)},
  {key: 'strategy', label: '전략', read: r => r.strategy, show: v => label(names, v)},
  {key: 'p_up', label: '상승 확률', read: r => r.p_up, show: v => pct(v, 1)},
  {key: 'p_down', label: '하락 확률', read: r => r.p_down, show: v => pct(v, 1)},
  {key: 'expectancy', label: '순기대수익', read: r => r.expected_return, show: v => ({text: spct(v), cls: tone(v)})},
  {key: 'reason', label: '판단', read: r => reasonOf(r), show: v => v, cls: 'text'},
  {key: 'timestamp', label: '시세 시각', read: r => r.timestamp, show: v => when(v, {seconds: true, date: false})},
];
const defaultHidden = ['1m', 'cvd', 'imbalance', 'spread', 'strategy', 'p_up', 'p_down', 'timestamp', 'zscore'];
const hiddenColumns = () => prefs.hiddenColumns ?? defaultHidden;
function changeSort(key) {
  sort = {key, sign: sort.key === key ? -sort.sign : ['symbol', 'rank', 'direction', 'strategy', 'regime', 'reason'].includes(key) ? 1 : -1};
  page = 0; renderScanner();
}
function renderColumnControls() {
  setHTML('column-options', columns.slice(1).map(c => '<label><input type="checkbox" data-column="' + esc(c.key) + '"' +
    (hiddenColumns().includes(c.key) ? '' : ' checked') + '>' + esc(c.label) + '</label>').join(''));
}
function renderScanner() {
  const preset = prefs.preset || 'all';
  for (const chip of document.querySelectorAll('[data-preset]')) chip.setAttribute('aria-pressed', String(chip.dataset.preset === preset));
  const term = el('search').value.trim().toUpperCase(), side = el('direction').value;
  const limits = [['min-turnover', 'turnover', 1], ['min-volatility', 'atr_pct', .01], ['min-expectancy', 'expected_return', .01]]
    .filter(([id]) => el(id).value !== '').map(([id, key, factor]) => [key, Number(el(id).value) * factor]);
  const filtered = scan.rows.filter(r => r.symbol.includes(term) && (!side || r.direction === side) &&
    (preset !== 'signals' || r.direction !== 'WAIT') && (preset !== 'analyzed' || r.available_ms != null) &&
    limits.every(([key, value]) => finite(r[key]) && r[key] >= value));
  const column = columns.find(c => c.key === sort.key) || columns[1];
  filtered.sort((a, b) => {
    const x = column.read(a), y = column.read(b);
    if (x == null || y == null) return x == null && y == null ? a.symbol.localeCompare(b.symbol) : x == null ? 1 : -1;
    return sort.sign * (typeof x === 'number' ? x - y : String(x).localeCompare(String(y))) || a.symbol.localeCompare(b.symbol);
  });
  const size = [20, 40, 80].includes(Number(prefs.pageSize)) ? Number(prefs.pageSize) : 20;
  page = Math.min(page, Math.max(0, Math.ceil(filtered.length / size) - 1));
  const first = page * size, hidden = hiddenColumns();
  const shown = columns.filter(c => c.key === 'symbol' || !hidden.includes(c.key));
  table('market-table', shown.map(c => ({label: c.label, key: c.key, cls: c.cls})), filtered.slice(first, first + size).map(r => ({
    symbol: r.symbol, cells: shown.map(c => c.key === 'symbol' ? c.show(r) : c.show(c.read(r)))})),
  {sortBy: sort, empty: preset === 'signals' ? '현재 매매 신호가 있는 종목이 없습니다.' : '조건을 충족한 종목이 없습니다.'});
  setText('range', filtered.length ? (first + 1) + '–' + Math.min(first + size, filtered.length) + ' / ' + filtered.length + '종목' : '0종목');
  setText('scanner-count', '신호 ' + scan.rows.filter(r => r.direction !== 'WAIT').length + ' · 분석 ' +
    scan.rows.filter(r => r.available_ms != null).length + ' · 전체 ' + scan.rows.length);
  setText('scan-rules', scan.formula ? (scan.scanned_formula || scan.formula) + '  ·  ' + (scan.scanned_timeframe || scan.timeframe) : '시장 수집 대기');
  el('previous').disabled = page === 0; el('next').disabled = first + size >= filtered.length;
}
function renderDistribution() {
  const histogram = (key, bins) => {
    const values = scan.rows.map(r => r[key]).filter(finite);
    return values.length ? bins.map((limit, i) => values.filter(v => (i === 0 || v >= bins[i - 1]) && v < limit).length) : [];
  };
  plot('distribution-chart', {series: [
    {values: histogram('rvol', [.5, 1, 1.5, 2, Infinity]), kind: 'bar', width: .3, shift: -.55, color: palette.blue},
    {values: histogram('atr_pct', [.005, .01, .015, .02, Infinity]), kind: 'bar', width: .3, shift: .55, color: palette.gold},
  ], zero: true, axis: v => num(v, 0), labels: ['<0.5 · <0.5%', '0.5–1 · 0.5–1%', '1–1.5 · 1–1.5%', '1.5–2 · 1.5–2%', '≥2 · ≥2%']});
}

/* ── 종목 분석 ──────────────────────────────────────── */
function openInstrument(symbol, frame) {
  if (!symbol) return;
  if (frames.includes(frame)) el('detail-frame').value = frame;
  el('symbol').value = symbol;
  selectedSymbol = symbol;
  chartHover = null;
  if (location.hash === '#analysis/' + symbol) loadInstrument(); else location.hash = 'analysis/' + symbol;
}
async function loadInstrument() {
  const symbol = el('symbol').value.trim().toUpperCase(), frame = el('detail-frame').value;
  renderFrameButtons();
  if (!symbol) { renderInstrument(); return; }
  selectedSymbol = symbol;
  lastDetailRefresh = Date.now();
  detailRequest?.abort();
  const controller = new AbortController();
  detailRequest = controller;
  if (detail?.symbol !== symbol || detail?.timeframe !== frame) { detail = null; renderInstrument(); setText('symbol-meta', symbol + ' · ' + frame + ' 불러오는 중…'); }
  try {
    const next = await request('/terminal/instrument?' + new URLSearchParams({symbol, frame}), {signal: controller.signal});
    if (detailRequest !== controller) return;
    detail = next; renderInstrument();
  } catch (error) { if (!controller.signal.aborted) setText('symbol-meta', error.message); }
}
function renderFrameButtons() {
  setHTML('frame-buttons', frames.map(f => '<button type="button" data-frame="' + f + '" aria-pressed="' + (el('detail-frame').value === f) + '">' + f + '</button>').join(''));
}
function renderInstrument() {
  const rows = detail?.candles || [], symbol = detail?.symbol || selectedSymbol, latest = rows.at(-1);
  const row = scan.rows.find(r => r.symbol === symbol), held = paper.positions?.[symbol];
  setText('instrument-title', symbol ? symbol + ' · ' + el('detail-frame').value : '확정 캔들');
  setText('symbol-meta', symbol ? rows.length + '개 확정 봉 · 마지막 ' + when(latest?.timestamp) + ' ' + zoneName() : '스캐너나 후보 목록에서 종목을 선택하세요.');
  setHTML('signal-badge', row ? sideBadge(row.direction).html : '');
  kv('instrument-signal', [
    ['판단', row ? reasonOf(row) : '스캐너 범위 밖'],
    ['처리 결과', label(Object.fromEntries(Object.entries(decisionText).map(([k, v]) => [k, v[0]])), scan.decisions?.[symbol]) || '—'],
    ['보유', held ? sideOf(held.side) + ' · ' + spct(held.side * ((held.mark ?? held.price) / held.price - 1)) : '없음', held ? tone(held.unrealized) : ''],
    ['현재가', price(row?.price)], ['24H 변동', spct(row?.change_24h), tone(row?.change_24h)],
    ['24H 거래대금', finite(row?.turnover) ? '$' + compact(row.turnover) : '—'],
    ['RSI 14', num(latest?.rsi14, 1)], ['ATR', price(latest?.atr14) + ' (' + pct(row?.atr_pct) + ')'],
    ['VWAP 괴리', spct(row?.vwap_gap), tone(row?.vwap_gap)], ['펀딩비', spct(latest?.funding_rate ?? row?.funding_rate, 4)],
    ['미결제약정', compact(latest?.open_interest)], ['변동성 상태', label(regimes, row?.regime)],
  ]);
  renderBook(detail?.book);
  table('predictions', [{label: '구간'}, {label: '상승'}, {label: '하락'}, {label: '순기대수익'}], [5, 10, 15, 30, 60].map(minutes => {
    const r = detail?.predictions?.find(item => item.minutes === minutes);
    return {cells: [minutes + '분', pct(r?.p_up, 1), pct(r?.p_down, 1), {text: spct(r?.expected_return), cls: tone(r?.expected_return)}]};
  }));
  renderModels();
  drawInstrument();
}
function renderBook(book) {
  setText('book-updated', book ? when(book.timestamp, {seconds: true, date: false}) : '관측 없음');
  if (!book) { setHTML('orderbook', '<div class="empty-state">이 종목은 호가를 구독하지 않습니다.</div>'); return; }
  const asks = book.asks.slice(0, 8).map(([p, q]) => [Number(p), Number(q)]), bids = book.bids.slice(0, 8).map(([p, q]) => [Number(p), Number(q)]);
  const maxQty = Math.max(1e-12, ...asks.map(a => a[1]), ...bids.map(b => b[1]));
  const line = (side, [p, q]) => '<div class="book-row ' + side + '"><i style="width:' + (q / maxQty * 100).toFixed(1) + '%"></i><span class="' +
    (side === 'ask' ? 'loss' : 'gain') + '">' + price(p) + '</span><span>' + compact(q) + '</span></div>';
  const bestAsk = asks[0]?.[0], bestBid = bids[0]?.[0], mid = (bestAsk + bestBid) / 2;
  setHTML('orderbook', [...asks].reverse().map(a => line('ask', a)).join('') + '<div class="book-mid"><span>' + price(mid) + '</span><small>스프레드 ' +
    (finite(mid) ? num((bestAsk - bestBid) / mid * 10000, 1) + 'bp' : '—') + '</small></div>' + bids.map(b => line('bid', b)).join(''));
}
let chartHover = null;
function drawInstrument() {
  const rows = (detail?.candles || []).slice(-120), series = key => rows.map(r => r[key]);
  const labels = rows.map(r => when(r.timestamp, {date: false}));
  plot('candle-chart', {series: [{values: rows, kind: 'candle'}, {values: series('ema20'), color: palette.blue}, {values: series('vwap_utc'), color: palette.gold}],
    labels, axis: price, hover: chartHover, empty: detail ? '저장된 캔들이 없습니다' : '종목을 선택하세요'});
  const c = rows[chartHover ?? rows.length - 1];
  setHTML('chart-readout', c ? '<b>' + esc(when(c.timestamp)) + '</b>O <b>' + price(c.open) + '</b>H <b>' + price(c.high) + '</b>L <b>' + price(c.low) +
    '</b>C <b class="' + (c.close >= c.open ? 'gain' : 'loss') + '">' + price(c.close) + '</b>' + (c.open ? spct(c.close / c.open - 1) : '') +
    ' · VOL <b>' + compact(c.volume) + '</b>' : '캔들 데이터 없음');
  const opts = {hover: chartHover};
  plot('volume-chart', {...opts, series: [{values: series('volume'), kind: 'bar', color: palette.blue, alpha: .7}], zero: true, axis: compact});
  plot('rsi-chart', {...opts, series: [{values: series('rsi14'), color: palette.gold}], guides: [30, 70], axis: v => num(v, 0)});
  plot('macd-chart', {...opts, series: [{values: series('macd_hist'), kind: 'bar', alpha: .6}, {values: series('macd'), color: palette.blue},
    {values: series('macd_signal'), color: palette.gold}], zero: true, axis: v => num(v, 3)});
  plot('cvd-chart', {...opts, series: [{values: series('cvd_observed_utc'), color: palette.blue}], axis: compact, empty: '체결 구독 종목만 표시'});
  plot('oi-chart', {...opts, series: [{values: series('open_interest'), color: palette.blue}], axis: compact});
  plot('funding-chart', {...opts, series: [{values: series('funding_rate'), color: palette.gold}], axis: v => spct(v, 3)});
}
function renderModels() {
  const modelNames = {log_return: '로그 수익률 평균', distribution: '수익률 분포', zscore: '가격 Z-Score', conditional: '조건부 상승 확률',
    autocorrelation: '자기상관', regression: '1차 자기회귀', correlation: '대표 종목 상관', mean_reversion: 'OU 평균회귀',
    volatility: 'GARCH 변동성'};
  const computed = Object.fromEntries((detail?.statistics || []).map(x => [x.name, x]));
  const show = v => v && typeof v === 'object' ? Object.entries(v).map(([k, x]) => k + ' ' + (finite(x) ? Math.abs(x) < .01 && x !== 0 ? x.toExponential(2) : num(x, 4) : '—')).join(' · ')
    : finite(v) ? Math.abs(v) < .01 && v !== 0 ? v.toExponential(2) : num(v, 4) : '—';
  table('models', [{label: '진단'}, {label: '결과', cls: 'text'}, {label: '표본'}, {label: '기간'}, {label: '상태'}],
    Object.entries(modelNames).map(([id, name]) => {
      const r = computed[id];
      return {cells: [name, show(r?.value), r?.samples ?? '—', r ? when(r.from) + ' ~ ' + when(r.to) : '—',
        r?.value != null ? badge('계산됨', 'long') : r ? badge('표본 부족', 'warn') : badge('데이터 부족')]};
    }), {empty: '종목을 선택하세요.'});
}

/* ── 모의매매 ──────────────────────────────────────── */
function renderPaper() {
  const cfg = paper.settings || {};
  setText('paper-balance', paper.enabled ? '평가자산 ' + usd(paper.equity) + ' USDT · 현금 ' + usd(paper.cash) + ' · 실현 ' + susd(paper.realized_pnl) +
    ' · 미실현 ' + susd(paper.unrealized_pnl) : '모의매매가 비활성 상태입니다.');
  table('positions', [{label: '종목'}, {label: '방향'}, {label: '전략'}, {label: '진입가'}, {label: '현재가'}, {label: '수익률'}, {label: '평가손익'},
    {label: '손절가'}, {label: '익절가'}, {label: '명목 USDT'}, {label: '보유'}, {label: '진입'}],
  Object.entries(paper.positions || {}).map(([symbol, p]) => {
    const mark = p.mark ?? p.price, ret = p.side * (mark / p.price - 1), [stopPrice, takePrice] = stopTake(p, cfg);
    return {symbol, cells: [symCell(symbol), sideBadge(p.side), label(names, p.strategy), price(p.price), price(mark), {text: spct(ret), cls: tone(ret)},
      {text: susd(p.unrealized), cls: tone(p.unrealized)}, {text: price(stopPrice), cls: 'loss'}, {text: price(takePrice), cls: 'gain'},
      usd(p.qty * mark), duration(Date.now() - p.opened), when(p.opened)]};
  }), {empty: '보유 포지션이 없습니다.'});
  kv('paper-settings', [['초기 자본', usd(cfg.capital) + ' USDT'], ['레버리지', num(cfg.leverage, 1) + '×'], ['포지션당 비중', pct(cfg.allocation, 0)],
    ['최대 포지션', cfg.max_positions], ['노출 상한', pct(cfg.max_exposure, 0)], ['일일 손실 한도', cfg.max_daily_loss ? pct(cfg.max_daily_loss, 1) : '없음'],
    ['손절', pct(cfg.stop, 1)], ['익절', pct(cfg.take, 1)], ['최대 보유', cfg.hold_minutes + '분'],
    ['신호 청산', cfg.exit_on_neutral ? '중립·반대 신호' : '반대 신호만'],
    ['재진입 대기', cfg.cooldown_minutes ? cfg.cooldown_minutes + '분' : '없음'],
    ['테이커 수수료', pct(cfg.taker_fee, 3)], ['슬리피지', pct(cfg.slippage, 3)]]);
  const held = Object.keys(paper.positions || {}).length;
  el('reset-account').disabled = !paper.enabled || held > 0;
  setText('reset-hint', !paper.enabled ? '모의매매가 꺼져 있습니다.' : held ? '보유 포지션 ' + held + '개가 있어 초기화할 수 없습니다. 먼저 상단의 비상 정지로 정리하세요.'
    : '현재 계좌: ' + (paper.summary?.closed_trades ?? 0) + '건 청산 · 누적 ' + spct(paper.net_pnl / capital()) + ' · 손절 ' + pct(cfg.stop, 1) + ' / 익절 ' + pct(cfg.take, 1) + ' / 보유 ' + cfg.hold_minutes + '분');
  renderPaperCharts();
}
function renderPaperCharts() {
  const daily = paper.pnl?.day || [], rules = paper.pnl?.strategy || [], cap = capital();
  plot('day-chart', {series: [{values: daily.map(d => d.pnl), kind: 'bar'}], zero: true, axis: v => num(v, 0),
    labels: daily.map(d => d.period.slice(5)), hover: el('day-chart')._hover, empty: '청산 기록 없음'});
  const colors = [palette.blue, palette.gold, palette.up, palette.down, '#b392f0', '#56d4dd'];
  const byDay = new Map((paper.summary?.strategy_daily || []).map(r => [r.day + '|' + r.strategy, r.pnl]));
  plot('strategy-chart', {series: rules.map((rule, i) => {
    let running = 0;
    return {values: [0, ...daily.map(d => { running += byDay.get(d.period + '|' + rule.period) || 0; return cap ? running / cap : null; })], color: colors[i % colors.length], width: 2};
  }), zero: true, axis: v => spct(v, 1), labels: ['', ...daily.map(d => d.period.slice(5))], empty: '청산 기록 없음'});
  setHTML('strategy-legend', rules.map((r, i) => '<b style="color:' + colors[i % colors.length] + '">━</b> ' + esc(label(names, r.period)) + ' ' +
    '<span class="' + tone(r.return_on_initial) + '">' + spct(r.return_on_initial) + '</span> · ' + r.trades + '건').join(' &nbsp; ') || '청산 기록 없음');
}

/* ── 매매일지 (서버 페이지 조회, 10건씩) ───────────── */
const JOURNAL_SIZE = 10;
let journalPage = 0, journal = null, journalRequest, journalOutcome = '';
async function loadJournal() {
  const params = new URLSearchParams({page: journalPage, size: JOURNAL_SIZE,
    symbol: el('journal-search').value.trim().toUpperCase().replace(/[^A-Z0-9_-]/g, ''), reason: el('journal-reason').value, outcome: journalOutcome});
  journalRequest?.abort();
  const controller = new AbortController();
  journalRequest = controller;
  try {
    const next = await request('/paper/journal?' + params, {signal: controller.signal});
    if (journalRequest !== controller) return;
    const pages = Math.max(1, Math.ceil(next.total / JOURNAL_SIZE));
    if (journalPage >= pages && next.total) { journalPage = pages - 1; return loadJournal(); }
    journal = next; renderJournal();
  } catch (error) {
    if (!controller.signal.aborted) table('journal-table', [{label: '매매일지'}], [], {empty: '불러오지 못했습니다: ' + error.message});
  }
}
function renderJournal() {
  if (!journal) { table('journal-table', [{label: '매매일지'}], [], {empty: '불러오는 중…'}); return; }
  const select = el('journal-reason'), reason = select.value;
  const wanted = '<option value="">모든 사유</option>' + journal.reasons.map(r => '<option value="' + esc(r) + '">' + esc(label(exits, r)) + '</option>').join('');
  if (select.dataset.sig !== wanted) { select.dataset.sig = wanted; select.innerHTML = wanted; select.value = journal.reasons.includes(reason) ? reason : ''; }
  const sum = journal.summary || {}, total = journal.total, pages = Math.max(1, Math.ceil(total / JOURNAL_SIZE));
  const counts = journal.counts || {};
  setText('tab-all', counts.all ?? '—'); setText('tab-win', counts.win ?? '—'); setText('tab-loss', counts.loss ?? '—');
  for (const tab of document.querySelectorAll('[data-outcome]')) tab.setAttribute('aria-selected', String(tab.dataset.outcome === journalOutcome));
  kpis('journal-kpis', [['거래', total + '건'], ['승률', pct(sum.win_rate, 1)], ['순손익', susd(sum.pnl), tone(sum.pnl)],
    ['평균 수익률', spct(sum.average_return), tone(sum.average_return)], ['수수료', usd(sum.fees)], ['평균 보유', duration(sum.average_hold_ms)]]);
  table('journal-table', [{label: '종목'}, {label: '방향'}, {label: '전략'}, {label: '진입가'}, {label: '청산가'}, {label: '수익률'}, {label: '순손익'},
    {label: '수수료'}, {label: '보유'}, {label: '사유'}, {label: '청산 시각'}],
  journal.trades.map(t => ({symbol: t.symbol, cells: [symCell(t.symbol), sideBadge(t.side), label(names, t.strategy), price(t.entry), price(t.exit),
    {text: spct(tradeReturn(t)), cls: tone(t.pnl)}, {text: susd(t.pnl), cls: tone(t.pnl)}, usd(t.fees), duration(t.closed - t.opened),
    label(exits, t.reason), when(t.closed, {seconds: true})]})), {empty: journalOutcome === 'win' ? '수익으로 끝난 거래가 없습니다.' : journalOutcome === 'loss' ? '손실로 끝난 거래가 없습니다.' : '조건에 맞는 청산 기록이 없습니다.'});
  const first = journal.page * JOURNAL_SIZE;
  setText('journal-range', total ? (first + 1) + '–' + Math.min(first + JOURNAL_SIZE, total) + ' / ' + total + '건' : '0건');
  setText('journal-page', (journal.page + 1) + ' / ' + pages + ' 페이지');
  el('journal-first').disabled = el('journal-prev').disabled = journal.page <= 0;
  el('journal-next').disabled = el('journal-last').disabled = journal.page >= pages - 1;
}
function goJournal(target) {
  const pages = Math.max(1, Math.ceil((journal?.total || 0) / JOURNAL_SIZE));
  journalPage = Math.max(0, Math.min(pages - 1, target));
  loadJournal();
}

/* ── AI 예측 모델 ─────────────────────────────────── */
let modelData = null;
async function loadModel() {
  try { modelData = await request('/terminal/model'); renderModel(); }
  catch (error) { setText('model-candidates', ''); toast('모델 정보를 불러오지 못했습니다: ' + error.message, 'bad'); }
}
const sdm = e => e && finite(e.S) ? num(e.S, 1) : '—';
function policyText(policy) {
  const [low, high] = policy?.vol_band || [null, null];
  if (low) return '출렁임 상위 ' + Math.round((1 - low) * 100) + '% 코인만';
  if (high) return '출렁임 상위 ' + Math.round((1 - high) * 100) + '% 코인 제외';
  return policy ? '모든 코인' : '—';
}
function policyText(policy) {
  const [low, high] = policy?.vol_band || [null, null];
  if (low) return '출렁임 상위 ' + Math.round((1 - low) * 100) + '% 코인만';
  if (high) return '출렁임 상위 ' + Math.round((1 - high) * 100) + '% 코인 제외';
  return policy ? '모든 코인' : '—';
}
function renderModel() {
  const d = modelData; if (!d) return;
  const m = d.model, st = d.status || {}, rep = m?.report || {};
  const banner = el('model-status');
  const statusText = st.state === 'training' ? '학습 중 — ' + (st.message || '') : st.state === 'failed' ? '최근 학습 실패: ' + st.message
    : !m ? '아직 학습된 모델이 없습니다. "지금 다시 학습"을 누르거나 전략을 AURA ML로 바꾸면 자동으로 학습합니다.'
    : !m.tradable ? (d.require_edge ? '선택된 모델의 검증·테스트 매매 기대수익이 양수가 아니어서 신규 진입을 보류합니다. 예측과 채점은 계속 기록합니다.'
      : '선택된 모델의 검증·테스트 매매 기대수익이 아직 음수입니다. 모의매매는 설정에 따라 예측대로 계속 진입하며, 점수판 결과로 계속 재학습합니다.') : '';
  banner.hidden = !statusText; banner.className = 'banner ' + (st.state === 'failed' || (m && !m.tradable) ? 'warn' : '');
  if (statusText) setHTML(banner, '<span>' + esc(statusText) + '</span>');
  el('model-train').disabled = st.state === 'training';
  setText('model-activate', d.active ? 'AURA ML 매매 중' : '이 모델로 매매');
  el('model-activate').disabled = d.active || !m;
  const minutes = m ? m.horizon * ({'1m': 1, '5m': 5, '15m': 15, '1H': 60}[m.timeframe] || 5) : null;
  kpis('model-kpis', m ? [
    ['선택 모델', label(modelKinds, m.kind), '', '모델 #' + m.model_id],
    ['예측·보유 기간', minutes + '분', '', m.horizon + '봉 · 후보 ' + (d.horizons || []).map(h => h * 5 + '분').join('/')],
    ['진입 기준', '|p| ≥ ' + pct(m.threshold, 2), '', '왕복 비용 ' + pct(m.cost, 2) + ' × ' + (m.policy?.k ?? '—')],
    ['매매 규칙 (자동 선택)', policyText(m.policy), '', m.policy?.sizing === 'inverse_vol' ? '투자 크기: 출렁임에 반비례' : '투자 크기: 동일'],
    ['매매 판정', m.tradable ? '기대수익 양수' : d.require_edge ? '진입 보류' : '진입 중 (기대수익 음수)', m.tradable ? 'gain' : 'loss', '검증·테스트 매매 기준'],
    ['학습 시각', when(m.trained_ms), '', d.retrain_hours + '시간마다 재학습'],
    ['학습 데이터', (rep.symbols ?? '—') + '종목', '', num(rep.rows?.all, 0) + '행 · ' + (rep.seconds ?? '—') + '초'],
  ] : [['모델', '없음', '', '학습 대기']]);
  setText('model-period', rep.period ? when(rep.period.from) + ' ~ ' + when(rep.period.to) + ' · 테스트 ' + when(rep.period.test_from) + '부터' : '');
  const rows = rep.candidates || [];
  const chosen = r => r.kind === rep.selected && (r.horizon ?? m?.horizon) === (rep.selected_horizon ?? m?.horizon);
  const sorted = [...rows].sort((a, b) => (b.selection_score ?? b.valid?.S ?? 0) - (a.selection_score ?? a.valid?.S ?? 0));
  table('model-candidates', [{label: '모델'}, {label: '기간'}, {label: '선택 점수'}, {label: '검증 S'}, {label: 'D'}, {label: 'M'}, {label: '실시간 S'},
    {label: '테스트 S'}, {label: 'D'}, {label: 'M'}, {label: '테스트 매매'}, {label: '평균 순수익'}, {label: '승률'}, {label: ''}], sorted.map(r => ({cells: [
      {text: label(modelKinds, r.kind), cls: 'sym'}, r.horizon ? r.horizon * 5 + '분' : '—',
      {text: num(r.selection_score ?? r.valid?.S, 1), cls: chosen(r) ? 'gain' : ''}, sdm(r.valid), num(r.valid?.D, 1), num(r.valid?.M, 1),
      r.live && r.live.n ? sdm(r.live) + ' (' + r.live.n + ')' : '—',
      sdm(r.test), num(r.test?.D, 1), num(r.test?.M, 1), r.test_trading ? r.test_trading.trades + '건' : '—',
      {text: spct(r.test_trading?.mean, 3), cls: tone(r.test_trading?.mean)}, pct(r.test_trading?.win_rate, 1),
      chosen(r) ? badge('선택', 'long') : '']})), {empty: '학습 결과가 없습니다.'});
  const live = d.live || {}, lt = live.trading || {};
  kpis('model-live', [['점수 S', sdm(live.all)], ['방향 D', num(live.all?.D, 1)], ['크기 M', num(live.all?.M, 1)],
    ['채점 완료', (live.resolved ?? 0) + '건', '', '대기 ' + (live.pending ?? 0) + '건'],
    ['진입 신호 평균 순수익', spct(lt.mean, 3), tone(lt.mean), (lt.signals ?? 0) + '건 · 승률 ' + pct(lt.win_rate, 1)]]);
  table('model-recent', [{label: '종목'}, {label: '예측 시각'}, {label: '기간'}, {label: '예측 p'}, {label: '실제 y'}, {label: '점수'}],
    (d.recent || []).map(r => ({symbol: r.symbol, cells: [symCell(r.symbol), when(r.decision_ms), duration(r.horizon_ms),
      {text: spct(r.prediction), cls: tone(r.prediction)}, r.realized == null ? badge('채점 대기') : {text: spct(r.realized), cls: tone(r.realized)},
      r.score == null ? '—' : {text: num(r.score * 100, 1), cls: r.score > 0 ? 'gain' : 'loss'}]})), {empty: '아직 기록된 예측이 없습니다.'});
}

/* ── 전략 · 백테스트 ───────────────────────────────── */
function fillSelect(id, items) {
  const select = el(id), current = select.value;
  select.replaceChildren(...items.map(([value, title]) => new Option(title, value)));
  if (items.some(([value]) => value === current)) select.value = current;
}
async function loadStrategies() {
  try {
    const result = await request('/terminal/strategies');
    const first = strategies === null;
    strategies = result;
    fillSelect('active-strategy', Object.keys(result.rules).map(key => [key, label(names, key)]));
    if (first) { el('active-strategy').value = result.active; el('strategy-frame').value = result.timeframe; }
    renderStrategies();
  } catch (error) { setText('strategy-result', error.message); }
}
function renderStrategies() {
  if (!strategies) return;
  const st = strategies;
  setText('strategy-risk', '공통 청산 규칙 — 손절 ' + pct(st.stop, 1) + ' · 익절 ' + pct(st.take, 1) + ' · 최대 보유 ' + st.max_hold + '분 · ' +
    (st.exit_on_neutral ? '중립 또는 반대 신호 시 청산' : '반대 신호 시 청산 (신호가 사라져도 보유 유지)') +
    (st.cooldown ? ' · 청산 후 ' + st.cooldown + '분 재진입 대기' : ''));
  const paperStats = paper.summary?.strategy_metrics || {};
  const keys = [st.active, ...Object.keys(st.rules).filter(k => k !== st.active), 'pair'];
  table('strategy-table', [{label: '전략'}, {label: '상태'}, {label: '진입 조건', cls: 'text'}, {label: '성과 출처'}, {label: '거래'}, {label: '승률'},
    {label: '거래당 기대수익'}, {label: '손익비'}, {label: 'MDD'}], [...new Set(keys)].map(name => {
    const stats = backtestByStrategy[name] || paperStats[name];
    return {cells: [{text: label(names, name), cls: 'sym'}, name === 'pair' ? badge('백테스트 전용') : st.active === name ? badge('활성 · ' + st.timeframe, 'long') : badge('대기'),
      st.rules[name] || '두 종목 로그가격 잔차 Z-Score ±2', backtestByStrategy[name] ? '백테스트' : stats ? '모의 청산' : '—',
      stats?.trades ?? '—', pct(stats?.win_rate, 1), {text: spct(stats?.expectancy, 3), cls: tone(stats?.expectancy)}, num(stats?.payoff_ratio), pct(stats?.max_drawdown)]};
  }));
}
const metricLabels = {trades: '거래 횟수', trades_per_day: '일평균 거래', return: '누적 수익률', cagr: 'CAGR', win_rate: '승률',
  average_win: '평균 수익 USDT', average_loss: '평균 손실 USDT', payoff_ratio: '손익비', profit_factor: 'Profit Factor',
  expectancy: '거래당 기대수익률', max_drawdown: 'MDD', sharpe: 'Sharpe', sortino: 'Sortino', calmar: 'Calmar',
  max_loss_streak: '최대 연속 손실', fees: '수수료 USDT', funding: '펀딩 USDT', average_hold_minutes: '평균 보유 분', ending_equity: '종료 평가자산'};
const ratios = new Set(['return', 'cagr', 'win_rate', 'expectancy', 'max_drawdown']);
async function runBacktest(event) {
  event.preventDefault();
  const button = el('run-backtest'), fields = new FormData(event.currentTarget);
  const parse = name => Date.parse(fields.get(name) + 'T00:00:00Z');
  const start = parse('start'), end = Math.min(parse('end') + DAY, Date.now());
  if (!finite(start) || !finite(end) || start >= end) { setText('backtest-status', '시작일과 종료일을 확인하세요.'); return; }
  const options = new URLSearchParams({start, end});
  for (const name of ['symbol', 'frame', 'strategy_name', 'capital', 'leverage']) options.set(name, fields.get(name) || 'ALL');
  options.set('present_cohort', fields.has('present_cohort'));
  button.disabled = true; button.textContent = '평가 중…';
  const began = Date.now();
  setText('backtest-status', '평가 중입니다. 종목 수에 따라 시간이 걸립니다.');
  try {
    const result = await request('/terminal/backtest?' + options);
    const key = fields.get('strategy_name'), selected = result.strategies[key];
    if (!selected?.metrics) throw new Error(selected?.reason || '백테스트 결과 없음');
    const m = selected.metrics;
    backtestByStrategy[key] = m;
    setText('backtest-status', label(names, key) + ' · ' + result.symbols_with_candles.length + '개 종목 · ' +
      (result.universe === 'present_cohort' ? '현재 코호트 (생존 편향 가능)' : '시점별 관측 종목') + ' · ' + ((Date.now() - began) / 1000).toFixed(1) + '초');
    kpis('backtest-kpis', [['누적 수익률', spct(m.return), tone(m.return)], ['거래', m.trades + '건', '', num(m.trades_per_day, 1) + '건/일'],
      ['승률', pct(m.win_rate, 1)], ['Profit Factor', num(m.profit_factor)], ['MDD', pct(m.max_drawdown), 'loss'],
      ['Sharpe', num(m.sharpe)], ['수수료', usd(m.fees)]]);
    table('backtest-metrics', [{label: '지표'}, {label: '결과'}], Object.entries(m).map(([k, v]) => ({cells: [label(metricLabels, k), ratios.has(k) ? spct(v) : num(v)]})));
    table('backtest-trades', [{label: '종목'}, {label: '방향'}, {label: '수익률'}, {label: '순손익'}, {label: '보유'}, {label: '사유'}, {label: '청산'}],
      (selected.recent_trades || []).slice().reverse().map(t => ({symbol: t.symbol, cells: [symCell(t.symbol), sideBadge(t.side),
        {text: spct(tradeReturn(t)), cls: tone(t.pnl)}, {text: susd(t.pnl), cls: tone(t.pnl)}, duration(t.closed - t.opened), label(exits, t.reason), when(t.closed)]})),
    {empty: '거래 없음'});
  } catch (error) {
    setText('backtest-status', '실패: ' + error.message);
    kpis('backtest-kpis', []); table('backtest-metrics', [{label: '지표'}, {label: '결과'}], []); table('backtest-trades', [{label: '종목'}], []);
  } finally { button.disabled = false; button.textContent = '백테스트 실행'; }
}

/* ── 데이터 · 설정 ─────────────────────────────────── */
async function loadInventory() {
  try {
    const data = await request('/terminal/data');
    const kinds = {candles: 'OHLCV 캔들', tickers: '티커', fills: '체결', books: '호가', funding: '펀딩 정산', liquidations: '강제청산', open_interest_history: '미결제약정 이력'};
    table('inventory', [{label: '데이터'}, {label: '레코드 수'}, {label: '최신 시각'}, {label: '경과'}],
      data.tables.map(r => ({cells: [label(kinds, r.name), num(r.count, 0), when(r.latest, {seconds: true}), ago(r.latest)]})));
  } catch (error) { table('inventory', [{label: '데이터'}], [], {empty: error.message}); }
}
function renderPipeline() {
  const p = scan.pipeline || {}, ms = v => finite(v) ? num(v, 0) + 'ms' : '—';
  kpis('pipeline-metrics', [
    ['전체 시장', p.market, '', '시세 ' + ms(p.market_ms)], ['1차 유동성', p.first, '', '통과 ' + (p.eligible ?? '—') + ' · ' + ms(p.filter_ms)],
    ['2차 분석', p.analyzed, '', '선정 ' + (p.second ?? '—') + ' · ' + ms(p.analysis_ms)], ['정밀 분석', p.precision, '', ms(p.precision_ms)],
    ['매매 가능', p.tradable, '', '정밀 판정 통과'], ['보유 종목', p.held, '', '모의계좌'],
    ['REST 호출', finite(p.rest_calls) ? num(p.rest_calls, 0) : '—', '', 'WS 메시지 ' + (p.ws_messages ?? '—')],
    ['CPU', finite(p.cpu_percent) ? num(p.cpu_percent, 1) + '%' : '—', '', '서버 프로세스'],
    ['메모리', finite(p.memory_mib) ? num(p.memory_mib, 0) + ' MiB' : '—', '', '캐시 ' + (p.cached_windows ?? '—') + '개'],
  ]);
}
function renderSettings() {
  const cfg = paper.settings || {};
  kv('server-settings', [['모의계좌', paper.enabled ? '활성' : '비활성'], ['초기 자본', usd(cfg.capital) + ' USDT'], ['레버리지', num(cfg.leverage, 1) + '×'],
    ['최대 포지션', cfg.max_positions], ['노출 상한', pct(cfg.max_exposure, 0)], ['일일 손실 한도', cfg.max_daily_loss ? pct(cfg.max_daily_loss, 1) : '없음'],
    ['최소 24H 거래대금', '$' + compact(scan.filters?.minimum_turnover)], ['최대 스프레드', num(scan.filters?.max_spread_bps, 0) + 'bp']]);
  const form = el('pipeline-settings'), active = scan.pipeline?.settings;
  if (active && !form.dataset.edited) for (const [name, value] of Object.entries(active)) if (form.elements[name]) form.elements[name].value = value;
}

/* ── 라우팅 · 갱신 ─────────────────────────────────── */
function renderCurrent() {
  renderChrome();
  if (view === 'dashboard') renderDashboard();
  if (view === 'scanner') { renderScanner(); renderDistribution(); }
  if (view === 'analysis') renderInstrument();
  if (view === 'strategy') renderStrategies();
  if (view === 'paper') renderPaper();
  if (view === 'journal') loadJournal();
  if (view === 'model') loadModel();
  if (view === 'data') renderPipeline();
  if (view === 'settings') renderSettings();
}
const viewNames = new Set(['dashboard', 'scanner', 'analysis', 'model', 'strategy', 'backtest', 'paper', 'journal', 'data', 'settings']);
function route() {
  const [requested, arg] = location.hash.slice(1).split('/'), next = viewNames.has(requested) ? requested : 'dashboard';
  const symbol = next === 'analysis' && /^[A-Za-z0-9_-]{1,32}$/.test(arg || '') ? arg.toUpperCase() : '';
  if (symbol && symbol !== selectedSymbol) { selectedSymbol = symbol; el('symbol').value = symbol; chartHover = null; if (next === view) loadInstrument(); }
  if (next === view) return;
  if (view === 'analysis') detailRequest?.abort();
  const previous = view;
  view = next;
  for (const section of document.querySelectorAll('.view')) section.hidden = section.id !== view;
  for (const button of document.querySelectorAll('#navigation button')) {
    if (button.dataset.view === view) button.setAttribute('aria-current', 'page'); else button.removeAttribute('aria-current');
  }
  if (previous) { const h = el(view).querySelector('h1'); h.tabIndex = -1; h.focus({preventScroll: true}); window.scrollTo(0, 0); }
  renderCurrent();
  if (view === 'analysis') { renderFrameButtons(); if (selectedSymbol) loadInstrument(); }
  if (view === 'strategy') loadStrategies();
  if (view === 'data') loadInventory();
}
async function refresh() {
  if (refreshBusy) return;
  refreshBusy = true;
  try {
    [scan, paper] = await Promise.all([request('/scanner'), request('/paper')]);
    scan.filters ||= {};
    lastOk = Date.now();
    el('notice').hidden = true;
    renderCurrent();
    if (view === 'analysis' && selectedSymbol && Date.now() - lastDetailRefresh >= 60000) loadInstrument();
  } catch {
    el('notice').hidden = false;
    setText('notice', '서버 응답이 없습니다' + (lastOk ? ' (마지막 수신 ' + ago(lastOk) + ')' : '') + '. 표시된 값은 마지막으로 받은 데이터입니다.');
    renderChrome();
  } finally { refreshBusy = false; }
}
function setRefreshTimer() {
  clearInterval(timer);
  timer = setInterval(refresh, 1000 * ([5, 15, 30].includes(Number(prefs.refresh)) ? Number(prefs.refresh) : 5));
}

/* ── 이벤트 ────────────────────────────────────────── */
function armHalt(on) {
  haltArmed = on;
  el('halt-confirm').hidden = !on;
  el('halt').hidden = on;
  if (on) el('halt-no').focus();
}
async function sendHalt(stop) {
  el('halt').disabled = true; el('halt-yes').disabled = true;
  try {
    await request('/paper/halt?enabled_stop=' + stop, {method: 'POST', headers: {'X-Quant-Action': 'paper-control'}});
    toast(stop ? '비상 정지했습니다. 보유 포지션을 청산했습니다.' : '모의매매를 재개했습니다.', 'good');
    armHalt(false);
    await refresh();
  } catch (error) { toast('실패: ' + error.message, 'bad'); }
  finally { el('halt').disabled = !paper.enabled; el('halt-yes').disabled = false; }
}
function armReset(on) {
  el('reset-confirm').hidden = !on;
  el('reset-account').hidden = on;
  if (on) el('reset-no').focus();
}
el('reset-account').addEventListener('click', () => armReset(true));
el('reset-no').addEventListener('click', () => armReset(false));
el('reset-yes').addEventListener('click', async () => {
  el('reset-yes').disabled = true;
  try {
    const capitalValue = Number(el('reset-capital').value);
    const query = finite(capitalValue) && capitalValue > 0 ? '?capital=' + capitalValue : '';
    const result = await request('/paper/reset' + query, {method: 'POST', headers: {'X-Quant-Action': 'paper-control'}});
    toast('이전 계좌를 #' + result.archived_account + '로 보관하고 새 모의계좌를 시작했습니다.', 'good');
    armReset(false);
    await refresh();
  } catch (error) { toast('실패: ' + error.message, 'bad'); }
  finally { el('reset-yes').disabled = false; }
});
el('halt').addEventListener('click', () => paper.halted ? sendHalt(false) : armHalt(true));
el('halt-yes').addEventListener('click', () => sendHalt(true));
el('halt-no').addEventListener('click', () => armHalt(false));
document.addEventListener('keydown', event => { if (event.key === 'Escape') { if (haltArmed) armHalt(false); armReset(false); } });

for (const button of document.querySelectorAll('[data-view]')) button.addEventListener('click', () => {
  location.hash = button.dataset.view + (button.dataset.view === 'analysis' && selectedSymbol ? '/' + selectedSymbol : '');
});
document.addEventListener('click', event => {
  const sorter = event.target.closest('th button[data-sort]');
  if (sorter) { changeSort(sorter.dataset.sort); return; }
  const target = event.target.closest('[data-symbol]');
  if (target && target.closest('table.clickable, .position-cards')) {
    openInstrument(target.dataset.symbol, target.closest('#candidates') ? scan.scanned_timeframe || scan.timeframe : undefined);
  }
  const frame = event.target.closest('[data-frame]');
  if (frame) { el('detail-frame').value = frame.dataset.frame; chartHover = null; loadInstrument(); }
  const preset = event.target.closest('[data-preset]');
  if (preset) { prefs.preset = preset.dataset.preset; savePrefs(); page = 0; renderScanner(); }
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Enter') return;
  const target = event.target.closest?.('[data-symbol]');
  if (target && target.matches('tr, .pos')) openInstrument(target.dataset.symbol);
});
el('column-options').addEventListener('change', event => {
  const key = event.target.dataset.column;
  if (!key) return;
  prefs.hiddenColumns = [...new Set([...hiddenColumns().filter(k => k !== key), ...(event.target.checked ? [] : [key])])];
  savePrefs(); renderScanner();
});
for (const id of ['search', 'direction', 'min-turnover', 'min-volatility', 'min-expectancy']) el(id).addEventListener('input', () => { page = 0; renderScanner(); });
el('previous').addEventListener('click', () => { page--; renderScanner(); });
el('next').addEventListener('click', () => { page++; renderScanner(); });
let journalTyping;
el('journal-search').addEventListener('input', () => { clearTimeout(journalTyping); journalTyping = setTimeout(() => { journalPage = 0; loadJournal(); }, 250); });
el('journal-reason').addEventListener('change', () => { journalPage = 0; loadJournal(); });
for (const tab of document.querySelectorAll('[data-outcome]')) tab.addEventListener('click', () => {
  journalOutcome = tab.dataset.outcome; journalPage = 0;
  for (const other of document.querySelectorAll('[data-outcome]')) other.setAttribute('aria-selected', String(other === tab));
  loadJournal();
});
el('journal-first').addEventListener('click', () => goJournal(0));
el('journal-prev').addEventListener('click', () => goJournal(journalPage - 1));
el('journal-next').addEventListener('click', () => goJournal(journalPage + 1));
el('journal-last').addEventListener('click', () => goJournal(Infinity));
el('instrument-form').addEventListener('submit', event => { event.preventDefault(); openInstrument(el('symbol').value.trim().toUpperCase()); });
hoverable('candle-chart', index => { if (chartHover !== index) { chartHover = index; drawInstrument(); } });
hoverable('performance-chart', (index, event) => {
  const canvas = el('performance-chart'), curve = paper.summary?.equity_curve || [], cap = capital();
  canvas._hover = index; renderDashboardChartOnly();
  if (index == null || !event) { tip('performance-chart'); return; }
  const point = index === 0 ? [curve[0]?.[0], cap] : curve[index - 1];
  tip('performance-chart', point ? '<b>' + esc(when(point[0])) + '</b><br>' + usd(point[1]) + ' USDT · <span class="' + tone(point[1] - cap) + '">' + spct(point[1] / cap - 1) + '</span>' : '', event);
});
hoverable('day-chart', (index, event) => {
  const canvas = el('day-chart'), day = paper.pnl?.day?.[index];
  canvas._hover = index; renderPaperCharts();
  tip('day-chart', day ? '<b>' + esc(day.period) + '</b><br><span class="' + tone(day.pnl) + '">' + susd(day.pnl) + '</span> USDT · ' + day.trades + '건' : '', event);
});
function renderDashboardChartOnly() { if (view === 'dashboard') renderDashboard(); }
el('strategy-form').addEventListener('submit', async event => {
  event.preventDefault();
  const params = new URLSearchParams({name: el('active-strategy').value, frame: el('strategy-frame').value});
  try {
    await request('/terminal/strategy?' + params, {method: 'POST', headers: {'X-Quant-Action': 'paper-control'}});
    setText('strategy-result', '적용됨 — 다음 스캔부터 사용합니다.');
    toast(label(names, el('active-strategy').value) + ' · ' + el('strategy-frame').value + ' 전략을 적용했습니다.', 'good');
    await loadStrategies();
  } catch (error) { setText('strategy-result', error.message); toast('실패: ' + error.message, 'bad'); }
});
el('pipeline-settings').addEventListener('input', () => { el('pipeline-settings').dataset.edited = 'true'; });
el('pipeline-settings').addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const values = Object.fromEntries(Array.from(new FormData(form), ([key, value]) => [key, Number(value)]));
  try {
    scan.pipeline = await request('/terminal/pipeline-settings', {method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Quant-Action': 'paper-control'}, body: JSON.stringify(values)});
    delete form.dataset.edited;
    setText('pipeline-save', '저장됨'); toast('스캐너 설정을 저장했습니다.', 'good');
    renderSettings();
  } catch (error) { setText('pipeline-save', error.message); toast('실패: ' + error.message, 'bad'); }
});
el('backtest-form').addEventListener('submit', runBacktest);
el('model-train').addEventListener('click', async () => {
  try { await request('/terminal/model/train', {method: 'POST', headers: {'X-Quant-Action': 'paper-control'}}); toast('재학습을 시작합니다. 1~3분 걸립니다.', 'good'); setTimeout(loadModel, 1500); }
  catch (error) { toast('실패: ' + error.message, 'bad'); }
});
el('model-activate').addEventListener('click', async () => {
  try {
    await request('/terminal/strategy?' + new URLSearchParams({name: 'aura_ml', frame: modelData?.model?.timeframe || '5m'}),
      {method: 'POST', headers: {'X-Quant-Action': 'paper-control'}});
    toast('AURA ML 전략을 적용했습니다. 다음 스캔부터 예측으로 매매합니다.', 'good'); loadModel();
  } catch (error) { toast('실패: ' + error.message, 'bad'); }
});
el('inventory-refresh').addEventListener('click', loadInventory);
el('refresh-interval').value = Number(prefs.refresh) || 5;
el('page-size').value = Number(prefs.pageSize) || 20;
el('time-zone').value = prefs.tz === 'utc' ? 'utc' : 'kst';
el('refresh-interval').addEventListener('change', () => { prefs.refresh = Number(el('refresh-interval').value); savePrefs(); setRefreshTimer(); });
el('page-size').addEventListener('change', () => { prefs.pageSize = Number(el('page-size').value); savePrefs(); page = 0; renderScanner(); });
el('time-zone').addEventListener('change', () => { prefs.tz = el('time-zone').value; savePrefs(); for (const c of document.querySelectorAll('canvas')) c._sig = null; renderCurrent(); });
el('reset-columns').addEventListener('click', () => { delete prefs.hiddenColumns; savePrefs(); renderColumnControls(); toast('기본 컬럼으로 복원했습니다.'); });
fillSelect('strategy-frame', frames.map(f => [f, f]));
fillSelect('backtest-frame', frames.map(f => [f, f]));
fillSelect('backtest-strategy', Object.entries(names).filter(([key]) => key !== 'aura_ml'));
el('backtest-frame').value = '5m';
el('backtest-form').elements.end.value = new Date().toISOString().slice(0, 10);
el('backtest-form').elements.start.value = new Date(Date.now() - 7 * DAY).toISOString().slice(0, 10);
window.addEventListener('hashchange', route);
let resizeFrame;
window.addEventListener('resize', () => { cancelAnimationFrame(resizeFrame); resizeFrame = requestAnimationFrame(renderCurrent); });
setInterval(() => { if (lastOk) setText('updated', ago(lastOk)); }, 1000);
renderColumnControls();
route();
setRefreshTimer();
refresh();
