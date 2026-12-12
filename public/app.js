import { trajectoryPanel } from './trajectory.js';
import { executionPanel, usageMeter } from './execution.js';
import { createSidebar } from './sidebar.js';
import { createSessionSync } from './session-sync.js';
import { createSections } from './sections.js';
import { createDocumentIndex } from './document-index.js';
import { createReader } from './reader.js';
import { createExplorer } from './explorer.js';
import { createDiscovery } from './discovery.js';
import { openFeedback } from './feedback.js';
import { createChecklist } from './checklist.js';
import { sortModels, isListedModel } from './model-order.js';
import { readSSE } from './sse.js';
import { renderAnswer as renderMarkdownAnswer } from './render.js';
const $ = id => document.getElementById(id);
let currentSession = null;
let interruptedRuns = [];
let submittingChat = false;
let chatView = null; let runActionPending = false; let repoOpenVersion=0;
let importing = false, syncingRepo = null;
const pendingChecklistChoices = new Set();
const firstChecklistVisits = new Set();
let appRelease = null;
let modelCatalog = []; let modelConfigured = false; let active = null; let files = []; let history = []; let busy = false; let toastTimer;
const sessionSync = createSessionSync(applyChatUpdates, async session => {
  sessionSync.close();
  if (active?.id !== session.repo || currentSession?.id !== session.id) return;
  try { await openRepo(session.repo); }
  catch (error) { toast(error.message); }
});
window.addEventListener('pagehide', () => sessionSync.pause());
window.addEventListener('offline', () => sessionSync.pause());
window.addEventListener('online', () => { if (!chatView) sessionSync.resume(); });
window.addEventListener('pageshow', () => { if (!chatView) sessionSync.resume(); });
const drawer = $('tool-drawer');
const toolbarToggle = $('toolbar-toggle');
const toolbarPreference = 'repopilot-toolbar-collapsed';

/** Collapse just the project controls. Keep the current tool and conversation mounted. */
function setToolbarCollapsed(collapsed) {
  toolbarToggle.setAttribute('aria-expanded', String(!collapsed));
  toolbarToggle.title = collapsed ? '展开项目工具栏' : '收起项目工具栏';
  toolbarToggle.setAttribute('aria-label', toolbarToggle.title);
  toolbarToggle.closest('header').classList.toggle('toolbar-collapsed', collapsed);
}
let toolbarCollapsed = false;
try { toolbarCollapsed = localStorage.getItem(toolbarPreference) === 'true'; } catch {}
setToolbarCollapsed(toolbarCollapsed);
toolbarToggle.onclick = () => {
  toolbarCollapsed = !toolbarCollapsed;
  setToolbarCollapsed(toolbarCollapsed);
  try { localStorage.setItem(toolbarPreference, String(toolbarCollapsed)); } catch {}
};

const toolButtons = Array.from($('repo-navbar').querySelectorAll('[data-tool]'));
let activeTool = null, readerOrigin = null, readerTrigger = null, feedbackReset = null;

/** Show one non-modal tool. Mounted panels keep their values and independent scroll positions. */
function showTool(name, moveFocus = true) {
  if (activeTool === 'reader' && name !== 'reader') {
    const reader = $('tool-reader').querySelector('dialog[open]');
    if (reader) reader.close();
  }
  activeTool = name;
  for (const button of toolButtons) button.setAttribute('aria-expanded', String(button.dataset.tool === name));
  for (const panel of drawer.querySelectorAll(':scope > .drawer-body')) panel.hidden = panel.id !== 'tool-' + name;
  drawer.hidden = !name;
  if (!name) { delete $('project').dataset.tool; return; }
  $('project').dataset.tool = name;
  $('drawer-title').textContent = name === 'reader' ? '源码阅读器' : $('nav-' + name).textContent;
  if (name === 'feedback' && active) {
    const host = $('tool-feedback');
    if (!host.firstElementChild || feedbackReset?.()) {
      host.replaceChildren();
      feedbackReset = openFeedback(host, {repo:active, appRelease, session:currentSession, turns:history, plan:checklist.currentPlan(active.id), api});
    }
  }
  if (name === 'checklist') checklist.reveal();
  if (moveFocus) {
    const field = {files:'file-filter', search:'code-search-query'}[name];
    $(field || 'drawer-close').focus({preventScroll:true});
  }
}

/** Close a file back to its originating tool, or return keyboard focus to the navigation. */
function dismissTool() {
  const previous = activeTool;
  if (!previous) return;
  const reader = previous === 'reader';
  showTool(reader ? readerOrigin : null, false);
  const target = reader ? readerTrigger : toolbarCollapsed ? toolbarToggle : $('nav-' + previous);
  (target?.isConnected && target.getClientRects().length ? target : $('question')).focus({preventScroll:true});
}

for (const button of toolButtons) button.onclick = () => {
  if (button.dataset.tool === activeTool) dismissTool();
  else showTool(button.dataset.tool);
};
$('drawer-close').onclick = dismissTool;
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || !activeTool || event.defaultPrevented || event.isComposing) return;
  if (document.querySelector('dialog:modal, :popover-open') || !$('model-panel').classList.contains('hidden')) return;
  if (!drawer.contains(event.target) && !$('repo-navbar').contains(event.target)) return;
  event.preventDefault();
  dismissTool();
});

