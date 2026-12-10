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

/** Display the active (or latest) turn separately from all reported session usage.
 * Live events contain absolute turn totals. The baseline excludes the active run.
 */
export function usageMeter(tokenMenu, contextMenu) {
  const totalLabel = tokenMenu.querySelector('[data-total]');
  const turnDetail = tokenMenu.querySelector('[data-turn]');
  const sessionDetail = tokenMenu.querySelector('[data-session]');
  const contextLabel = contextMenu.querySelector('[data-context]');
  const lengthDetail = contextMenu.querySelector('[data-length]');
  const ring = contextMenu.querySelector('.context-ring');
  let baseline, live, activeTurn, sessionKey, sessionContext, version = 0;

  function render() {
    const current = activeTurn ? live : baseline?.lastTurn;
    const ctx = sessionContext;
    const turn = current?.usage;
    const count = usage => (usage?.input || 0) + (usage?.output || 0);
    const total = count(baseline?.usage) + count(live?.usage);
    const empty = baseline && !baseline.lastTurn && !baseline.missingTurns;
    const known = baseline && (baseline.usage.reportedRounds || live?.usage?.reportedRounds || empty);
    totalLabel.textContent = (known ? compact.format(total) : '—') + ' tok';
    sessionDetail.textContent = known ? number.format(total) + ' tok' : '—';
    turnDetail.textContent = turn?.reportedRounds ? number.format(count(turn)) + ' tok' : empty && !activeTurn ? '0 tok' : '—';

    const measured = Number.isFinite(ctx?.used) && ctx.used >= 0;
    const hasThreshold = Number.isFinite(ctx?.threshold) && ctx.threshold > 0;
    const percent = measured && hasThreshold ? 100 * ctx.used / ctx.threshold : null;
    const approx = ctx?.estimated && ctx.used > 0 ? '≈' : '';
    contextLabel.textContent = percent === null ? '—' : approx + Math.round(percent) + '%';
    lengthDetail.textContent = (measured ? approx + number.format(ctx.used) : '—') + ' / ' + (hasThreshold ? number.format(ctx.threshold) : '—');
    ring.style.setProperty('--used', Math.min(100, percent ?? 0) + '%');
    tokenMenu.querySelector('summary').setAttribute('aria-label', '查看 token 用量，累计 ' + totalLabel.textContent);
    contextMenu.querySelector('summary').setAttribute('aria-label', '查看上下文占用，' + contextLabel.textContent);
  }
  for (const menu of [tokenMenu, contextMenu]) {
    menu.addEventListener('keydown', event => {
      if (event.key === 'Escape' && menu.open) {
        menu.open = false;
        menu.querySelector('summary').focus();
      }
    });
    document.addEventListener('pointerdown', event => {
      if (!menu.contains(event.target)) menu.open = false;
    });
  }
  return {
    async refresh(fetchBaseline, key, runId) {
      const id = ++version;
      if (key !== sessionKey) sessionContext = null;
      if (key !== sessionKey || runId !== activeTurn) baseline = live = null;
      sessionKey = key;
      activeTurn = runId;
      render();
      try {
        const value = await fetchBaseline();
        if (version === id) {
          baseline = value;
          sessionContext = value.sessionContext;
        }
      } catch { /* Retain the unknown value when the snapshot cannot be loaded. */ }
      if (version === id) render();
    },
    update(event) { live = event; render(); },
  };
}
