const el = id => document.getElementById(id);
const number = new Intl.NumberFormat('ko-KR', {maximumSignificantDigits: 8});
const money = new Intl.NumberFormat('ko-KR', {maximumFractionDigits: 2, minimumFractionDigits: 2});
const compact = new Intl.NumberFormat('ko-KR', {notation: 'compact', maximumFractionDigits: 2});
const finite = value => typeof value === 'number' && Number.isFinite(value);
const fmt = value => finite(value) ? number.format(value) : '—';
const usd = value => finite(value) ? money.format(value) : '—';
const pct = value => finite(value) ? (value * 100).toFixed(2) + '%' : '—';
const utc = value => finite(value) ? new Date(value).toISOString().slice(0,19).replace('T',' ') + ' UTC' : '—';
const ink = value => value > 0 ? 'gain' : value < 0 ? 'loss' : '';
const valueCell = (value, className = '') => ({value, className});
const signed = (raw, display = fmt) => valueCell(display(raw), ink(raw));
const direction = raw => valueCell(raw, raw === 'LONG' ? 'gain' : raw === 'SHORT' ? 'loss' : '');
const label = (dict, key) => dict[key] || key || '—';
const frames = ['1m','5m','15m','1H'];
const names = {momentum:'Momentum', mean_reversion:'Mean Reversion', volume_breakout:'Breakout', vwap:'VWAP',
  ema_cross:'EMA Cross', volume_spike:'Volume Spike', orderflow:'Order Flow', open_interest:'Open Interest',
  pair:'Statistical Arbitrage', ma_cross:'SMA Cross', bollinger:'Bollinger Bands', rsi_divergence:'RSI Divergence',
  liquidations:'Liquidations', probability:'Logistic Probability', regime_switch:'HMM Regime Switch'};
const reasons = {'entry conditions unmet':'진입 조건 미충족', 'missing or stale ticker':'최신 시세 없음',
  'liquidity shortlist limit':'1차 후보 한도', 'strategy shortlist limit':'2차 후보 한도',
  'precision shortlist limit':'정밀 후보 한도',
  'liquidity or spread filter':'유동성·스프레드 기준 미충족', 'missing or stale confirmed candle':'확정 봉 수집 대기',
  'insufficient observations or out-of-sample validation':'데이터 또는 검증 부족',
  stop:'손절', take:'익절', emergency:'비상 정지', daily_loss:'일일 손실 한도', timeout:'보유 시간 종료',
  signal:'전략 신호', liquidation:'모의 강제청산', unlisted:'거래 목록 제외', end:'평가 종료', pair_exit:'쌍 청산'};
