/** Inspect one run. SSE updates only the affected row; large blocks are fetched on selection. */
export function trajectoryPanel(item, el, load, showSource) {
  const panel = el('details', 'execution trajectory');
  panel.dataset.execution = item.runId || item.id;
  const header = el('summary', '', '执行过程');
  const layout = el('div', 'trajectory-layout');
  const list = el('div', 'trajectory-list');
  list.setAttribute('aria-label', '执行步骤');
  const inspector = el('section', 'trajectory-inspector');
  inspector.setAttribute('aria-label', '步骤详情');
  panel.append(header, layout);
  layout.append(list, inspector);
  const records = new Map(), rows = new Map(), groups = new Map();
  const states = {running:'进行中', done:'已完成', failed:'失败', cancelled:'已停止', paused:'已暂停'};
  const names = {input:'输入',output:'结果',schema:'Schema',settings:'请求参数',diagnostic:'异常',metrics:'用量',sent:'回填给模型',checks:'校验记录',
    'retry-wait':'等待重试','retry-start':'重新发起'};
  let refreshLinks;
  let selected, generation = 0, attemptedList = false;
  function button(text, action, cls='') {
    const node = el('button', cls, text);
    node.type = 'button';
    node.onclick = action;
    return node;
  }
  function stepLink(id, label) {
    return button(label, () => select(id), 'trajectory-link');
  }
  function duration(ms) {
    return ms < 1000 ? Math.round(ms) + ' ms' : (ms/1000).toFixed(1) + ' 秒';
  }
  function upsert(s) {
    records.set(s.stepId, s);
    let row = rows.get(s.stepId);
    if (!row) {
      const groupKey = s.stepId.startsWith('archive:end') ? 'closing' : s.round;
      if (!groups.has(groupKey)) {
        const group = el('section', 'trajectory-round');
        group.append(el('h4', '', s.round ? '第 ' + s.round + ' 轮' : groupKey==='closing'?'会话收尾':'准备'));
        list.append(group);
        groups.set(groupKey, group);
      }
      row = button('', () => select(s.stepId), 'trajectory-row');
      groups.get(groupKey).append(row);
      rows.set(s.stepId, row);
    }
    row.dataset.status = s.status;
    row.replaceChildren(el('strong','',s.label), el('small','',[states[s.status],s.preview].filter(Boolean).join(' · ')));
    row.title = s.label + ' · ' + states[s.status];
    const steps = [...records.values()];
    const active = [...steps].reverse().find(r => r.status === 'running');
    const rounds = Math.max(...steps.map(r => r.round));
    const calls = steps.filter(r => ['tool','review'].includes(r.kind) && r.stepId.startsWith('tool:')).length;
    const end = Math.max(...steps.map(r => r.ended || r.started));
    header.textContent = active ? '执行过程 · ' + (active.round ? '第 ' + active.round + ' 轮 · ' : '') + active.label :
      '执行过程 · ' + rounds + ' 轮 · ' + calls + ' 次工具调用 · ' + duration((end - steps[0].started)*1000);
    if (panel.open && selected === s.stepId) select(selected, panel.dataset.tab, false);
    else if (panel.open && selected && (s.parent===selected || s.related===selected || s.consumed?.includes(selected))) refreshLinks?.();
    else if (panel.open && !selected) select(s.stepId, 'overview', false);
  }
  function renderValue(text, raw, complete) {
    if (raw || !complete) return text;
    try {
      const v = JSON.parse(text);
      if (typeof v?.text === 'string' && v.path) {
        const lines = v.text.split('\n');
        return v.path + ' · ' + v.start + '–' + v.end + '\n\n' + lines.map((l,i)=>
          l.startsWith((v.start+i)+': ') ? l : (v.start+i)+': '+l).join('\n');
      }
      if (typeof v?.content === 'string') return v.content;
      if (typeof v?.output === 'string') return v.output;
    } catch { /* A source excerpt or final answer is already plain text. */ }
    return text;
  }
  /** Expand structured data one level at a time, including long result arrays. */
  function tree(value, label, open=false) {
    if (value === null || typeof value !== 'object') return el('div','trajectory-leaf',label+' · '+String(value));
    const entries=Object.entries(value), node=el('details','trajectory-tree');
    node.append(el('summary','',label+' · '+entries.length+' 项'));
    let cursor=0;
    function batch() {
      const end=Math.min(cursor+40,entries.length);
      for (;cursor<end;cursor++) node.append(tree(entries[cursor][1],entries[cursor][0]));
      if (cursor<entries.length) {
        const more=button('展开更多字段',()=>{more.remove();batch();});
        node.append(more);
      }
    }
    node.ontoggle=()=>{if(node.open && !cursor) batch();};
    node.open=open;
    return node;
  }
  function blockView(block, index, s, opened) {
    const wrapper = el('details','trajectory-block');
    wrapper.append(el('summary','',block.label));
    const body = el('div');
    wrapper.append(body);
    let fetched = false;
    wrapper.ontoggle = async () => {
      if (!wrapper.open || fetched) return;
      fetched = true;
      let text = '', raw = false;
      const pre = el('div','trajectory-value','读取中…');
      const controls = el('div','trajectory-actions');
      body.replaceChildren(controls,pre);
      let next = 0;
      function paint() {
        const complete = next === null && block.stored === block.chars;
        const display = renderValue(text,raw,complete);
        if (!raw && complete && display===text && /^[\[{]/.test(text.trimStart())) {
          try { pre.replaceChildren(tree(JSON.parse(text),block.label,true)); return; }
          catch { /* A plain-text excerpt can also start with a bracket. */ }
        }
        pre.replaceChildren(el('pre','',display));
      }
      const toggle = button('查看记录文本', () => {
        raw = !raw;
        toggle.textContent = raw ? '易读视图' : '查看记录文本';
        paint();
      });
      const more = button('加载更多', read);
      controls.append(toggle);
      if (block.link && records.has(block.link)) controls.append(stepLink(block.link,'定位关联步骤'));
      body.append(more);
      async function read() {
        more.disabled = true;
        try {
          const page = await load({step:s.stepId,part:index,offset:next || 0,ref:block.ref});
          text += page.text;
          next = page.next;
          paint();
          more.hidden = next === null;
          if (next === null && page.truncated) body.append(el('small','','保存了前 '+block.stored+' 字符，共 '+page.chars+' 字符'));
        } catch (err) {
          pre.textContent = text || err.message;
          more.textContent = '重新读取';
        } finally { more.disabled = false; }
      }
      await read();
    };
    wrapper.open = opened;
    return wrapper;
  }
  async function select(id, tab='overview', mobileDetail=true) {
    const s = records.get(id);
    if (!s) return;
    refreshLinks = null;
    selected = panel.dataset.selected = id;
    panel.dataset.tab = tab;
    const revision = ++generation;
    for (const [key,node] of rows) node.setAttribute('aria-pressed', String(key===id));
    if (mobileDetail) layout.dataset.mobile = 'detail';
    const back = button('‹ 步骤列表', () => {delete layout.dataset.mobile; rows.get(id)?.focus();}, 'trajectory-back');
    inspector.replaceChildren(back,el('h4','',s.label));
    try {
      const data = await load({step:id});
      if (revision !== generation || !panel.open) return;
      const tabs = el('div','trajectory-tabs'), body = el('div','trajectory-body');
      const values = ['overview',...new Set(data.parts.map(p=>p.tab)),'time'];
      const choose = t => {
        refreshLinks = null;
        panel.dataset.tab = t;
        body.replaceChildren();
        for (const child of tabs.children) child.setAttribute('aria-pressed', String(child.dataset.key === t));
        if (t === 'time') {
          const stamp = v => new Date(v*1000).toLocaleTimeString();
          body.append(el('p','', '开始 '+stamp(s.started)), el('p','',s.ended ? '结束 '+stamp(s.ended) : states[s.status]));
          if (s.ended) body.append(el('p','','历时 '+duration((s.ended-s.started)*1000)));
          if (s.elapsedMs != null) body.append(el('p','','执行耗时 '+duration(s.elapsedMs)));
          return;
        }
        if (t === 'overview') {
          body.append(el('p','', [states[s.status],s.model,s.preview,s.reason].filter(Boolean).join(' · ')));
          const nav = el('div','trajectory-actions');
          refreshLinks = () => {
            nav.replaceChildren();
            if (s.parent && records.has(s.parent)) nav.append(stepLink(s.parent,'上一步 · '+records.get(s.parent).label));
            if (s.related && records.has(s.related)) nav.append(stepLink(s.related,'查看同路径的检索结果'));
            for (const r of records.values()) {
              if (r.parent===id || r.related===id || r.consumed?.includes(id)) nav.append(stepLink(r.stepId, '第 '+r.round+' 轮 · '+r.label));
            }
            if (s.readSource) nav.append(button('查看原文 '+s.readSource,()=>item.sources?.some(x=>x.id===s.readSource) ? showSource(s.readSource) : choose('output')));
          };
          refreshLinks();
          body.append(nav);
        }
        const indices = data.parts.map((p,i)=>({p,i})).filter(({p})=>t==='overview'
          ? (s.kind==='model' ? p.tab==='output' : ['input','output','sent'].includes(p.tab))
          : p.tab===t);
        function blocks(all) {
          const target=el('div');
          const hasNew=s.kind==='model' && t==='input' && indices.some(({p})=>p.new) && indices.some(({p})=>!p.new);
          if (hasNew) target.append(button(all?'只查看本轮新增':'查看完整输入',()=>target.replaceWith(blocks(!all))));
          const visible=indices.filter(({p})=>!hasNew || all || p.new);
          visible.forEach(({p,i},n)=>{
            const previewTool = t==='overview' && ['tool','review'].includes(s.kind) && ['input','output'].includes(p.tab);
            target.append(blockView(p,i,s,previewTool || n===0));
          });
          return target;
        }
        body.append(blocks(false));
      };
      for (const key of values) {
        const title = key==='overview'?'概述':key==='time'?'计时':key==='input' && ['tool','review'].includes(s.kind)?'参数':names[key] || key;
        const control = button(title,()=>choose(key));
        control.dataset.key = key;
        tabs.append(control);
      }
      inspector.append(tabs,body);
      choose(values.includes(tab)?tab:'overview');
    } catch (err) {
      if (revision === generation) inspector.append(el('p','',err.message),button('重试',()=>select(id,tab)));
    }
  }
  panel.ontoggle = async () => {
    if (!panel.open) { generation++; return; }
    if (!records.size && !attemptedList) {
      attemptedList = true;
      try { for (const s of (await load({})).steps) if (!records.has(s.stepId)) upsert(s); }
      catch (error) { attemptedList=false; inspector.textContent=error.message+'，重新展开可重试。'; return; }
    }
    if (panel.open && records.size) select(panel.dataset.selected || records.keys().next().value,panel.dataset.tab,false);
  };
  for (const s of item.executionSteps || []) upsert(s);
  return {panel, append() {}, upsert, reveal(event) {
    const id='tool:'+event.round+':'+event.callId;
    panel.open=true;
    select(id);
  }};
}
