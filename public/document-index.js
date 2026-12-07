const names = {markdown:'Markdown', json:'JSON', yaml:'YAML', toml:'TOML', text:'TXT', rst:'RST'};
const labels = {queued:'等待构建', ready:'已就绪', off:'未开启', cancelled:'已取消', error:'构建失败'};

export function createDocumentIndex() {
  const $ = id => document.getElementById(id);
  let repo, version, timer, sequence = 0, pending = false, last = '';
  const number = n => Number(n).toLocaleString('zh-CN');
  function close() {
    $('doc-clear-confirm').hidden = true;
    clearTimeout(timer); sequence++; repo = null; pending = false; last = '';
  }
  function render(data) {
    version = data.version;
    const signature = JSON.stringify(data);
    if (signature === last) return;
    last = signature;
    const ready = data.types.filter(t => t.state === 'ready').map(t => names[t.kind]);
    const running = data.types.filter(t => t.state === 'queued');
    const failed = data.types.some(t => t.state === 'error');
    const cancelled = data.types.some(t => t.state === 'cancelled');
    function progress(t) {
      if (t.total) return names[t.kind] + ' ' + Math.floor(100 * t.written / t.total) + '% · ' + number(t.written) + ' / ' + number(t.total) + ' 个窗口';
      return names[t.kind] + ' · ' + (t.message || '等待构建');
    }
    const active = running.find(t => t.total || (t.message && t.message !== '等待构建')) || running[0];
    const status = ready.length ? '可语义搜索 · ' + ready.join('、') : '暂不可语义搜索';
    const detail = active ? progress(active) : failed ? '构建失败' : cancelled ? '索引已取消' : '';
    $('doc-state').textContent = [status, detail].filter(Boolean).join(' ｜ ');
    $('doc-clear').disabled = pending;
    const list = $('doc-types');
    for (const node of [...list.children]) if (!data.types.some(t => t.kind === node.dataset.kind)) node.remove();
    for (const t of data.types) {
      let row = list.querySelector('[data-kind="' + t.kind + '"]');
      if (!row) {
        row = document.createElement('div'); row.className = 'doc-row'; row.dataset.kind = t.kind;
        const label = document.createElement('label'), box = document.createElement('input');
        box.type = 'checkbox'; box.onchange = () => change(box.checked ? 'enable' : 'disable', t.kind);
        label.append(box, document.createElement('span'));
        const bar = document.createElement('progress'); bar.setAttribute('aria-label', names[t.kind] + '构建进度');
        const button = document.createElement('button'); button.type = 'button'; button.className = 'secondary';
        row.append(label, document.createElement('small'), bar, button); list.append(row);
      }
      const box = row.querySelector('input'), bar = row.querySelector('progress'), button = row.querySelector('button');
      box.checked = t.enabled; box.disabled = pending;
      row.querySelector('label span').textContent = ' ' + names[t.kind] + ' · ' + t.files + ' 个文件';
      row.querySelector('small').textContent = t.state === 'queued' && t.total ? progress(t) : t.message || labels[t.state];
      bar.hidden = t.state !== 'queued'; bar.max = t.total || 1;
      if (t.total) bar.value = t.written; else bar.removeAttribute('value');
      button.hidden = !['queued','error','cancelled'].includes(t.state);
      button.disabled = pending; button.textContent = t.state === 'queued' ? '取消构建' : '重新构建';
      button.onclick = () => change(t.state === 'queued' ? 'cancel' : 'retry', t.kind);
    }
    if (!data.types.length) $('doc-state').textContent = '当前快照没有支持语义索引的文档';
  }
  async function refresh(action, kind) {
    if (!repo) return;
    clearTimeout(timer);
    const token = ++sequence;
    try {
      const response = action ? await fetch('/api/document-index', {method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({repo:repo.id, version, action, kind})}) : await fetch('/api/document-index?repo=' + encodeURIComponent(repo.id));
      const data = await response.json();
      if (sequence !== token) return;
      if (!response.ok) throw Error(data.error || '无法读取索引状态');
      $('doc-error').textContent = ''; pending = false; render(data);
      timer = setTimeout(refresh, data.types.some(t => t.state === 'queued') ? 1200 : 7000);
    } catch (error) {
      if (sequence !== token) return;
      pending = false; last = ''; $('doc-error').textContent = error.message;
      timer = setTimeout(refresh, 3000);
    }
  }
  function change(action, kind) {
    if (pending || !repo) return;
    $('doc-clear-confirm').hidden = true;
    pending = true; last = '';
    for (const control of $('document-index').querySelectorAll('#doc-clear,#doc-types button,#doc-types input')) control.disabled = true;
    refresh(action, kind);
  }
  $('doc-clear').onclick = () => {
    $('doc-clear-confirm').hidden = false;
    $('doc-clear-cancel').focus();
  };
  $('doc-clear-cancel').onclick = () => { $('doc-clear-confirm').hidden = true; $('doc-clear').focus(); };
  $('doc-clear-accept').onclick = () => change('clear');
  return {close, open(next) {
    close(); repo = next; version = next.indexVersion;
    $('doc-types').replaceChildren(); $('doc-error').textContent = ''; $('doc-state').textContent = '正在读取文档索引状态';
    refresh();
  }};
}