const sectors = {low_volatility:'저변동', high_volatility:'고변동'};
const feeds = {starting:'대기', collecting:'수집 중', ready:'정상', partial:'일부 실패', error:'오류', external:'별도 수집기'};
const readPrefs = () => {
  try { return JSON.parse(localStorage.getItem('terminal-preferences') || '{}') || {}; }
  catch { return {}; }
};
const prefs = readPrefs();
const savePrefs = () => { try { localStorage.setItem('terminal-preferences', JSON.stringify(prefs)); } catch {} };
let scan = {rows:[], filters:{}}, paper = {enabled:false}, detail = null, strategies = null;
let view = '', selectedSymbol = '', page = 0, sort = {key:'rank',sign:1}, timer, detailRequest, refreshBusy = false;
let chartHover = null;
function node(id, value, tone) {
  const item = el(id);
  const text = value ?? '—';
  if (item.textContent !== String(text)) item.textContent = text;
  if (tone !== undefined && item.className !== tone) item.className = tone;
}
async function request(path, options) {
  const response = await fetch(path, {cache:'no-store', ...options});
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(typeof error.detail === 'string' ? error.detail : '요청 실패 (' + response.status + ')');
  }
  return response.json();
}
function table(id, columns, entries, {key, action, sortBy, empty = '표시할 기록이 없습니다.'} = {}) {
  const target = el(id);
  const signature = JSON.stringify(columns.map(c => typeof c === 'string' ? c : [c.key, c.label, sortBy?.key === c.key && sortBy.sign]));
  if (target.dataset.columns !== signature) {
    target.dataset.columns = signature;
    target.tHead?.remove();
    const head = target.createTHead().insertRow();
    for (const col of columns) {
      const th = document.createElement('th');
      th.scope = 'col';
      if (typeof col === 'string') th.textContent = col;
      else {
        const button = document.createElement('button');
        button.type = 'button';
        button.textContent = col.label + (sortBy?.key === col.key ? sortBy.sign === 1 ? ' ↑' : ' ↓' : '');
        button.addEventListener('click', () => changeSort(col.key));
        th.append(button);
        if (sortBy?.key === col.key) th.setAttribute('aria-sort', sortBy.sign === 1 ? 'ascending' : 'descending');
      }
      head.append(th);
    }
  }
  const body = target.tBodies[0] || target.createTBody();
  const prior = new Map(Array.from(body.rows, row => [row.dataset.key, row]));
  if (!entries.length) entries = [[valueCell(empty,'empty')]];
  entries.forEach((cells, index) => {
    const isEmpty = cells.length === 1 && cells[0]?.className === 'empty';
    const rowKey = String(isEmpty ? 'empty' : key ? key(cells,index) : index);
    const row = prior.get(rowKey) || document.createElement('tr');
    prior.delete(rowKey);
    row.dataset.key = rowKey;
    while (row.cells.length > cells.length) row.deleteCell(-1);
    cells.forEach((raw, i) => {
      const cell = row.cells[i] || row.insertCell();
      const item = raw !== null && typeof raw === 'object' ? raw : valueCell(raw);
      cell.colSpan = isEmpty ? columns.length : 1;
      if (cell.className !== item.className) cell.className = item.className;
      const text = String(item.value ?? '—');
      if (action && i === 0 && !isEmpty) {
        let button = cell.firstElementChild;
        if (!button) {
          button = document.createElement('button');
          button.type = 'button';
          button.addEventListener('click', () => action(row.dataset.symbol));
          cell.replaceChildren(button);
        }
        row.dataset.symbol = text;
        if (button.textContent !== text) button.textContent = text;
      } else if (cell.textContent !== text || cell.firstElementChild) cell.textContent = text;
    });
    if (body.rows[index] !== row) body.insertBefore(row, body.rows[index] || null);
  });
  for (const row of prior.values()) row.remove();
}
function kv(id, pairs) {
  const signature = JSON.stringify(pairs);
  if (el(id).dataset.values === signature) return;
  el(id).dataset.values = signature;
  el(id).replaceChildren(...pairs.flatMap(([name,value]) => {
    const dt = document.createElement('dt'), dd = document.createElement('dd');
    dt.textContent = name; dd.textContent = value ?? '—';
    return [dt,dd];
  }));
}
const columns = [
  ['symbol','종목',r => r.symbol], ['rank','순위',r => r.candidate_rank], ['direction','신호',r => r.direction,direction],
  ['price','현재가',r => r.price,fmt], ...frames.map(frame => [frame,frame + ' 변동',r => r.changes?.[frame],v => signed(v,pct)]),
  ['turnover','24H 거래대금',r => r.turnover,v => finite(v) ? compact.format(v) : '—'],
  ['rvol','RVOL',r => r.rvol,fmt], ['rsi','RSI',r => r.rsi,fmt], ['atr','ATR',r => r.atr,fmt],
  ['atr_pct','ATR %',r => r.atr_pct,pct], ['vwap_gap','VWAP 괴리',r => r.vwap_gap,v => signed(v,pct)],
  ['zscore','Z-Score',r => r.zscore,fmt], ['cvd','CVD',r => r.cvd,signed], ['imbalance','OBI',r => r.imbalance,v => signed(v,pct)],
  ['oi_change','OI 변화',r => r.oi_change,v => signed(v,pct)], ['funding','펀딩',r => r.funding_rate,v => signed(v,pct)],
  ['regime','시장 상태',r => r.regime,v => label(sectors,v)], ['strategy','전략',r => r.strategy,v => label(names,v)],
  ['p_up','상승 확률',r => r.p_up,pct], ['p_down','하락 확률',r => r.p_down,pct],
  ['expectancy','순기대수익',r => r.expected_return,v => signed(v,pct)],
  ['reason','판단 근거',r => r.decision_detail || label(reasons,r.reason)],
  ['timestamp','갱신 UTC',r => r.timestamp,utc],
].map(([key,label,read,display]) => ({key,label,read,display:display || (v => v)}));
function changeSort(key) {
  sort = {key, sign:sort.key === key ? -sort.sign : ['symbol','rank','direction','strategy','regime'].includes(key) ? 1 : -1};
  page = 0; renderScanner();
}
function renderColumnControls() {
  const container = el('column-options');
  container.replaceChildren(...columns.slice(1).map(column => {
    const checkbox = document.createElement('input'), name = document.createElement('label');
    checkbox.type = 'checkbox';
    checkbox.checked = !(prefs.hiddenColumns || []).includes(column.key);
    checkbox.addEventListener('change', () => {
      prefs.hiddenColumns = Array.from(new Set([...(prefs.hiddenColumns || []).filter(k => k !== column.key),
        ...(checkbox.checked ? [] : [column.key])]));
      savePrefs(); renderScanner();
    });
    name.append(checkbox,column.label);
    return name;
  }));
}
function renderScanner() {
  const term = el('search').value.trim().toUpperCase(), side = el('direction').value;
  const initial = [['min-turnover','turnover',1], ['min-volatility','atr_pct',.01], ['min-expectancy','expected_return',.01]];
  const filters = initial.filter(([id]) => el(id).value !== '').map(([id,key,factor]) => [key,Number(el(id).value)*factor]);
  const filtered = scan.rows.filter(r => r.symbol.includes(term) && (!side || r.direction === side) &&
    filters.every(([key, value]) => finite(r[key]) && r[key] >= value));
  const column = columns.find(c => c.key === sort.key);
  filtered.sort((a,b) => {
    const x = column.read(a), y = column.read(b);
    if (x == null || y == null) return x == null && y == null ? a.symbol.localeCompare(b.symbol) : x == null ? 1 : -1;
    return sort.sign * (typeof x === 'number' ? x - y : String(x).localeCompare(String(y))) || a.symbol.localeCompare(b.symbol);
  });
  const size = [20,40,80].includes(Number(prefs.pageSize)) ? Number(prefs.pageSize) : 20;
  page = Math.min(page, Math.max(0,Math.ceil(filtered.length / size)-1));
  const first = page * size;
  const shown = columns.filter(c => c.key === 'symbol' || !(prefs.hiddenColumns || []).includes(c.key));
  table('market-table',shown,filtered.slice(first, first+size).map(r => shown.map(c => c.display(c.read(r)))),
    {key:cells => cells[0], action:openInstrument, sortBy:sort, empty:'조건을 충족한 종목이 없습니다.'});
  node('range', filtered.length ? (first+1) + '–' + Math.min(first+size,filtered.length) + ' / ' + filtered.length : '0개');
  node('scanner-count', filtered.length + ' / ' + scan.rows.length + ' 종목');
  node('scan-rules', scan.formula ? (scan.scanned_formula || scan.formula) + ' · ' + (scan.scanned_timeframe || scan.timeframe) : '시장 수집 대기');
  el('previous').disabled = page === 0; el('next').disabled = first+size >= filtered.length;
}