const openFile = createReader(message => toast(message), {
  show(dialog) {
    readerOrigin = activeTool;
    readerTrigger = document.activeElement;
    $('tool-reader').append(dialog);
    showTool('reader', false);
  },
  back: dismissTool,
});
const explorer = createExplorer(openFile);
const checklist = createChecklist(openFile, () => showTool('checklist', false), selectedModel);
const documentIndex = createDocumentIndex();
let retrieval = null;
const discovery = createDiscovery(url => importRepository(url, true));
const sectionsUI = createSections({api,toast,onChange:refreshRepos});
const sidebarUI = createSidebar({
  root:$('repo-list'), onOpen:(id,sessionId)=>openRepo(id,sessionId).catch(e=>toast(e.message)),
  onRepoAction:repoAction, onSectionAction:sectionAction, onMove:moveRepo, onSessionAction:sessionAction,
  loadSessions:repo=>api('/api/sessions?' + new URLSearchParams({repo})),
});
const el = (tag, className, text) => { const node = document.createElement(tag); if (className) node.className = className; if (text !== undefined) node.textContent = text; return node; };
const meter = usageMeter($('token-menu'), $('context-menu'));
function refreshUsage(exclude = '') {
  if (!active || !currentSession) return;
  const params = new URLSearchParams({repo: active.id, session: currentSession.id, exclude});
  const model = selectedModel();
  if (model && validModelId.test(model)) {
    params.set('model', model);
    params.set('effort', $('effort-choice').value || 'default');
  }
  meter.refresh(() => api('/api/chat/usage?' + params), JSON.stringify([active.id, currentSession.id]), exclude);
}
async function api(path, body, signal) {
  const response = await fetch(path, body === undefined ? {signal} : { signal, method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  if (response.status === 401) { window.location.replace('/login'); throw Error('请重新登录。'); }
  const data = await response.json(); if (!response.ok) throw Error(data.error || '请求失败。'); return data;
}
function toast(message) { $('toast').textContent = message; $('toast').classList.remove('hidden'); clearTimeout(toastTimer); toastTimer = setTimeout(() => $('toast').classList.add('hidden'), 9000); }
function setBusy(value) {
  busy = value;
  if (value) setModelMenu(false);
  discovery.setBusy(value);
  sectionsUI.setBusy(value);
  sidebarUI.setBusy(value);
  retrieval?.setBusy(value);
  for (const node of document.querySelectorAll('button, #repo-url, #model-choice, #custom-model, #effort-choice')) {
    if (node.closest('#repo-navbar, #tool-drawer, .code-reader, #sources, .repository-browser, #checklist-panel, #discover, #evaluation-panel, #document-index, .sections-dialog, #repo-list, .sidebar-menu, .diagram-viewer') || node.matches('#toolbar-toggle, .diagram-preview, .citation, .file-item')) continue;
    node.disabled = value;
  }
  updateRunControls();
  syncImportControls();
  if (!value) updateEfforts(false);
}
async function refreshRepos() {
  const [repos, sections] = await Promise.all([api('/api/repos'),api('/api/sections')]);
  if(active) {const updated=repos.find(r=>r.id===active.id);if(updated)active={...active,sectionId:updated.sectionId,pinned:updated.pinned};}
  discovery.setImported(repos); sectionsUI.setData(sections,repos);
  sidebarUI.render(sections,repos,active);
}
let visibleNote = null, noteRevision = 0;
function renderUpdateNote(note) {
  ++noteRevision;
  visibleNote = note && note.base === active?.sha ? note : null;
  $('update-note').classList.toggle('hidden', !visibleNote);
  if (!visibleNote) return;
  $('update-note-title').textContent = note.count > 0 ? `项目更新 · ${note.count} 个提交` : '项目更新';
  $('update-note-summary').textContent = note.summary;
  $('update-note-summary').title = note.summary;
  $('update-note-diff').href = note.url;
}
async function refreshUpdateNote() {
  if (!active || !currentSession || active.demo) return;
  const revision = ++noteRevision;
  const params = new URLSearchParams({repo: active.id, session: currentSession.id});
  const result = await api('/api/session/update-note?' + params);
  if (revision === noteRevision) renderUpdateNote(result.note);
}
$('update-note-dismiss').onclick = async () => {
  if (!visibleNote || busy) return;
  const repo = active.id, session = currentSession.id, {base, head} = visibleNote;
  try {
    await api('/api/session/update-note/dismiss', {repo, session, base, head});
    if (active?.id === repo && currentSession?.id === session && visibleNote?.head === head) renderUpdateNote(null);
  } catch (error) { toast(error.message); }
};
$('update-note-sync').onclick = () => { if (visibleNote && !busy) importRepository(active.id, false, true); };
async function refreshUpstreamBadges() {
  if (document.hidden || busy) return;
  try { sidebarUI.updateUpstream(await api('/api/repos')); await refreshUpdateNote(); } catch { /* Keep the last known state. */ }
}
setInterval(refreshUpstreamBadges, 60_000);
document.addEventListener('visibilitychange', refreshUpstreamBadges);
async function sidebarMutation(path,body,success,after) {
  if(busy)return;setBusy(true);
  try{await api(path,body);if(after)after();await refreshRepos();toast(success);}
  catch(e){toast(e.message);await refreshRepos().catch(()=>{});}
  finally{setBusy(false);}
}
function moveRepo(repo,sectionId){
  return sidebarMutation('/api/sections/assign',{repo:repo.id,sectionId,expectedSectionId:repo.sectionId},'项目已移动。');
}
function repoAction(action,repo){
  if(busy)return;
  if(action==='new-session'){createSession(repo.id);return;}
  if(action==='sync'){importRepository(repo.id, false, true);return;}
  if(action==='move'){sectionsUI.open(repo.id);return;}
  if(action==='pin'){sidebarMutation('/api/repos/pin',{repo:repo.id,pinned:!repo.pinned},repo.pinned?'已取消项目置顶。':'项目已在分区内置顶。');return;}
  if(action==='delete'&&confirm(`删除本地项目「${repo.id}」？将删除本地源码索引、该项目的全部会话、上手清单和向量索引。GitHub 仓库不受影响。`)){
    sidebarMutation('/api/repos/delete',{repo:repo.id,indexVersion:repo.indexVersion},'本地项目已删除。',()=>{
      if(active?.id===repo.id){sessionSync.close();++repoOpenVersion;active=null;currentSession=null;history=[];files=[];$('question').value='';showView('welcome');$('breadcrumb').textContent='仓库探索';}
    });
  }
}
function sectionAction(action,section){
  if(busy)return;
  if(action==='create'||action==='manage'){sectionsUI.open();return;}
  if(action==='rename'){const name=prompt('分区名称（最多 60 字）',section.name);if(name!==null)sidebarMutation('/api/sections/rename',{id:section.id,revision:section.revision,name},'分区已重命名。');}
  if(action==='delete'&&confirm(`删除分区「${section.name}」？仅可删除没有项目的空分区。`))sidebarMutation('/api/sections/delete',{id:section.id,revision:section.revision},'空分区已删除。');
}
function historical(item) { return !!item?.indexVersion && item.indexVersion !== active?.indexVersion; }
function appendSnapshot(parent, source) {
  parent.append(el('pre', '', source.text));
  if (/^https:\/\/github\.com\//i.test(source.url || '')) {
    const link = el('a', '', '在 GitHub 查看原文');
    link.href = source.url; link.target = '_blank'; link.rel = 'noopener noreferrer';
    parent.append(link);
  }
}
function canReadCurrent(item) {
  return !!item.indexVersion && item.indexVersion === active?.indexVersion;
}
function readSource(item, source) {
  return openFile(active.id, source.path, source.start, source.end, item.indexVersion);
}
function renderSources(chat) {
  const sources = chat?.sources || [];
  $('source-count').textContent = sources.length;
  if (!sources.length) {
    $('sources').replaceChildren(el('p', 'empty-note', '有源码依据的回答会在这里列出文件和引用片段。'));
    return;
  }
  $('sources').replaceChildren(...sources.map(source => {
    const details = el('details', 'source'); details.id = `source-${source.id}`;
    details.append(el('summary', '', `[${source.id}] ${source.path} · L${source.start}–${source.end}`));
    appendSnapshot(details, source);
    if (canReadCurrent(chat)) {
      const read = el('button', 'secondary', '阅读完整文件');
      read.type = 'button'; read.onclick = () => readSource(chat, source); details.append(read);
    } else details.append(el('p', 'muted', '此处保留回答生成时的源码摘录。'));
    return details;
  }));
}
function renderAnswer(container, item) {
  renderMarkdownAnswer(container, item.answer, item.sources, id => {
    renderSources(item);
    const target = $(`source-${id}`);
    if (target) target.open = true;
    if (canReadCurrent(item)) readSource(item, item.sources.find(source => source.id === id));
    else {
      const snapshot = container.parentElement.querySelector(`[data-snapshot="${id}"]`);
      if (!snapshot) { document.querySelector('.chat-sources').open = true; return target?.scrollIntoView({block: 'nearest'}); }
      const more = snapshot.parentElement.closest('details');
      if (more) more.open = true;
      snapshot.open = true;
      snapshot.querySelector('summary').focus();
    }
  }, item.mode === 'agent');
  // Saved investigation answers use a standalone bold paragraph for each fact title.
  for (const paragraph of container.querySelectorAll(':scope > p')) {
    if (paragraph.childNodes.length !== 1 || paragraph.firstElementChild?.tagName !== 'STRONG') continue;
    const heading = document.createElement('h3');
    heading.append(...paragraph.firstElementChild.childNodes);
    paragraph.replaceWith(heading);
  }
}
function answerEvidence(item, content, execution) {
  const byId = new Map(item.sources.map(source => [source.id, source]));
  const cited = new Set(Array.from(content.querySelectorAll('.citation'), button => button.dataset.sourceId));
  const ordered = new Set([...cited, ...byId.keys()]);
  const section = el('div', 'answer-evidence');
  const more = el('details', 'evidence-more');
  more.append(el('summary', '', `其他来源（${ordered.size - 1}）`));
  for (const id of ordered) {
    const source = byId.get(id);
    const current = canReadCurrent(item);
    const control = el(current ? 'button' : 'summary', 'evidence-row');
    const range = source.start === source.end ? source.start : `${source.start}–${source.end}`;
    control.append(el('span', 'evidence-action', current ? (cited.has(id) ? '查看依据' : '检索来源') : '查看摘录'),
      el('span', 'evidence-file', `[${id}] ${source.path}`), el('span', 'evidence-lines', `第 ${range} 行`));
    const parent = section.childElementCount ? more : section;
    const entry = el('div', 'evidence-entry');
    parent.append(entry);
    if (current) {
      control.type = 'button'; control.onclick = () => readSource(item, source); entry.append(control);
    } else {
      const snapshot = el('details', 'evidence-snapshot'); snapshot.dataset.snapshot = id;
      snapshot.append(control); appendSnapshot(snapshot, source); entry.append(snapshot);
    }
    // Historical answers may link an older supplemental citation to its original read.
    const proofs = (item.investigationRecord?.facts || []).flatMap(f => f.evidence || [])
      .concat(item.investigationRecord?.supplementalEvidence || []);
    const origin = proofs.find(p => p.source === id)?.readSource || id;
    const step = item.trace?.find(s => s.readSource === origin);
    if (step) {
      const link = el('button', 'evidence-origin', '读取过程');
      link.type = 'button';
      link.setAttribute('aria-label', `查看 ${id} 的读取过程`);
      link.onclick = () => execution.reveal(step);
      entry.append(link);
    }
  }
  if (ordered.size > 1) section.append(more);
  return section;
}
function addMessage(item) {
  const user = el('article', 'message user');
  user.setAttribute('aria-label', '你的问题');
  user.append(el('div', 'message-content', item.question));
  const assistant = el('article', 'message assistant');
  assistant.setAttribute('aria-label', '助手回答');
  const label = el('div', 'message-label');
  label.append(el('small', '', item.mode === 'agent' ? `AGENT · ${item.model || '默认模型'} · ${item.effort || 'default'}` : '检索摘录 · 未调用生成模型'));
  if (historical(item)) label.append(el('small', '', `历史版本 · ${(item.repoSha || '未知').slice(0, 7)} · 当前源码已更新`));
  if (item.versionInferred) label.append(el('small', '', '版本由迁移时索引推定'));
  const content = el('div', 'message-content'); renderAnswer(content, item);
  const params = {repo: active?.id, session: currentSession?.id, run: item.runId || item.id};
  const detailed = item.executionVersion || item.state;
  const buildPanel = detailed ? trajectoryPanel : executionPanel;
  const load = detailed ? query => api('/api/chat/run/execution?' + new URLSearchParams({...params,...query}))
    : event => api('/api/chat/run/tool?' + new URLSearchParams({...params, call:event.callId, round:event.round}));
  const execution = buildPanel(item, el, load, id => {
    const source = item.sources.find(s => s.id === id);
    if (!source) return;
    if (canReadCurrent(item)) return readSource(item, source);
    renderSources(item);
    document.querySelector('.chat-sources').open = true;
    const snapshot = $('source-' + id);
    if (snapshot) { snapshot.open = true; snapshot.querySelector('summary').focus(); }
  });
  assistant.append(label, execution.panel, content);
  if (item.sources.length) assistant.append(answerEvidence(item, content, execution));
  if (item.sessionSummary?.topics.length) {
    const { topics, olderTurns } = item.sessionSummary;
    const details = el('details', 'session-summary');
    details.append(el('summary', '', `会话自动摘要 · ${topics.length} 个话题`));
    const description = item.mode === 'agent' ? '本次问答参考的历史摘录' : '当前会话的历史摘录';
    details.append(el('p', 'muted', `${description}，从较早的 ${olderTurns} 轮中选取。`));
    for (const topic of topics) {
      details.append(el('strong', '', topic.question), el('p', '', topic.answer));
    }
    assistant.append(details);
  }
  $('messages').append(user, assistant);
  return { assistant, content, label, execution };
}
/** Render interrupted runs at their original time without inserting them into the model's history. */
function renderConversation() {
  const interrupted = interruptedRuns.map(r => ({
    ...r, executionVersion:1, id:r.runId, mode:'agent', answer:runLabels[r.state], trace:[], sources:[],
  }));
  [...history,...interrupted].sort((a,b) =>
    (a.time || Date.parse(a.createdAt)/1000 || 0) - (b.time || Date.parse(b.createdAt)/1000 || 0)
  ).forEach(addMessage);
}
function applyChatUpdates(items) {
  if (!items.length) return;
  const byId = new Map(history.map(item => [item.id, item]));
  for (const item of items) byId.set(item.id, item);
  const messages = $('messages');
  const nearBottom = messages.scrollHeight - messages.clientHeight - messages.scrollTop < 48;
  const oldTop = messages.scrollTop;
  const picked = new Map([...messages.querySelectorAll('.trajectory[open]')].map(n =>
    [n.dataset.execution, {selected:n.dataset.selected,tab:n.dataset.tab,mobile:n.querySelector('.trajectory-layout')?.dataset.mobile}]));
  const expanded = new Set([...messages.querySelectorAll('.execution[open], .execution details[open]')].map(executionKey));
  function executionKey(node) {
    return JSON.stringify([node.closest('.execution').dataset.execution, node.closest('[data-round]')?.dataset.round, node.dataset.call]);
  }
  history = [...byId.values()].sort((a, b) => a.id - b.id);
  messages.replaceChildren();
  renderConversation();
  for (const node of messages.querySelectorAll('.trajectory')) {
    const saved = picked.get(node.dataset.execution);
    if (saved?.selected) node.dataset.selected = saved.selected;
    if (saved?.tab) node.dataset.tab = saved.tab;
    if (saved?.mobile) node.querySelector('.trajectory-layout').dataset.mobile = saved.mobile;
  }
  for (const node of messages.querySelectorAll('.execution, .execution details')) {
    if (expanded.has(executionKey(node))) node.open = true;
  }
  refreshUsage();
  messages.scrollTop = nearBottom ? messages.scrollHeight : oldTop;
  renderSources(history.at(-1));
  refreshSessionList().catch(() => {});
}
async function openRepo(id, sessionId) {
  if (busy) return;
  const opening=++repoOpenVersion;
  const params = new URLSearchParams({id});
  if (sessionId) params.set('session', sessionId);
  const result = await api('/api/repo?' + params);
  if(opening!==repoOpenVersion)return;
  if (result.evaluation && !retrieval) {
    const {createRetrieval} = await import('./retrieval.js');
    if (opening !== repoOpenVersion) return;
    retrieval = createRetrieval();
  }
  detachChat();
  const entering = active?.id !== id || !$('welcome').classList.contains('hidden');
  if (entering || currentSession?.id !== result.session.id || active?.indexVersion !== result.repo.indexVersion) {
    showTool(null, false);
    $('tool-feedback').replaceChildren();
    feedbackReset = null;
    document.querySelector('.chat-sources').open = false;
  }
  interruptedRuns = result.interruptedRuns || [];
  active = result.repo; files = result.files; history = result.history; currentSession=result.session;
  renderUpdateNote(result.updateNote);
  sidebarUI.revealSession(active, currentSession, result.sessions);
  showView('project');
  $('breadcrumb').textContent = active.id; $('project-name').textContent = active.name; $('project-name').title = active.id; $('project-description').textContent = active.description;
  $('project-stats').replaceChildren(...[`${active.language}`, `${active.fileCount} 个文件`, `${active.chunkCount} 个片段`, active.demo ? '内置演示数据' : `commit ${active.sha.slice(0, 7)}`].map(t => el('span', '', t)));
  const sync = active.lastSync;
  $('sync-summary').textContent = sync?.previousSha ? `最近同步：新增 ${sync.added} · 更新 ${sync.updated} · 移出当前索引 ${sync.removed} · 未变 ${sync.unchanged}。历史会话与清单进度已保留。` : '';
  $('coverage').classList.toggle('hidden', !active.partial);
  const skipped = [active.skippedFileLimit ? `数量限制跳过 ${active.skippedFileLimit} 个` : '', active.skippedByteLimit ? `总量限制跳过 ${active.skippedByteLimit} 个` : '', active.treeTruncated ? 'GitHub 目录树返回不完整' : ''].filter(Boolean).join('；');
  $('coverage').textContent = `当前为部分索引：已收录 ${active.fileCount} 个文件（已发现候选 ${active.totalEligible} 个，失败 ${active.failedFiles?.length || 0} 个）。${skipped ? skipped + '。' : ''}未收录文件不会作为回答依据。`;
  explorer.setRepository(active, files);
  const offerChecklist = pendingChecklistChoices.delete(id);
  const firstVisit = firstChecklistVisits.delete(id);
  checklist.setRepository(active, {prompt: offerChecklist, entering, firstVisit});
  documentIndex.open(active);
  retrieval?.setRepository(active, result.evaluation);
  $('messages').replaceChildren();
  if (!history.length && !interruptedRuns.length) {
    const empty = el('div', 'empty-chat');
    const icon = el('span', 'empty-code', '{ }');
    icon.setAttribute('aria-hidden', 'true');
    const intro = el('button', 'prompt-option', '介绍项目');
    intro.type = 'button';
    const introPrompt =
      '请为第一次接触这个仓库的人介绍项目。先用一句话说明它做什么，再分成「业务场景」「解决的痛点」「整体架构」三个小节。' +
      '用一个具体例子介绍使用者和使用场景，说明项目简化了哪项工作。在「整体架构」小节先用 Mermaid 流程图画出一次有源码依据的操作，标出输入、处理模块和输出，再用正文解释并标注来源。材料不足以确定的连线不要画。' +
      '正文用新手能懂的中文。需要小标题时，用场景或功能的名称。关键判断就近引用仓库原文。';
    intro.onclick = () => {
      const input = $('question');
      if (!input.value.includes(introPrompt)) {
        input.value = input.value.trim() ? introPrompt + '\n\n' + input.value : introPrompt;
      }
      input.focus();
      input.setSelectionRange(input.value.length, input.value.length);
    };
    empty.append(icon, el('b', '', '从哪里开始了解这个项目？'), intro);
    $('messages').append(empty);
  }
  renderConversation(); renderSources(history.at(-1));
  sessionSync.open(active.id, currentSession.id, currentSession.history_revision, history.at(-1)?.id ?? 0);
  watchChat(result.chatRun);
  await refreshRepos();
  if (opening !== repoOpenVersion) return;
  syncImportControls();
  if (!firstVisit && !activeTool) $('question').focus({preventScroll:true});
}
async function refreshSessionList() {
  if (active) await sidebarUI.refreshSessions(active.id);
}
async function createSession(repo) {
  if (busy) return;
  ++repoOpenVersion;
  setBusy(true);
  try{const session=await api('/api/sessions/create',{repo,title:'新会话'});setBusy(false);await openRepo(repo,session.id);}catch(error){toast(error.message);}finally{setBusy(false);}
}
async function sessionAction(action,repo,session) {
  if(busy)return;
  const body={repo,sessionId:session.id};
  if(action==='delete'&&!confirm(`删除「${session.title}」及其全部对话？此操作无法撤销。`))return;
  if(action==='rename'){const title=prompt('会话名称（最多 80 字）',session.title);if(title===null)return;body.title=title;}
  if(action==='pin')body.pinned=!session.pinned;
  ++repoOpenVersion; setBusy(true);
  try{
    const result = await api(`/api/sessions/${action}`,body);
    if(action==='delete'&&currentSession?.id===session.id){setBusy(false);await openRepo(repo);}
    else {
      if (active?.id === repo && currentSession?.id === session.id) {
        currentSession = result.sessions.find(s=>s.id===session.id) || currentSession;
      }
      await sidebarUI.refreshSessions(repo);
    }
  }catch(error){toast(error.message);}finally{setBusy(false);sidebarUI.focusSessionMenu(session.id);}
}
$('mobile-projects').onclick = () => {
  const open = document.body.classList.toggle('mobile-projects');
  $('mobile-projects').setAttribute('aria-expanded', String(open));
  if (open) { $('new-repo').focus(); }
};
function showView(view) {
  document.body.classList.remove('mobile-projects');
  $('mobile-projects').setAttribute('aria-expanded', 'false');
  document.body.classList.toggle('in-project', view === 'project');
  $('repo-navbar').classList.toggle('hidden', view !== 'project');
  $('workspace-location').classList.toggle('hidden', view === 'project');
  if (view === 'welcome') {
    detachChat();
    sessionSync.close();
    showTool(null, false);
  }
  ['welcome', 'project'].forEach(id => $(id).classList.toggle('hidden', id !== view));
  $('new-repo').classList.toggle('active', view === 'welcome');
  if (view === 'welcome') { documentIndex.close(); discovery.show(); }
}
$('new-repo').onclick = () => { if (busy) return; ++repoOpenVersion; showView('welcome'); $('breadcrumb').textContent = '仓库探索'; $('repo-url').focus(); };
const repoInput = $('repo-url'), searchStatus = $('repo-search-status'), searchResults = $('repo-search-results');
let searchVersion = 0;
function resetRepoSearch() {
  searchVersion++;
  searchResults.replaceChildren(); searchStatus.textContent = '';
  $('import-button').textContent = repoInput.value.includes('/') ? '导入并索引' : '搜索仓库';
}
repoInput.addEventListener('input', resetRepoSearch);
$('import-form').onsubmit = async event => {
  event.preventDefault();
  if (busy) return;
  const name = repoInput.value.trim();
  if (name.includes('/')) { resetRepoSearch(); return importRepository(name); }
  if (!name) { repoInput.focus(); return; }
  if (searchStatus.dataset.pending === String(searchVersion)) return;
  resetRepoSearch();
  const version = searchVersion;
  searchStatus.dataset.pending = String(version);
  searchStatus.textContent = '正在搜索 GitHub…';
  try {
    const {items, partial} = await api('/api/repos/search?' + new URLSearchParams({q:name}));
    if (version !== searchVersion) return;
    searchStatus.textContent = (items.length ? `显示 ${items.length} 个候选 · 按 Star 从高到低排序` : '未找到匹配的公开仓库，请换个项目名。') + (partial ? ' GitHub 仅返回了部分结果。' : '');
    for (const item of items) {
      const row = el('li'), details = el('div');
      const link = el('a', '', item.id);
      link.href = item.url; link.target = '_blank'; link.rel = 'noopener noreferrer';
      details.append(link, el('p', '', item.description || '暂无简介'));
      const stars = el('span', 'repo-stars', item.stars == null ? 'Star 未知' : `★ ${item.stars.toLocaleString('zh-CN')}`);
      const button = el('button', 'secondary', '打开或导入'); button.type = 'button';
      button.setAttribute('aria-label', '打开或导入 ' + item.id);
      button.onclick = () => importRepository(item.id, true);
      row.append(details, stars, button); searchResults.append(row);
    }
  } catch (error) {
    if (version === searchVersion) searchStatus.textContent = error.message;
  } finally {
    if (version === searchVersion) delete searchStatus.dataset.pending;
  }
};
$('sync-button').onclick = () => { if (active && !active.demo) importRepository(active.id, false, true); };
function syncImportControls() {
  $('import-button').disabled = busy || importing;
  $('sync-button').disabled = busy || importing || !active || active.demo;
  $('sync-hint').textContent = active?.demo ? '内置演示仓库使用固定版本。'
    : syncingRepo && syncingRepo === active?.id ? $('progress-text').textContent : '';
}
async function importRepository(url, reuseExisting = false, sync = false) {
  if (busy) return;
  if (importing) { toast('已有项目正在导入或同步。'); return; }
  const opening = repoOpenVersion;
  const follow = !$('welcome').classList.contains('hidden') || (sync && active?.id === url);
  importing = true;
  syncingRepo = sync ? url : null;
  $('progress-panel').classList.remove('hidden');
  $('progress-text').textContent = url + ' · 准备导入…';
  $('progress-bar').value = 0;
  syncImportControls();
  try {
    const sessionId = sync && active?.id === url ? currentSession?.id : undefined;
    const body = sync ? {repo:url} : {url, reuseExisting};
    let job = await api(sync ? '/api/repo/sync' : '/api/import', {...body, model:selectedModel() || undefined});
    while (job.state === 'running') {
      $('progress-text').textContent = url + ' · ' + job.message; $('progress-bar').value = job.progress;
      syncImportControls();
      await new Promise(resolve => setTimeout(resolve, 700)); job = await api(`/api/jobs/${job.id}`);
    }
    if (job.state === 'error') throw Error(job.error);
    if (job.firstImport) firstChecklistVisits.add(job.repo.id);
    if (job.checklistChoice) pendingChecklistChoices.add(job.repo.id);
    if (follow && opening === repoOpenVersion && !busy) {
      await openRepo(job.repo.id, sessionId);
      if (job.warnings?.length) toast(job.warnings.join(' '));
    } else {
      await refreshRepos();
      toast([job.repo.id + (sync ? ' 已同步。' : ' 已导入。'), ...(job.warnings || [])].join(' '));
    }
  } catch (e) { toast(e.message); } finally { importing = false; syncingRepo = null; syncImportControls(); $('progress-panel').classList.add('hidden'); }
}
const runLabels = {
  queued: '正在等待后台执行…', running: '正在后台生成…', pausing: '正在等待当前步骤完成…', paused: '已暂停，可继续生成',
  committing: '正在保存回答…', cancelling: '正在停止…', cancelled: '已停止 · 未保存', failed: '生成失败',
};

/** Keep the primary button in stop mode from submission through the current run's final event. */
function updateRunControls() {
  const state = chatView?.run.state;
  const inProgress = submittingChat || !!chatView;
  const button = $('send-button');
  button.type = inProgress ? 'button' : 'submit';
  button.title = chatView?.retrying ? '取消重试' : inProgress ? '停止生成' : '发送问题';
  button.setAttribute('aria-label', button.title);
  button.disabled = busy || (inProgress && (runActionPending || !['queued', 'running', 'pausing', 'paused'].includes(state)));
  $('pause-button').classList.toggle('hidden', chatView?.retrying || !['queued', 'running', 'paused'].includes(state));
  $('pause-button').textContent = state === 'paused' ? '继续' : '暂停';
  $('pause-button').disabled = busy || runActionPending;
}

function rememberChat(repo, sessionId) {
  try {
    if (repo) sessionStorage.setItem('repopilot-active-chat', JSON.stringify({repo, sessionId}));
    else sessionStorage.removeItem('repopilot-active-chat');
  } catch { /* Storage may be disabled. The conversation can still be reopened. */ }
}

function detachChat() {
  chatView?.controller.abort();
  chatView = null;
  rememberChat();
  updateRunControls();
}

function watchChat(run) {
  detachChat();
  refreshUsage(run?.id);
  if (!run) return;
  const item = {...run, answer: '', sources: [], trace: [], mode: 'agent'};
  $('messages').querySelector('.empty-chat')?.remove();
  const view = addMessage(item);
  const status = el('small', 'muted', runLabels[run.state]);
  status.setAttribute('role', 'status');
  view.label.append(status);
  if (!item.answer) view.content.textContent = runLabels[run.state];
  const controller = new AbortController();
  const watch = {run, controller};
  chatView = watch;
  rememberChat(run.repo, run.sessionId);
  sessionSync.pause();
  updateRunControls();
  $('messages').scrollTop = $('messages').scrollHeight;

  let preview = '';
  let excerpt = '';
  let waiting = null;
  let retryTimer;

  function clearRetry() {
    clearInterval(retryTimer);
    waiting = null;
  }
  controller.signal.addEventListener('abort', clearRetry, {once: true});

  function showRetry() {
    if (!waiting) return;
    const seconds = Math.max(0, Math.ceil(waiting.until - Date.now() / 1000));
    status.textContent = seconds
      ? `${waiting.reason} ${seconds} 秒后自动重试（${waiting.attempt}/${waiting.limit}），可停止。`
      : `正在准备第 ${waiting.attempt} 次重试…`;
  }

  function showPending() {
    if (preview || excerpt) {
      view.content.replaceChildren(el('small', 'muted', preview ? '回答预览 · 生成中' : '已读取的源码摘录'),
        el('p', '', preview || excerpt));
    } else {
      view.content.textContent = runLabels[run.state] || '正在处理…';
    }
  }

  function state(value) {
    clearRetry();
    watch.retrying = false;
    if (value === 'running') preview = '';
    run.state = value;
    status.textContent = runLabels[value] || '';
    if (!item.answer) showPending();
    updateRunControls();
  }

  function finish(result, label) {
    detachChat();
    if (result) applyChatUpdates([result]);
    else {
      if (['cancelled','failed'].includes(run.state) && !interruptedRuns.some(r=>r.runId===run.id)) {
        interruptedRuns.push({runId:run.id,state:run.state,time:Date.now()/1000,question:run.question});
      }
      refreshUsage();
      status.textContent = label;
      view.content.textContent = label;
    }
    sessionSync.resume();
  }

  async function follow() {
    let after = 0;
    let retryDelay = 500;
    while (!controller.signal.aborted) {
      try {
        const params = new URLSearchParams({repo: run.repo, session: run.sessionId, run: run.id, after});
        const response = await fetch('/api/chat/run/events?' + params, {signal: controller.signal});
        if (chatView !== watch) return;
        if (response.status === 404) {
          if (!item.answer) view.content.textContent = '此任务的实时记录已不可用。';
          finish(null, '请查看会话中已保存的回答，或重新提问。');
          return;
        }
        if (!response.ok || !response.body) throw Error('暂时无法订阅问答任务。');
        if (waiting) showRetry();
        else status.textContent = runLabels[run.state];
        for await (const message of readSSE(response.body)) {
          if (chatView !== watch) return;
          const event = JSON.parse(message.data);
          after = event.seq;
          retryDelay = 500;
          if (event.type === 'retry-wait') {
            clearRetry();
            waiting = event;
            watch.retrying = true;
            updateRunControls();
            showRetry();
            retryTimer = setInterval(showRetry, 1000);
          }
          if (event.type === 'retry-start') {
            clearRetry();
            watch.retrying = true;
            updateRunControls();
            status.textContent = `正在进行第 ${event.attempt} 次重试…`;
          }
          if (event.type === 'retry-end') {
            watch.retrying = false;
            status.textContent = runLabels[run.state];
            updateRunControls();
          }
          if (event.type === 'run-state') {
            state(event.state);
            if (event.state === 'cancelled') {
              finish(null, runLabels.cancelled);
              return;
            }
          }
          if (event.type === 'answer-reset') {
            item.answer = '';
            view.content.textContent = runLabels[run.state];
          }
          if (event.type === 'answer-preview') {
            preview = event.text;
            showPending();
          }
          if (event.type === 'delta') {
            item.answer += event.delta;
            renderAnswer(view.content, item);
          }
          if (event.type === 'source') {
            item.sources.push(event.source);
            if (!excerpt && event.source.text?.trim()) {
              const text = event.source.text.trim();
              excerpt = event.source.path + ' · ' + Array.from(text).slice(0, 160).join('') + (Array.from(text).length > 160 ? '…' : '');
              if (!item.answer) showPending();
            }
            renderSources(item);
          }
          if (event.type === 'trajectory') view.execution.upsert?.(event.step);
          if (event.type === 'usage') meter.update(event);
          if (event.type === 'step') {
            item.trace.push(event);
            view.execution.append(event);
          }
          if (event.type === 'done') {
            finish(event.result);
            return;
          }
          if (event.type === 'error') {
            run.state = 'failed';
            finish(null, runLabels.failed);
            view.content.textContent = event.error || '未能完成回答。';
            if (!$('question').value) $('question').value = run.question;
            toast(event.error);
            return;
          }
        }
      } catch (error) {
        if (controller.signal.aborted) return;
      }
      status.textContent = '连接中断，正在重连…';
      await new Promise(resolve => setTimeout(resolve, retryDelay));
      retryDelay = Math.min(retryDelay * 2, 5000);
    }
  }
  follow();
}

/** Submit the user's edited question through the active chat. */
async function submitQuestion(question) {
  if (!active || busy || chatView || !question.trim()) return;
  if (!modelConfigured) { toast('请先配置模型 API Key，再发送问题。'); return; }
  if (!validModelId.test(selectedModel())) { toast('请选择模型或输入有效的模型 ID。'); return; }
  ++repoOpenVersion;
  const repo = active.id;
  const sessionId = currentSession.id;
  const runId = crypto.randomUUID();
  submittingChat = true;
  setBusy(true);
  try {
    const run = await api('/api/chat/runs', {
      repo, sessionId, question, runId, model: selectedModel(), effort: $('effort-choice').value,
    });
    $('question').value = '';
    watchChat(run);
  } catch (error) {
    // The start request may have reached the server before losing its response.
    const query = '/api/chat/run?' + new URLSearchParams({repo, session: sessionId});
    const existing = await api(query + '&run=' + runId).catch(() => api(query)).catch(() => null);
    if (existing?.run) watchChat(existing.run);
    else toast(error.message);
  } finally {
    submittingChat = false;
    setBusy(false);
  }
}

async function controlRun(action) {
  const watch = chatView;
  if (!watch || runActionPending) return;
  runActionPending = true;
  updateRunControls();
  try {
    const {run} = watch;
    await api('/api/chat/run/action', {repo: run.repo, sessionId: run.sessionId, runId: run.id, action});
  } catch (error) {
    if (chatView === watch) toast(error.message);
  } finally {
    runActionPending = false;
    updateRunControls();
  }
}
$('pause-button').onclick = () => controlRun(chatView?.run.state === 'paused' ? 'resume' : 'pause');
$('send-button').onclick = () => { if (chatView) controlRun('stop'); };

$('chat-form').onsubmit = e => { e.preventDefault(); submitQuestion($('question').value); };
$('question').onkeydown = e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); submitQuestion($('question').value); } };
const validModelId = /^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}$/;
function selectedModel() {
  return $('model-choice').value === '__custom__' ? $('custom-model').value.trim() : $('model-choice').value;
}
function renderModelChoices(selected = selectedModel()) {
  const models = sortModels(modelCatalog);
  if (!isListedModel(selected)) selected = models[0]?.id || '';
  const options = [];
  for (const model of models) {
    const option = el('option', '', model.id === 'deepseek-flash' ? 'DeepSeek-V4.1-Flash' : model.label.split(' · ')[0]); option.value = model.id;
    options.push(option);
  }
  const custom = el('option', '', '自定义模型 ID…'); custom.value = '__custom__';
  $('model-choice').replaceChildren(...options, custom);
  $('model-choice').size = Math.min(8, options.length + 1);
  if (models.some(m => m.id === selected)) $('model-choice').value = selected;
  else { $('model-choice').value = '__custom__'; $('custom-model').value = selected; }
}
let meterModelChoice = '';
function updateEfforts(reset = true) {
  const previous = reset ? 'default' : $('effort-choice').value;
  const model = selectedModel();
  const spec = modelCatalog.find(m => m.id === model) || { efforts: /^gpt-(?:[6-9]|[1-9][0-9]|5\.)/.test(model) ? ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'] : [] };
  const labels = { default: '模型默认', none: '不启用推理', low: '低', medium: '中 · 推荐', high: '高', xhigh: '极高', max: '最高', ultra: '超高' };
  $('effort-choice').replaceChildren(...['default', ...(spec?.efforts || [])].map(v => { const o = el('option', '', labels[v]); o.value = v; return o; }));
  $('effort-choice').value = [...$('effort-choice').options].some(o => o.value === previous) ? previous : 'default';
  $('model-choice').disabled = busy;
  $('custom-model-label').classList.toggle('hidden', $('model-choice').value !== '__custom__');
  $('custom-model').disabled = busy;
  $('effort-choice').disabled = busy || !spec?.efforts.length;
  const name = model === 'deepseek-flash' ? 'DeepSeek-V4.1-Flash' : model || '自定义模型';
  $('model-list-toggle').textContent = $('model-choice').selectedOptions[0]?.textContent || name;
  const effort = $('effort-choice').value;
  const choice = JSON.stringify([model, effort]);
  if (meterModelChoice !== choice) {
    meterModelChoice = choice;
    if (validModelId.test(model) && !chatView) refreshUsage();
  }
  $('model-name').textContent = name;
  $('effort-name').textContent = effort === 'default' ? '默认' : effort.charAt(0).toUpperCase() + effort.slice(1);
  $('model-toggle').setAttribute('aria-label', '选择模型与推理等级，' + name + '，' + $('effort-name').textContent);
  $('model-status').textContent = modelConfigured ? '● 当前模型 · ' + name : '请配置模型 API Key';
  try { if (model) localStorage.setItem('repopilot-model', model); localStorage.setItem('repopilot-effort', $('effort-choice').value); } catch {}
}
$('model-choice').onchange = () => updateEfforts();
$('model-list-toggle').onclick = () => setModelList($('model-choice').classList.contains('hidden'), true);
function setModelList(open, focus = false) {
  const list = $('model-choice');
  list.classList.toggle('hidden', !open);
  $('model-list-toggle').setAttribute('aria-expanded', String(open));
  if (focus) (open ? list : $('model-list-toggle')).focus({preventScroll: true});
  const selected = list.selectedOptions[0];
  if (open && selected) {
    const row = selected.getBoundingClientRect();
    const top = list.getBoundingClientRect().top + list.clientTop;
    const bottom = top + list.clientHeight;
    if (row.top < top) list.scrollTop += row.top - top;
    else if (row.bottom > bottom) list.scrollTop += Math.ceil(row.bottom - bottom);
  }
}
function finishModelChoice() {
  setModelList(false, true);
  if ($('model-choice').value === '__custom__') $('custom-model').focus();
}
$('model-choice').onclick = event => {
  if (event.target.tagName === 'OPTION') finishModelChoice();
};
$('model-choice').onkeydown = event => {
  if (event.key === 'Enter' || event.key === 'Escape') {
    event.preventDefault();
    event.stopPropagation();
    if (event.key === 'Enter') finishModelChoice();
    else setModelList(false, true);
  }
};
$('custom-model').oninput = () => updateEfforts();
$('custom-model').onkeydown = event => {
  if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); event.target.blur(); }
};
let fetchingModels = false, loadedModels = false;
/** Discover provider models on demand without blocking project navigation or chat. */
async function refreshModels(quiet = false) {
  if (fetchingModels) return;
  fetchingModels = true;
  $('refresh-models').disabled = true;
  try {
    const data = await api('/api/models');
    modelCatalog = [...data.models, ...modelCatalog.filter(m => !data.models.some(p => p.id === m.id))];
    renderModelChoices();
    updateEfforts(false);
    loadedModels = true;
  } catch (error) { if (!quiet) toast(error.message); } finally {
    fetchingModels = false;
    $('refresh-models').disabled = false;
  }
}
$('refresh-models').onclick = () => refreshModels();
$('effort-choice').onchange = () => updateEfforts(false);
function setModelMenu(open, restoreFocus = false) {
  setModelList(false);
  $('model-panel').classList.toggle('hidden', !open);
  $('model-toggle').setAttribute('aria-expanded', String(open));
  if (open) {
    $('model-list-toggle').focus();
    if (modelConfigured && !loadedModels) void refreshModels(true);
  }
  else if (restoreFocus) $('model-toggle').focus();
}
$('model-toggle').onclick = () => setModelMenu($('model-panel').classList.contains('hidden'));
document.addEventListener('pointerdown', event => {
  if (!event.target.closest('#model-panel, #model-toggle')) setModelMenu(false);
});
document.addEventListener('focusin', event => {
  if (!event.target.closest('#model-panel, #model-toggle')) setModelMenu(false);
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !$('model-panel').classList.contains('hidden')) {
    setModelMenu(false, true);
  }
});
async function init() {
  discovery.show();
  try {
    const status = await api('/api/status'); $('sign-out').classList.toggle('hidden', !status.privateWorkspace); modelConfigured = status.modelConfigured;
    appRelease = status.appRelease;
    modelCatalog = status.models;
    let savedModel, savedEffort;
    try { savedModel = localStorage.getItem('repopilot-model'); savedEffort = localStorage.getItem('repopilot-effort'); } catch {}
    renderModelChoices(savedModel && /^[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}$/.test(savedModel) ? savedModel : status.model);
    updateEfforts();
    if ([...$('effort-choice').options].some(o => o.value === savedEffort)) $('effort-choice').value = savedEffort;
    updateEfforts(false);
    await refreshRepos();
    let remembered;
    try { remembered = JSON.parse(sessionStorage.getItem('repopilot-active-chat') || 'null'); } catch {}
    if (remembered?.repo && remembered?.sessionId) await openRepo(remembered.repo, remembered.sessionId).catch(() => rememberChat());
  } catch (e) { $('model-status').textContent = '连接失败'; toast(e.message); }
}
init();
