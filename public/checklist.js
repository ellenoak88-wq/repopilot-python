import { renderAnswer, renderExcerpt } from './render.js';

const escapeMarkdown = value => String(value).replace(/[\\`*_[\]<>]/g, '\\$&').replace(/[\r\n]+/g, ' ');

/** Export all cited excerpts, including the primary excerpt on previously saved checklists. */
export function checklistMarkdown(data) {
  const plan = data.plan;
  const lines = [`# ${escapeMarkdown(plan.repo)} · 项目上手清单`, '', `Commit: ${escapeMarkdown(plan.sha)}`, '',
    `手动完成：${plan.tasks.filter(t => t.completed).length}/${plan.tasks.length}。${data.stale ? '此清单对应旧索引，请重新核对依据。' : ''}`, '',
    '任务由已索引文件中的证据生成；勾选表示手动记录，不代表系统执行或验证了命令。', ''];
  function appendSources(refs) {
    for (const ref of refs) {
      lines.push(`${ref.role || '依据'}：${escapeMarkdown(ref.path)} · L${ref.start}–${ref.end}`, '');
      const fence = '`'.repeat(Math.max(3, ...[...ref.text.matchAll(/`+/g)].map(m => m[0].length + 1)));
      lines.push(fence + 'text', ref.text, fence, '');
      if (ref.truncated) lines.push('（以上为截取的证据片段，完整内容请打开源码。）', '');
    }
  }
  if (plan.introduction) lines.push(plan.introduction, '');
  appendSources(plan.introductionSources ?? []);
  for (const stage of data.stages) {
    lines.push(`## ${stage.title}`, '');
    for (const task of plan.tasks.filter(t => t.stage === stage.id)) {
      lines.push(`- [${task.completed ? 'x' : ' '}] ${escapeMarkdown(task.title)}`, '', task.description, '');
      appendSources(task.sources ?? [task.source]);
      if (task.note) lines.push('备注：', ...task.note.split('\n').map(line => '> ' + escapeMarkdown(line)), '');
    }
    for (const gap of plan.gaps.filter(g => g.stage === stage.id)) {
      lines.push('- ' + gap.title + '：' + gap.message, '');
    }
  }
  return lines.join('\n');
}

/** Bind progress and import-time choices, using the selected chat model when generating or retrying. */
export function createChecklist(openFile, revealTool, selectedModel) {
  const $ = id => document.getElementById(id);
  const make = (tag, cls, text) => {
    const element = document.createElement(tag);
    if (cls) element.className = cls;
    if (text !== undefined) element.textContent = text;
    return element;
  };
  let repo = null, data = null, loaded = false, working = false, version = 0, reader = null, message = '';
  let selectedStage, failedAction = '';
  const body = $('checklist-body'), toggle = $('checklist-toggle'), menu = $('checklist-menu');
  const drafts = new Map(), notesOpen = new Set();

  const density = $('checklist-density');
  try { density.value = localStorage.getItem('checklist-density') === 'summary' ? 'summary' : 'detail'; } catch {}
  density.onchange = () => {
    try { localStorage.setItem('checklist-density', density.value); } catch {}
    body.dataset.density = density.value;
  };
  body.dataset.density = density.value;

  async function request(path, body, signal) {
    const response = await fetch(path, body === undefined ? { signal } : {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal,
    });
    const value = await response.json();
    if (!response.ok) { const error = Error(value.error || '清单请求失败。'); error.status = response.status; throw error; }
    return value;
  }

  function actions() {
    $('checklist-generate').disabled = working || !loaded || !!data?.generating;
    $('checklist-refresh').disabled = working;
    $('checklist-export').disabled = working || !data?.plan || drafts.size > 0;
    $('checklist-generate').textContent = data?.plan ? '重新生成清单' : '生成上手清单';
    $('checklist-status').textContent = message || (data?.generating ? '正在后台生成中文上手清单…' : working ? '正在加载…' : '');
  }

  function adopt(next) {
    if (data?.plan?.id !== next.plan?.id) { drafts.clear(); notesOpen.clear(); selectedStage = undefined; }
    data = next; loaded = true;
  }

  function nextTask() {
    if (!data?.plan) return;
    for (const stage of data.stages) {
      const task = data.plan.tasks.find(t => t.stage === stage.id && !t.completed);
      if (task) return task;
    }
  }

  function expand(open) {
    toggle.setAttribute('aria-expanded', String(open));
    body.hidden = !open;
    selectedStage = undefined;
    menu.hidePopover();
    render();
  }

  toggle.onclick = () => {
    expand(body.hidden);
    if (!body.hidden) {
      const task = nextTask();
      if (task && !data.stale) {
        const checkbox = $('task-' + task.id);
        checkbox.focus({preventScroll:true});
        checkbox.closest('article').scrollIntoView({block:'nearest'});
      }
    }
  };
  menu.addEventListener('click', e => { if (e.target.closest('button')) menu.hidePopover(); });

  function actionButton(text, handler) {
    const button = make('button', 'checklist-action', text);
    button.type = 'button';
    button.disabled = working || !!data?.generating;
    button.onclick = handler;
    return button;
  }

  function sourceLinks(refs) {
    const sources = document.createDocumentFragment();
    for (const ref of refs) {
      const source = make('button', 'checklist-source', `${ref.role ? ref.role + " · " : ""}${ref.path}:L${ref.start}–${ref.end}`); source.type = 'button';
      source.disabled = data.stale; source.onclick = () => openFile(repo.id, ref.path, ref.start, ref.end, repo.indexVersion, {excerpt:true});
      const evidence = make('details', 'checklist-evidence'); const excerpt = make('div', 'checklist-excerpt');
      evidence.append(make('summary', '', '查看依据原文'), excerpt);
      evidence.addEventListener('toggle', () => {
        if (evidence.open && !excerpt.hasChildNodes()) renderExcerpt(excerpt, ref.path, ref.text);
      });
      if (ref.truncated) evidence.append(make('small', '', '此处为截取片段，可打开源码查看完整内容。'));
      sources.append(source, evidence);
    }
    return sources;
  }

  function render() {
    actions();
    const plan = data?.plan, next = nextTask();
    const completed = plan?.tasks.filter(t => t.completed).length || 0;
    $('checklist-summary').textContent = plan ? completed + '/' + plan.tasks.length + ' 已完成' : '';
    $('checklist-resume').textContent = !body.hidden ? '收起清单' : data?.stale ? '索引已变化'
      : failedAction || data?.generationError ? '查看异常' : next ? '继续阅读 ' + next.source.path
      : plan?.tasks.length ? '查看已完成清单' : data?.generating ? '正在生成…' : '查看清单';

    const warning = $('checklist-warning');
    warning.replaceChildren();
    const legacy = plan && (!plan.checklistVersion || (plan.method === "model" && plan.checklistVersion < 3));
    if (data?.stale || data?.generationError || failedAction || legacy) {
      const reason = data?.stale ? '仓库索引已变化，更新清单后可继续记录进度和跳转源码。'
        : (failedAction ? message : data?.generationError) || '此清单沿用旧版生成内容。重新生成可按引用行号核对原文。';
      const refresh = failedAction === 'load';
      warning.append(make('span', '', reason), actionButton(refresh ? '重新加载' : data?.stale || legacy ? '重新生成' : '重试生成',
        () => refresh ? load() : $('checklist-generate').click()));
      if (!plan && (data?.generationError || failedAction === 'generate'))
        warning.append(actionButton('用源码生成', () => mutate('/api/checklist/generate', {generation:'local'})));
      if (message === reason) $('checklist-status').textContent = '';
    }
    warning.hidden = !warning.childElementCount;
    $('checklist-meta').textContent = plan ? (plan.partial ? '部分索引 · ' : '') + plan.fileCount + ' 个文件 · commit ' + plan.sha.slice(0, 10) : '';
    const content = $('checklist-tasks'); content.replaceChildren();
    $('checklist-density-label').hidden = !plan?.tasks.some(t => t.summary);
    if (!plan) {
      if (loaded && !working && !data?.generating && warning.hidden)
        content.append(actionButton('生成上手清单', () => $('checklist-generate').click()));
      return;
    }
    const first = plan.tasks[0];
    const localIntro = [repo.description?.trim(), first ? '从 ' + first.source.path + ' 开始了解 ' + repo.name + '。'
      : '当前索引还没有可定位到原文的上手任务。'].filter(Boolean).join(' ');
    const introduction = make('div', 'checklist-introduction');
    renderAnswer(introduction, plan.introduction || localIntro);
    content.append(introduction, sourceLinks(plan.introductionSources ?? []));
    const currentStage = selectedStage === undefined ? (next || first)?.stage : selectedStage;
    for (const stage of data.stages) {
      const tasks = plan.tasks.filter(t => t.stage === stage.id);
      const section = make('section', 'checklist-stage');
      const heading = make('h3'), count = tasks.filter(t => t.completed).length;
      const control = make(tasks.length ? 'button' : 'span', 'checklist-stage-heading');
      control.append(make('span', '', stage.title), make('small', '', count + '/' + tasks.length));
      heading.append(control);
      section.append(heading);
      content.append(section);
      const gaps = plan.gaps.filter(g => g.stage === stage.id);
      if (!tasks.length) {
        for (const gap of gaps) section.append(make('p', 'checklist-description', gap.title + '：' + gap.message));
        continue;
      }
      control.type = 'button'; control.id = 'stage-toggle-' + stage.id;
      control.setAttribute('aria-expanded', String(stage.id === currentStage));
      const rows = make('div'); rows.id = 'stage-tasks-' + stage.id;
      control.setAttribute('aria-controls', rows.id);
      section.append(rows); rows.hidden = stage.id !== currentStage;
      control.onclick = () => {
        selectedStage = rows.hidden ? stage.id : null;
        for (const button of content.querySelectorAll('button.checklist-stage-heading')) {
          const open = button.id === 'stage-toggle-' + selectedStage;
          button.setAttribute('aria-expanded', String(open));
          $(button.getAttribute('aria-controls')).hidden = !open;
        }
      };
      for (const task of tasks) {
        const card = make('article', `checklist-task${task.completed ? ' is-complete' : ''}`); card.dataset.task = task.id;
        const label = make('label', 'checklist-task-title');
        const check = make('input'); check.type = 'checkbox'; check.checked = task.completed; check.id = `task-${task.id}`;
        check.disabled = working || data.stale;
        check.onchange = () => mutate('/api/checklist/update', { taskId: task.id, completed: check.checked }, check.id);
        label.append(check, make('span', '', task.title));
        const sources = sourceLinks(task.sources ?? [task.source]);
        const notes = make('details', 'checklist-notes'); notes.open = notesOpen.has(task.id);
        const summary = make('summary', '', drafts.has(task.id) ? '备注 · 未保存' : task.note ? '备注 · 已保存' : '添加备注');
        notes.addEventListener('toggle', () => { if (notes.isConnected) { if (notes.open) notesOpen.add(task.id); else notesOpen.delete(task.id); } });
        const text = make('textarea'); text.rows = 2; text.maxLength = 1000; text.value = drafts.get(task.id) ?? task.note;
        text.id = `note-${task.id}`; text.setAttribute('aria-label', `${task.title}的备注`); text.placeholder = '记录自己的理解或验证结果（最多 1000 字）'; text.disabled = working || data.stale;
        const save = make('button', 'secondary', '保存备注'); save.type = 'button'; save.id = `save-note-${task.id}`; save.disabled = working || data.stale || !drafts.has(task.id);
        text.oninput = () => {
          if (text.value === task.note) drafts.delete(task.id); else drafts.set(task.id, text.value);
          summary.textContent = drafts.has(task.id) ? '备注 · 未保存' : task.note ? '备注 · 已保存' : '添加备注';
          save.disabled = !drafts.has(task.id); actions();
        };
        save.onclick = () => mutate('/api/checklist/update', { taskId: task.id, note: text.value }, save.id);
        notes.append(summary, text, save, make('small', '', '保存后可跨会话保留，并包含在导出文件中。'));
        const detail = make('div', 'checklist-description');
        renderAnswer(detail, task.description);
        card.append(label);
        if (task.summary) {
          const brief = make('div', 'checklist-brief');
          renderAnswer(brief, task.summary);
          card.append(brief);
        }
        card.append(detail, sources, notes);
        rows.append(card);
      }
      for (const gap of gaps) rows.append(make('p', 'checklist-description', gap.title + '：' + gap.message));
    }
  }

  async function load() {
    if (!repo) return;
    const token = ++version, repoId = repo.id;
    reader?.abort(); reader = new AbortController(); working = true; message = ''; failedAction = ''; render();
    try {
      const next = await request(`/api/checklist?repo=${encodeURIComponent(repoId)}`, undefined, reader.signal);
      if (token === version) {
        adopt(next);
        if (next.generating) setTimeout(() => { if (token === version) load(); }, 1500);
      }
    } catch (error) {
      if (token === version && error.name !== 'AbortError') { message = error.message; failedAction = 'load'; }
    } finally { if (token === version) { working = false; render(); } }
  }

  async function mutate(path, extra = {}, focusId) {
    if (!repo || working || !loaded) return;
    const token = version, repoId = repo.id;
    const body = { repo: repoId, planId: data.plan?.id ?? null, revision: data.plan?.revision ?? 0, ...extra };
    if (extra.generation === 'model') body.model = selectedModel() || undefined;
    working = true; message = ''; failedAction = ''; render();
    try {
      const next = await request(path, body);
      if (token !== version) return;
      if (Object.hasOwn(extra, 'note')) drafts.delete(extra.taskId);
      const previous = nextTask();
      adopt(next);
      if (extra.completed && previous?.id === extra.taskId && previous.stage !== nextTask()?.stage)
        selectedStage = undefined;
      message = path.endsWith('/generate') ? '清单已生成。完成状态需手动记录。' : '进度与备注已保存。';
    } catch (error) {
      if (token !== version) return;
      message = error.message;
      if (path.endsWith('/generate')) failedAction = 'generate';
      if (error.status === 409 || failedAction === 'generate') {
        try {
          const next = await request(`/api/checklist?repo=${encodeURIComponent(repoId)}`);
          if (token === version) adopt(next);
        } catch { /* Keep the error and offer an explicit refresh. */ }
      }
    } finally {
      if (token === version) {
        working = false;
        render();
        if (focusId) {
          const target = $(focusId);
          (target?.getClientRects().length ? target : $('task-' + nextTask()?.id) || toggle).focus({preventScroll:true});
        }
      }
    }
  }

  const choice = $('checklist-choice');
  function offerChoice() {
    $('checklist-config-help').hidden = true;
    $('checklist-config-status').textContent = '';
    $('checklist-configure').textContent = '配置模型';
    choice.hidden = false;
    revealTool();
  }
  $('checklist-local').onclick = () => {
    choice.hidden = true;
    mutate('/api/checklist/generate', {generation:'local'});
  };
  $('checklist-configure').onclick = async () => {
    if ($('checklist-config-help').hidden) {
      $('checklist-config-help').hidden = false;
      $('checklist-configure').textContent = '检查配置并生成';
      return;
    }
    const token = version;
    try {
      const status = await request('/api/status');
      if (version !== token) return;
      if (!status.modelConfigured) throw Error('尚未检测到模型配置，请核对配置并重启服务。');
      choice.hidden = true;
      await mutate('/api/checklist/generate', {generation:'model'});
    } catch (error) { if (version === token) $('checklist-config-status').textContent = error.message; }
  };
  async function generate(confirmed = false) {
    if (drafts.size) { message = '请先保存未保存的备注，再重新生成清单。'; actions(); return; }
    if (data?.stale && !confirmed) {
      $('checklist-rebuild-confirm').hidden = false;
      $('checklist-rebuild-cancel').focus();
      return;
    }
    const token = version;
    try {
      const status = await request('/api/status');
      if (version !== token) return;
      if (status.modelConfigured) await mutate('/api/checklist/generate', {generation:'model'});
      else offerChoice();
    } catch (error) { if (token === version) { message = error.message; failedAction = 'generate'; render(); } }
  }
  $('checklist-generate').onclick = () => generate();
  $('checklist-rebuild-cancel').onclick = () => { $('checklist-rebuild-confirm').hidden = true; toggle.focus(); };
  $('checklist-rebuild-accept').onclick = () => { $('checklist-rebuild-confirm').hidden = true; generate(true); };
  $('checklist-refresh').onclick = () => { if (!working) load(); };
  $('checklist-export').onclick = () => {
    if (!data?.plan || drafts.size) return;
    const url = URL.createObjectURL(new Blob([checklistMarkdown(data)], { type: 'text/markdown;charset=utf-8' }));
    const link = make('a'); link.href = url; link.download = `${(repo.name || 'project').replace(/[^a-zA-Z0-9_.-]/g, '_')}-onboarding.md`; link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  return {
    reveal() { if (body.hidden) expand(true); },
    currentPlan(id) {
      if (repo?.id !== id) return null;
      const last = data?.lastAttempt;
      const failure = last?.outcome === 'failed' ? {...last, failedAttempt:true} : null;
      return data?.plan ? {...data.plan, failure} : failure;
    },
    async setRepository(next, {prompt=false, entering=false, firstVisit=false} = {}) {
      if (entering || firstVisit) expand(firstVisit);
      if (firstVisit) revealTool();
      if (!prompt && !firstVisit && repo?.id === next.id && repo?.indexedAt === next.indexedAt) return;
      choice.hidden = true;
      $('checklist-rebuild-confirm').hidden = true;
      repo = next; data = null; loaded = false; selectedStage = undefined; drafts.clear(); notesOpen.clear();
      await load();
      if (prompt && next === repo && loaded && !data?.plan && !$('project').classList.contains('hidden')) offerChoice();
    },
  };
}