const palette = {line:'#2b3838', muted:'#98aca8', blue:'#78c7fc', gold:'#f0c279', up:'#64e0ac', down:'#ff8e99'};
function canvasPlot(id, series, options = {}) {
  const canvas = el(id);
  if (!canvas.clientWidth || !canvas.clientHeight) return;
  const values = series.flatMap(s => s.values.flatMap(v => s.kind === 'candle' && v ? [v.high,v.low] : [v])).filter(finite);
  const signature = JSON.stringify([canvas.clientWidth,canvas.clientHeight,series, options]);
  if (canvas.renderSignature === signature) return;
  canvas.renderSignature = signature;
  const width = canvas.clientWidth, height = canvas.clientHeight, ratio = Math.min(window.devicePixelRatio || 1,2);
  canvas.width = Math.round(width*ratio); canvas.height = Math.round(height*ratio);
  const ctx = canvas.getContext('2d');
  ctx.scale(ratio,ratio); ctx.font = '10px Consolas, monospace';
  if (!values.length) {
    ctx.fillStyle = palette.muted; ctx.fillText('관측 데이터 없음',10,20); return;
  }
  const count = Math.max(...series.map(s => s.values.length));
  const extent = [...values,...(options.guides || []), ...(options.zero ? [0] : [])];
  const min = Math.min(...extent), max = Math.max(...extent), span = max-min || Math.abs(max)*.1 || 1;
  const left = 9, right = Math.max(left+1,width-62), top = 9, bottom = Math.max(top+1,height-21);
  const sample = (right-left)/count;
  const x = i => left + (i+.5)*sample;
  const y = v => bottom - ((v-min)/span)*(bottom-top);
  const stroke = (a,b,c,d,color) => {
    ctx.strokeStyle = color; ctx.beginPath(); ctx.moveTo(a,b); ctx.lineTo(c,d); ctx.stroke();
  };
  for (let t=0;t<4;t++) {
    const value = min + span*t/3;
    stroke(left,y(value),right,y(value),palette.line);
    ctx.fillStyle = palette.muted;
    ctx.fillText((options.format === 'pct' ? pct : fmt)(value),right+4,y(value)+3);
  }
  for (const guide of options.guides || []) stroke(left,y(guide),right,y(guide),'#405879');
  for (const s of series) {
    let moving = false;
    ctx.strokeStyle = s.color || palette.blue; ctx.beginPath();
    s.values.forEach((value,i) => {
      if (s.kind === 'candle') {
        const row = value;
        const color = row.close >= row.open ? palette.up : palette.down;
        stroke(x(i),y(row.low),x(i),y(row.high),color);
        ctx.fillStyle = color;
        const body = Math.max(1, sample*.62);
        ctx.fillRect(x(i)-body/2,Math.min(y(row.open),y(row.close)),body,Math.max(1,Math.abs(y(row.open)-y(row.close))));
      } else if (s.kind === 'bar' && finite(value)) {
        const barWidth = Math.max(1,sample*(s.group ? .32 : .64));
        ctx.fillStyle = s.color || (value < 0 ? palette.down : palette.up);
        ctx.fillRect(x(i)-barWidth/2+(s.shift || 0)*barWidth,Math.min(y(0),y(value)),barWidth,Math.max(1,Math.abs(y(value)-y(0))));
      } else if (s.kind !== 'bar') {
        if (!finite(value)) { moving = false; return; }
        if (!moving) ctx.moveTo(x(i),y(value)); else ctx.lineTo(x(i),y(value));
        moving = true;
      }
    });
    if (!s.kind) ctx.stroke();
  }
  const marks = options.labels || [];
  const stride = Math.max(1,Math.ceil(count/Math.max(2,Math.floor((right-left)/86))));
  ctx.fillStyle = palette.muted;
  marks.forEach((text,i) => { if (text && i%stride === 0) ctx.fillText(text,Math.max(left,x(i)-20),height-5); });
  if (Number.isInteger(options.hover)) stroke(x(options.hover),top,x(options.hover),bottom,'#829aba');
}

