/** Create a transcript of observable events. Tool payloads load only when opened. */
export function executionPanel(item, el, load, showSource) {
  const panel = el('details', 'execution');
  const title = el('summary');
  panel.append(title);
  const rounds = new Map();
  let count = 0;
  panel.dataset.execution = String(item.runId || item.id);
  function append(event) {
    const round = event.round || 0;
    let group = rounds.get(round);
    if (!group) {
      group = el('details', 'execution-round');
      group.dataset.round = round;
      group.append(el('summary', '', round ? '第 ' + round + ' 轮' : event.round === undefined ? '历史步骤摘要' : '准备'));
      panel.append(group);
      rounds.set(round, group);
    }
    count++;
    title.textContent = '执行过程 · ' + count + ' 步';
    if (!event.tool) {
      const row = el('p', 'execution-step', event.label + ' · ' + event.detail);
      for (const [id, lines] of Object.entries(event.retained || {})) {
        row.append(el('small', '', id + ' 保留行 ' + lines));
      }
      group.append(row);
      return;
    }
    const call = el('details', 'execution-call');
    call.dataset.call = event.callId;
    const duration = event.elapsedMs == null ? '' : ' · ' + event.elapsedMs + ' ms';
    call.append(el('summary', '', event.tool + duration + (event.failed ? ' · 失败' : '')));
    const body = el('div');
    call.append(body);
    group.append(call);
    let loaded = false;
    call.ontoggle = async () => {
      if (!call.open || loaded) return;
      loaded = true;
      body.textContent = '正在读取…';
      try {
        const data = await load(event);
        body.replaceChildren();
        for (const [key, label] of [['arguments', '调用参数'], ['result', '返回结果']]) {
          const value = data[key];
          body.append(el('strong', '', label), el('pre', '', value.text));
          if (value.truncated) body.append(el('small', '', '显示前 ' + Array.from(value.text).length + ' 字符，共 ' + value.chars + ' 字符'));
        }
        if (event.readSource) {
          const button = el('button', '', '查看原文 ' + event.readSource);
          button.type = 'button';
          button.onclick = () => showSource(event.readSource);
          body.append(button);
        }
      } catch (error) {
        body.textContent = error.message + ' 收起后可重试。';
        loaded = false;
      }
    };
  }
  title.textContent = '执行过程 · 等待记录';
  for (const event of item.trace || []) append(event);
  function reveal(step) {
    const group = rounds.get(step.round);
    const call = group && [...group.querySelectorAll('.execution-call')].find(node => node.dataset.call === step.callId);
    if (!call) return;
    panel.open = group.open = call.open = true;
    call.querySelector('summary').focus();
  }
  return {panel, append, reveal};
}

const compact = new Intl.NumberFormat('en', {notation:'compact', maximumFractionDigits:1});
const number = new Intl.NumberFormat('zh-CN');

/** Combine the session baseline with absolute run snapshots, never summing repeated SSE deliveries. */
export function usageMeter(root, el) {
  const totals = root.querySelector('[data-total]');
  const cache = root.querySelector('[data-cache]');
  const context = root.querySelector('[data-context]');
  const ring = root.querySelector('i');
  const detail = root.querySelector('dl');
  let baseline, live, error, version = 0;
  function render() {
    const sum = key => (baseline?.usage?.[key] || 0) + (live?.usage?.[key] || 0);
    const ctx = live?.contextUsage || baseline?.contextUsage;
    const total = sum('input') + sum('output');
    const known = baseline && (sum('reportedRounds') || !(sum('requests') || baseline.missingTurns));
    totals.textContent = (known ? compact.format(total) : '—') + ' tok';
    const ratio = sum('cacheReportedInput') ? Math.round(100 * sum('cachedInput') / sum('cacheReportedInput')) + '%' : '—';
    cache.textContent = '缓存命中 ' + ratio;
    const pct = ctx?.window ? Math.round(100 * ctx.used / ctx.window) : null;
    context.textContent = pct === null ? '—' : (ctx.estimated ? '≈' : '') + pct + '%';
    ring.style.setProperty('--used', Math.min(100, pct || 0) + '%');
    detail.replaceChildren();
    function row(label, value) { detail.append(el('dt','',label), el('dd','',value)); }
    row('累计输入 / 输出', known ? number.format(sum('input')) + ' / ' + number.format(sum('output')) + ' tok' : '尚无完整用量');
    row('已报告的模型请求', number.format(sum('reportedRounds')) + ' 次');
    row('缓存命中 / 已报告缓存的输入', sum('cacheReports') ? number.format(sum('cachedInput')) + ' / ' + number.format(sum('cacheReportedInput')) + ' tok' : '服务商未报告');
    row('最近一次上下文', ctx ? number.format(ctx.used) + ' tok · ' + (ctx.estimated ? '本地估算' : '服务商报告') : '尚无记录');
    if (ctx) {
      row('模型与轮次', ctx.model + ' · 第 ' + ctx.round + ' 轮');
      row('配置窗口', ctx.window ? number.format(ctx.window) + ' tok' : '未记录');
      row('输入上限 / 输出预留', number.format(ctx.inputLimit) + ' / ' + number.format(ctx.outputReserve) + ' tok');
    }
    const note = root.querySelector('p');
    note.textContent = error || (!baseline ? '正在读取会话用量…' : '累计值仅含服务商已报告的用量。占用按最近一次问答请求的输入除以配置窗口计算。');
    if (baseline?.legacyTurns) note.textContent += ' 部分历史回答只有旧版统计。';
    if (sum('requests') > sum('reportedRounds')) note.textContent += ' 部分请求缺少用量。';
  }
  root.addEventListener('keydown', e => { if (e.key === 'Escape') {root.open = false; root.querySelector('summary').focus();} });
  document.addEventListener('pointerdown', e => { if (!root.contains(e.target)) root.open = false; });
  return {
    async refresh(fetchBaseline) {
      const id = ++version;
      baseline = live = error = null;
      render();
      try { const value = await fetchBaseline(); if (id === version) baseline = value; }
      catch { if (id === version) error = '会话用量暂时不可用。'; }
      if (id === version) render();
    },
    update(event) { live = event; render(); },
  };
}