function renderHeader() {
  const stamps = scan.rows.map(r => r.timestamp).filter(finite);
  const freshest = scan.pipeline?.market_timestamp || (stamps.length ? Math.max(...stamps) : null);
  const collecting = scan.collection?.tickers;
  const online = freshest != null && Date.now()-freshest < 180000 && collecting !== 'error';
  node('api-state', online ? '관측 정상' : collecting === 'error' ? '오류' : '확인 대기', online ? 'good' : 'warn');
  node('ws-state', label({connected:'연결', connecting:'연결 중', reconnecting:'재접속 중',
    stale:'갱신 끊김', stopped:'중지', unreported:'상태 미보고'},scan.websocket),
    scan.websocket === 'connected' ? 'good' : 'warn');
  node('analysis-count', scan.rows.filter(r => r.available_ms != null).length + '/' + scan.rows.length);
  node('updated', utc(freshest));
  node('collect-state', label(feeds,scan.collection?.candles));
  node('paper-state', paper.enabled ? paper.halted ? '정지' : paper.daily_locked ? '손실 잠금' : '활성' : '비활성',
    paper.enabled && !paper.halted && !paper.daily_locked ? 'good' : '');
}
function pnlRows(rows) {
  return rows.map(t => [t.symbol, direction(t.side === 1 ? 'LONG' : 'SHORT'), label(names,t.strategy),
    signed(t.pnl,usd), label(reasons,t.reason), utc(t.closed)]);
}
const tradeHeaders = ['종목','방향','전략','순손익 USDT','청산 사유','청산 UTC'];
function renderMetrics(id, metrics) {
  const kpis = el(id);
  if (!kpis.children.length) for (const [key] of metrics) {
    const card = document.createElement('div'), title = document.createElement('span'), value = document.createElement('strong');
    card.className = 'kpi'; title.textContent = key; card.append(title,value); kpis.append(card);
  }
  metrics.forEach(([,value,tone],i) => {
    const item = kpis.children[i].lastElementChild, text = String(value ?? '—');
    if (item.textContent !== text) item.textContent = text;
    item.className = tone || '';
  });
}
function renderDashboard() {
  const rows = scan.rows, candidates = rows.filter(r => r.direction !== 'WAIT');
  const analyzed = rows.filter(r => r.available_ms != null).length;
  const states = rows.map(r => r.regime).filter(Boolean);
  const highs = states.filter(s => s === 'high_volatility').length;
  const summary = paper.summary || {}, capital = paper.settings?.capital;
  const roi = finite(capital) && finite(paper.net_pnl) ? paper.net_pnl / capital : null;
  const frame = scan.scanned_timeframe || scan.timeframe;
  const scanStatus = scan.collection?.tickers === 'error' ? '시세 오류'
    : !rows.length ? '시세 대기' : !analyzed ? '확정 봉 대기' : analyzed + '개 분석';
  renderMetrics('kpis', [
    ['오늘 모의 실현 손익 · USDT',usd(summary.today_realized),ink(summary.today_realized)],
    ['보유 포지션',paper.enabled ? Object.keys(paper.positions || {}).length + '개' : '—'],
    ['스캐너 상태',scanStatus,scan.collection?.tickers === 'error' ? 'loss' : ''],
  ]);
  renderMetrics('market-kpis', [
    ['전체 선물',rows.length],['분석 종목',analyzed],
    ['시장 상태',states.length ? highs >= states.length/2 ? '고변동' : '저변동' : '—'],
    ['오늘 진입',summary.today_entries],['누적 수익률',pct(roi),ink(roi)],
    ['승률',pct(summary.win_rate)],['MDD · 실현 기준',pct(summary.realized_mdd),'loss'],
  ]);
  node('overview','Bitget · USDT 무기한 선물 · ' + label(names,scan.scanned_strategy || scan.strategy) + ' · ' + (scan.scanned_timeframe || scan.timeframe || '—'));
  renderPipeline();
  const daily = paper.pnl?.day || [];
  let total = 0;
  const cumulative = daily.map(day => { total += day.pnl; return capital ? total/capital : null; });
  canvasPlot('performance-chart',[{values:[...(daily.length ? [0] : []),...cumulative],color:palette.blue}],
    {format:'pct',zero:true,labels:['',...daily.map(d => d.period.slice(5))]});
  renderBreadth(rows);
  const longs = candidates.filter(row => row.direction === 'LONG').length;
  const shorts = candidates.filter(row => row.direction === 'SHORT').length;
  node('candidate-count', 'LONG ' + longs + ' · SHORT ' + shorts +
    (candidates.length > 8 ? ' · 상위 8개 표시' : ''));
  table('candidates',['종목 상세','시간봉','방향','현재가','순기대수익','매매 판단 근거'],
    candidates.slice(0,8).map(r => [r.symbol,frame,direction(r.direction),fmt(r.price),
      signed(r.expected_return,pct),valueCell(r.decision_detail || label(names,r.strategy),'text')]),
    {key:cells => cells[0], action:symbol => openInstrument(symbol, scan.scanned_timeframe || scan.timeframe),
      empty:analyzed ? '진입 조건을 충족한 종목이 없습니다.' : '후보를 표시할 시장 분석 결과를 기다리고 있습니다.'});
  table('recent',tradeHeaders,pnlRows((paper.journal || []).slice(0,8)),{action:openInstrument});
}
function renderPaperCharts() {
  const daily = paper.pnl?.day || [], rules = paper.pnl?.strategy || [];
  const summary = paper.summary || {}, capital = paper.settings?.capital;
  canvasPlot('day-chart',[{values:daily.map(d => d.pnl),kind:'bar'}],{zero:true,labels:daily.map(d => d.period.slice(5))});
  const colors = [palette.blue,palette.gold,palette.up,palette.down,'#adabff','#80ccd0'];
  const strategyDays = new Map((summary.strategy_daily || []).map(row => [row.day + '|' + row.strategy,row.pnl]));
  const ruleSeries = rules.map((rule,i) => {
    let running = 0;
    return {values:[0,...daily.map(day => {
      running += strategyDays.get(day.period + '|' + rule.period) || 0;
      return capital ? running/capital : null;
    })],color:colors[i % colors.length]};
  });
  canvasPlot('strategy-chart',ruleSeries,{zero:true,format:'pct',labels:['',...daily.map(d => d.period.slice(5))]});
  node('strategy-legend',rules.map(r => label(names,r.period) + ' ' + pct(r.return_on_initial)).join(' · ') || '청산 기록 없음');
}
function renderDistribution() {
  const rows = scan.rows;
  const histogram = (key,bins) => {
    const values = rows.map(r => r[key]).filter(finite);
    return values.length ? bins.map((limit,i) => values.filter(v => (i===0 || v >= bins[i-1]) && v < limit).length) : [];
  };
  canvasPlot('distribution-chart',[
    {values:histogram('rvol',[.5,1,1.5,2,Infinity]),kind:'bar',group:true,shift:-.6,color:palette.blue},
    {values:histogram('atr_pct',[.005,.01,.015,.02,Infinity]),kind:'bar',group:true,shift:.6,color:palette.gold},
  ],{zero:true,labels:['<0.5','0.5–1','1–1.5','1.5–2','≥2']});
}
function renderPipeline() {
  const p = scan.pipeline || {}, ms = v => finite(v) ? fmt(v) + ' ms' : '—';
  const metrics = [
    ['전체 시장',p.market,ms(p.market_ms)],
    ['1차 유동성',p.first,'조건 통과 ' + fmt(p.eligible) + ' · ' + ms(p.filter_ms)],
    ['2차 분석',p.analyzed,'선정 ' + fmt(p.second) + ' · ' + ms(p.analysis_ms)],
    ['정밀 분석',p.precision,ms(p.precision_ms)],
    ['매매 가능',p.tradable,'정밀 판정 통과'],
    ['보유 종목',p.held,'모의계좌'],
    ['REST 호출 누적',p.rest_calls,'WS 구독 메시지 ' + fmt(p.ws_messages)],
    ['CPU',finite(p.cpu_percent) ? fmt(p.cpu_percent) + '%' : '—','서버 프로세스'],
    ['메모리',finite(p.memory_mib) ? fmt(p.memory_mib) + ' MiB' : '—','서버 RSS · 캐시 ' + fmt(p.cached_windows)],
  ];
  const container = el('pipeline-metrics');
  if (!container.children.length) for (const [label] of metrics) {
    const tile = document.createElement('div'), title = document.createElement('span');
    tile.className = 'kpi'; title.textContent = label;
    tile.append(title,document.createElement('strong'),document.createElement('small'));
    container.append(tile);
  }
  metrics.forEach(([,value,caption],i) => {
    const [,number,small] = container.children[i].children;
    const text = value == null ? '—' : String(value);
    if (number.textContent !== text) number.textContent = text;
    if (small.textContent !== caption) small.textContent = caption;
  });
}
function renderBreadth(rows) {
  const observations = rows.map(r => r.change_24h).filter(finite);
  const counts = [observations.filter(v => v > 0).length,observations.filter(v => v < 0).length,observations.filter(v => v === 0).length];
  const container = el('breadth'), signature = JSON.stringify(counts);
  if (container.dataset.counts === signature) return;
  container.dataset.counts = signature;
  if (!observations.length) { container.textContent = '관측 데이터 없음'; return; }
  const bar = document.createElement('div'), legend = document.createElement('div');
  bar.className = 'breadth-track'; legend.className = 'breadth-legend';
  counts.forEach((count,i) => {
    const segment = document.createElement('span'), entry = document.createElement('span'), strong = document.createElement('b');
    segment.style.width = count/observations.length*100 + '%'; bar.append(segment);
    entry.textContent = ['상승','하락','보합'][i] + ' ' + count + '개';
    strong.className = ['gain','loss','muted'][i]; strong.textContent = pct(count/observations.length);
    entry.append(strong); legend.append(entry);
  });
  container.replaceChildren(bar,legend);
}
function renderPaper() {
  node('paper-balance',paper.enabled ? '평가자산 ' + usd(paper.equity) + ' USDT · 누적 순손익 ' + usd(paper.net_pnl) + ' USDT · 실현 손익 ' + usd(paper.realized_pnl) +
    ' USDT · 보유 가격 손익 ' + usd(paper.unrealized_pnl) + ' USDT' : '모의매매가 비활성 상태입니다.');
  el('halt').disabled = !paper.enabled;
  node('halt',paper.halted ? '모의매매 재개' : '비상 정지');
  table('positions',['종목','방향','전략','진입가','평가가','수량','가격 손익','진입 UTC'],
    Object.entries(paper.positions || {}).map(([symbol, p]) => [symbol,direction(p.side === 1?'LONG':'SHORT'),
      label(names,p.strategy),fmt(p.price),fmt(p.mark),fmt(p.qty),signed(p.unrealized,usd),utc(p.opened)]),{key:c=>c[0],action:openInstrument});
}
function renderJournal() {
  const term = el('journal-search').value.trim().toUpperCase();
  table('journal-table',tradeHeaders,pnlRows((paper.journal || []).filter(t => t.symbol.includes(term))),{action:openInstrument});
}

function openInstrument(symbol, frame) {
  if (!symbol) return;
  if (frames.includes(frame)) el('detail-frame').value = frame;
  el('symbol').value = symbol;
  selectedSymbol = symbol;
  chartHover = null;
  if (view === 'analysis') loadInstrument();
  else location.hash = 'analysis';
}
async function loadInstrument() {
  const symbol = el('symbol').value.trim().toUpperCase();
  const frame = el('detail-frame').value;
  if (!symbol) { renderInstrument(); return; }
  selectedSymbol = symbol;
  detailRequest?.abort();
  const controller = new AbortController();
  detailRequest = controller;
  if (detail?.symbol !== symbol || detail?.timeframe !== frame) {
    detail = null; renderInstrument(); node('symbol-meta',symbol + ' · ' + frame + ' 조회 중');
  }
  try {
    const next = await request('/terminal/instrument?' + new URLSearchParams({symbol,frame}),{signal:controller.signal});
    if (detailRequest !== controller) return;
    detail = next; renderInstrument();
  } catch (error) {
    if (!controller.signal.aborted) node('symbol-meta',error.message);
  }
}
function renderInstrument() {
  const rows = detail?.candles || [], symbol = detail?.symbol || selectedSymbol;
  const latest = rows.at(-1), row = scan.rows.find(r => r.symbol === symbol);
  node('instrument-title',symbol ? symbol + ' · ' + el('detail-frame').value + ' 확정 봉' : '확정 캔들');
  node('symbol-meta',symbol ? rows.length + '봉 · 마지막 봉 ' + utc(latest?.timestamp) : '시장에서 종목을 선택하세요.');
  kv('instrument-signal',[['스캐너 신호',row?.direction],['전략',label(names,row?.strategy)],['시장 상태',label(sectors,row?.regime)],
    ['판단 근거',row?.decision_detail || label(reasons,row?.reason)],['ATR / ATR%',fmt(latest?.atr14)+' / '+pct(row?.atr_pct)],
    ['OBI',pct(latest?.order_book_imbalance)],['펀딩비',pct(latest?.funding_rate)],['OI',fmt(latest?.open_interest)],
    ['최신 수익률',pct(latest?.log_return)]]);
  const book = detail?.book;
  node('book-updated',book ? utc(book.timestamp) : '관측 없음');
  const levels = book ? Array.from({length:Math.max(book.bids.length,book.asks.length)},(_,i) => [
    valueCell(book.bids[i]?.[0],'gain'), fmt(Number(book.bids[i]?.[1])),
    valueCell(book.asks[i]?.[0],'loss'),fmt(Number(book.asks[i]?.[1]))]) : [];
  table('orderbook',['매수 가격','잔량','매도 가격','잔량'],levels);
  table('predictions',['구간','상승','하락','순기대수익'],[5,10,15,30,60].map(minutes => {
    const result = detail?.predictions.find(item => item.minutes === minutes);
    return [minutes + '분',result ? pct(result.p_up) : '계산 결과 없음',pct(result?.p_down),pct(result?.expected_return)];
  }));
  renderModels();
  drawInstrument();
}
function drawInstrument() {
  const rows = detail?.candles || [], chartRows = rows.slice(-120);
  const stamps = chartRows.map(r => utc(r.timestamp).slice(11,16));
  const series = key => chartRows.map(r=>r[key]);
  canvasPlot('candle-chart', [{values:chartRows,kind:'candle'},{values:series('ema20'),color:palette.blue},
    {values:series('vwap_utc'),color:palette.gold}], {labels:stamps,hover:chartHover});
  const candles = chartRows[chartHover] || chartRows.at(-1);
  node('chart-readout',candles ? utc(candles.timestamp) + '  O ' + fmt(candles.open) + '  H ' + fmt(candles.high) +
    '  L ' + fmt(candles.low) + '  C ' + fmt(candles.close) + '  VOL ' + fmt(candles.volume) : '캔들 데이터 없음');
  canvasPlot('volume-chart',[{values:series('volume'),kind:'bar',color:palette.blue}],{zero:true});
  canvasPlot('rsi-chart',[{values:series('rsi14'),color:palette.gold}],{guides:[30,70]});
  canvasPlot('macd-chart',[{values:series('macd_hist'),kind:'bar'},{values:series('macd'),color:palette.blue},
    {values:series('macd_signal'),color:palette.gold}],{zero:true});
  canvasPlot('cvd-chart',[{values:series('cvd_observed_utc'),color:palette.blue}]);
  canvasPlot('oi-chart',[{values:series('open_interest'),color:palette.blue}]);
  canvasPlot('funding-chart',[{values:series('funding_rate'),color:palette.gold}],{format:'pct'});
}
function renderModels() {
  const modelNames = {log_return:'로그 수익률 평균', distribution:'평균 및 표준편차', zscore:'가격 Z-Score',
    conditional:'조건부 확률', correlation:'종목 간 상관관계', autocorrelation:'자기상관', regression:'회귀분석',
    mean_reversion:'평균 회귀 분석', volatility:'변동성 예측', regime:'시장 상태 분류'};
  const computed = Object.fromEntries((detail?.statistics || []).map(x => [x.name,x]));
  const market = scan.rows.find(item => item.symbol === detail?.symbol);
  table('models',['모델','상태','결과','종목','사용 기간 UTC','표본 수','정확도','검증 기간','기대수익률','계산 UTC'],
    Object.entries(modelNames).map(([id,name]) => {
      const r = computed[id];
      const labelValue = r?.value && typeof r.value === 'object' ?
        Object.entries(r.value).map(([k,v]) => k + '=' + fmt(v)).join(' · ') : fmt(r?.value);
      const regime = id === 'regime' && market?.regime;
      return [name,r?.value != null ? '계산 완료' : r ? '표본 부족' : regime ? '스캐너 관측' : '화면 자동 계산 미구현',
        valueCell(regime ? label(sectors,market.regime) : labelValue,'text'),detail?.symbol,
        r ? utc(r.from) + ' ~ ' + utc(r.to) : '—',r?.samples,'—','—','—',utc(r?.calculated_at)];
    }));
}

let backtestByStrategy = {};
const metricLabels = {trades:'거래 횟수', trades_per_day:'일평균 거래', return:'누적 수익률', cagr:'CAGR',
  win_rate:'승률', average_win:'평균 수익', average_loss:'평균 손실', payoff_ratio:'손익비',
  profit_factor:'Profit Factor', expectancy:'거래당 기대수익률', max_drawdown:'MDD', sharpe:'Sharpe',
  sortino:'Sortino', calmar:'Calmar', max_loss_streak:'최대 연속 손실', fees:'수수료 USDT', funding:'펀딩 USDT',
  average_hold_minutes:'평균 보유 분', ending_equity:'종료 평가자산'};
const ratios = new Set(['return','cagr','win_rate','expectancy','max_drawdown']);
function fillSelect(id, items) {
  const select = el(id), current = select.value;
  select.replaceChildren(...items.map(([value,title]) => new Option(title,value)));
  if (items.some(([value]) => value === current)) select.value = current;
}
async function loadStrategies() {
  try {
    const result = await request('/terminal/strategies');
    const first = strategies === null;
    strategies = result;
    fillSelect('active-strategy',Object.keys(result.rules).map(key => [key,label(names,key)]));
    if (first) {
      el('active-strategy').value = result.active;
      el('strategy-frame').value = result.timeframe;
    }
    renderStrategies();
  } catch (error) { node('strategy-result',error.message); }
}
function renderStrategies() {
  if (!strategies) return;
  const paperRows = Object.fromEntries((paper.pnl?.strategy || []).map(r => [r.period,r]));
  const ordered = ['momentum','mean_reversion','volume_breakout','vwap','ema_cross','volume_spike','orderflow','open_interest','pair'];
  const keys = [...new Set([...ordered,...Object.keys(strategies.rules)])];
  table('strategy-table',['전략','활성화','시간봉','진입 조건','청산 조건','최대 보유','성과 출처','거래 횟수',
    '승률','기대수익률','손익비','MDD'],keys.map(name => {
    const active = strategies.active === name;
    const stats = backtestByStrategy[name] || paper.summary?.strategy_metrics?.[name];
    return [label(names,name), name === 'pair' ? '백테스트용' : active ? '활성' : '비활성',
      active ? strategies.timeframe : '—',
      valueCell(strategies.rules[name] || '두 종목 로그가격 잔차 Z-Score ±2','text'),
      valueCell('중립·반대 신호 / 손절 ' + pct(strategies.stop) + ' / 익절 ' + pct(strategies.take),'text'),
      (strategies.max_hold || '—') + '분',backtestByStrategy[name] ? '백테스트' : stats ? '모의 청산' : '—',
      stats?.trades ?? paperRows[name]?.trades,
      pct(stats?.win_rate),pct(stats?.expectancy),fmt(stats?.payoff_ratio),pct(stats?.max_drawdown)];
  }));
}
async function runBacktest(event) {
  event.preventDefault();
  const button = el('run-backtest'), fields = new FormData(event.currentTarget);
  const parse = name => Date.parse(fields.get(name)+'T00:00:00Z');
  const start = parse('start'), end = Math.min(parse('end')+86400000,Date.now());
  if (!finite(start) || !finite(end) || start >= end) { node('backtest-status','시작일과 종료일을 확인하세요.'); return; }
  const options = new URLSearchParams({start,end});
  for (const name of ['symbol','frame','strategy_name','capital','leverage']) options.set(name,fields.get(name) || 'ALL');
  options.set('present_cohort',fields.has('present_cohort'));
  button.disabled = true;
  node('backtest-status','평가 중입니다.');
  try {
    const result = await request('/terminal/backtest?' + options);
    const key = fields.get('strategy_name'), selected = result.strategies[key];
    if (!selected?.metrics) throw new Error(selected?.reason || '백테스트 결과 없음');
    backtestByStrategy[key] = selected.metrics;
    node('backtest-status',label(names,key) + ' · ' + result.symbols_with_candles.length + '개 종목 · ' +
      (result.universe === 'present_cohort' ? '현재 코호트 · 생존 편향 가능' : '시점별 관측 종목'));
    table('backtest-metrics',['지표','결과'],Object.entries(selected.metrics).map(([m,v]) =>
      [label(metricLabels,m),ratios.has(m)?pct(v):fmt(v)]));
    table('backtest-trades',tradeHeaders,pnlRows(selected.recent_trades || []),{action:openInstrument});
  } catch (error) {
    node('backtest-status',error.message);
    table('backtest-metrics',['지표','결과'],[]);
    table('backtest-trades',tradeHeaders,[]);
  } finally { button.disabled = false; }
}
async function loadInventory() {
  try {
    const data = await request('/terminal/data');
    const names = {candles:'OHLCV', tickers:'티커', fills:'체결', books:'호가', funding:'펀딩', liquidations:'강제청산',
      open_interest_history:'미결제약정 이력'};
    table('inventory',['데이터','레코드 수','최신 시각'],data.tables.map(r => [label(names,r.name),fmt(r.count),utc(r.latest)]));
  } catch (error) { table('inventory',['데이터'],[],{empty:error.message}); }
}
function renderSettings() {
  const settings = paper.settings || {};
  kv('server-settings',[['모의계좌',paper.enabled?'활성':'비활성'],['초기 자본',usd(settings.capital)],
    ['레버리지',fmt(settings.leverage)],['최대 포지션',fmt(settings.max_positions)],['노출 상한',pct(settings.max_exposure)],
    ['일일 손실 한도',pct(settings.max_daily_loss)],['최소 24h 거래대금',usd(scan.filters.minimum_turnover)],
    ['최대 스프레드 (bps)',fmt(scan.filters.max_spread_bps)]]);
  const form = el('pipeline-settings'), active = scan.pipeline?.settings;
  if (active && !form.dataset.edited) {
    for (const [name,value] of Object.entries(active)) if (form.elements[name]) form.elements[name].value = value;
  }
}
function renderCurrent() {
  renderHeader();
  if (view === 'dashboard') renderDashboard();
  if (view === 'scanner') { renderScanner(); renderDistribution(); }
  if (view === 'analysis') renderInstrument();
  if (view === 'strategy') renderStrategies();
  if (view === 'paper') { renderPaper(); renderPaperCharts(); }
  if (view === 'journal') renderJournal();
  if (view === 'settings') renderSettings();
}
const viewNames = new Set(['dashboard','scanner','analysis','strategy','backtest','paper','journal','data','settings']);
function route() {
  const requested = location.hash.slice(1);
  const next = viewNames.has(requested) ? requested : 'dashboard';
  if (next === view) return;
  if (view === 'analysis') detailRequest?.abort();
  const previousView = view;
  view = next;
  for (const section of document.querySelectorAll('.view')) section.hidden = section.id !== view;
  for (const button of document.querySelectorAll('#navigation button')) {
    if (button.dataset.view === view) button.setAttribute('aria-current','page');
    else button.removeAttribute('aria-current');
  }
  if (previousView) {
    const heading = el(view).querySelector('h1');
    heading.tabIndex = -1;
    heading.focus({preventScroll:true});
    window.scrollTo(0,0);
  }
  renderCurrent();
  if (view === 'analysis' && selectedSymbol) loadInstrument();
  if (view === 'strategy') loadStrategies();
  if (view === 'data') loadInventory();
}
async function refresh() {
  if (refreshBusy) return;
  refreshBusy = true;
  try {
    [scan,paper] = await Promise.all([request('/scanner'),request('/paper')]);
    el('notice').hidden = true;
    renderCurrent();
    if (view === 'analysis' && selectedSymbol && Date.now() - lastDetailRefresh >= 60000) {
      lastDetailRefresh = Date.now();
      loadInstrument();
    }
  } catch {
    el('notice').hidden = false;
    node('notice','서버 응답이 없습니다. 마지막으로 받은 데이터를 표시합니다.');
  } finally { refreshBusy = false; }
}
let lastDetailRefresh = 0;
function setRefreshTimer() {
  clearInterval(timer);
  timer = setInterval(refresh,1000 * ([5,15,30].includes(Number(prefs.refresh)) ? Number(prefs.refresh) : 5));
}
for (const button of document.querySelectorAll('[data-view]')) {
  button.addEventListener('click', () => { location.hash = button.dataset.view; });
}
for (const id of ['search','direction','min-turnover','min-volatility','min-expectancy']) {
  el(id).addEventListener('input', () => { page = 0; renderScanner(); });
}
el('previous').addEventListener('click',() => { page--; renderScanner(); });
el('next').addEventListener('click',() => { page++; renderScanner(); });
el('journal-search').addEventListener('input',renderJournal);
el('instrument-form').addEventListener('submit', event => { event.preventDefault(); loadInstrument(); });
el('detail-frame').addEventListener('change',() => { chartHover = null; loadInstrument(); });
el('candle-chart').addEventListener('mousemove',event => {
  const count = Math.min(120,detail?.candles.length || 0);
  const index = Math.max(0,Math.min(count-1,Math.floor((event.offsetX-9)/(event.target.clientWidth-71)*count)));
  if (count && chartHover !== index) { chartHover = index; drawInstrument(); }
});
el('candle-chart').addEventListener('mouseleave',() => { chartHover = null; drawInstrument(); });
el('halt').addEventListener('click',async () => {
  el('halt').disabled = true;
  try {
    await request('/paper/halt?enabled_stop=' + !paper.halted,{method:'POST',headers:{'X-Quant-Action':'paper-control'}});
    node('halt-result','상태가 갱신되었습니다.');
    await refresh();
  } catch (error) { node('halt-result',error.message); }
  finally { el('halt').disabled = !paper.enabled; }
});
el('strategy-form').addEventListener('submit', async event => {
  event.preventDefault();
  const params = new URLSearchParams({name:el('active-strategy').value,frame:el('strategy-frame').value});
  try {
    await request('/terminal/strategy?' + params,{method:'POST',headers:{'X-Quant-Action':'paper-control'}});
    node('strategy-result','다음 스캔부터 적용됩니다.');
    await loadStrategies();
  } catch (error) { node('strategy-result',error.message); }
});
el('pipeline-settings').addEventListener('input', () => { el('pipeline-settings').dataset.edited = 'true'; });
el('pipeline-settings').addEventListener('submit', async event => {
  event.preventDefault();
  const form = event.currentTarget;
  const values = Object.fromEntries(Array.from(new FormData(form), ([key,value]) => [key,Number(value)]));
  try {
    scan.pipeline = await request('/terminal/pipeline-settings',{method:'POST',
      headers:{'Content-Type':'application/json','X-Quant-Action':'paper-control'},body:JSON.stringify(values)});
    delete form.dataset.edited;
    node('pipeline-save','저장됨');
    renderSettings();
  } catch (error) { node('pipeline-save',error.message); }
});
el('backtest-form').addEventListener('submit',runBacktest);
el('inventory-refresh').addEventListener('click',loadInventory);
el('refresh-interval').value = Number(prefs.refresh) || 5;
el('page-size').value = Number(prefs.pageSize) || 20;
el('refresh-interval').addEventListener('change',()=> { prefs.refresh = Number(el('refresh-interval').value); savePrefs(); setRefreshTimer(); });
el('page-size').addEventListener('change',()=> { prefs.pageSize = Number(el('page-size').value); savePrefs(); page = 0; renderScanner(); });
el('reset-columns').addEventListener('click',()=> { prefs.hiddenColumns = []; savePrefs(); renderColumnControls(); });
fillSelect('strategy-frame',frames.map(f=>[f,f]));
fillSelect('backtest-frame',frames.map(f=>[f,f]));
fillSelect('backtest-strategy',Object.entries(names));
el('backtest-frame').value = '5m';
el('backtest-form').elements.end.value = new Date().toISOString().slice(0,10);
el('backtest-form').elements.start.value = new Date(Date.now()-7*86400000).toISOString().slice(0,10);
window.addEventListener('hashchange',route);
el('performance-details').addEventListener('toggle', event => {
  if (event.currentTarget.open && view === 'dashboard') renderDashboard();
});
window.addEventListener('resize', () => {
  if (view === 'dashboard') renderDashboard();
  if (view === 'analysis') drawInstrument();
  if (view === 'paper') renderPaperCharts();
  if (view === 'scanner') renderDistribution();
});
renderColumnControls();
route();
setRefreshTimer();
refresh();
