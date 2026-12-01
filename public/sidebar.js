import { createSessionList } from './session-list.js';

const make=(tag,text,cls)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;if(cls)n.className=cls;return n;};
const iconPaths = {
  folder: 'M3 7V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v2M3 7v11a1 1 0 0 0 1 1h14l3-9H7l-3 9',
  closedFolder: 'M3 18V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1z',
  pin: 'm8 4 9 0-2 4v4l3 3H7l3-3V8zM12.5 15v5',
  menu: 'M5 12h.1m6.9 0h.1m6.9 0h.1',
};
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const path = document.createElementNS(svg.namespaceURI, 'path');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  path.setAttribute('d', iconPaths[name]);
  svg.append(path);
  return svg;
}

function showUpstream(badge, repo) {
  const status = repo.upstream;
  badge.textContent = status?.available ? '有更新' : status?.error ? '检查失败' : '';
  badge.hidden = !badge.textContent;
  badge.parentElement?.setAttribute('aria-label', `打开项目：${repo.id}${badge.textContent ? '，' + badge.textContent : ''}`);
  const button = badge.parentElement;
  if (button) button.title = status ? `${repo.id} · ${status.available ? '有更新' : status.error ? '检查失败' : '已是最新'} · ${new Date(status.checkedAt).toLocaleString()}` : repo.id;
  badge.title = status ? `最近检查 ${new Date(status.checkedAt).toLocaleString()} · ${status.error || status.remoteSha?.slice(0, 8)}` : '';
}

export function createSidebar({root,onOpen,onRepoAction,onSectionAction,onMove,loadSessions,onSessionAction}) {
  let busy=false,opened=null,dragging=null,serial=0;
  const expanded=new Map();
  const panels = new Map();
  const openProjects = new Set();
  let selectedProject = null;
  function sessionPanel(repoId) {
    if (!panels.has(repoId)) panels.set(repoId, createSessionList({
      repoId, load:loadSessions, onSelect:onOpen, onAction:onSessionAction,
      menuTrigger:trigger, isBusy:()=>busy,
    }));
    return panels.get(repoId);
  }
  const popup=make('div',undefined,'sidebar-menu');popup.hidden=true;popup.id='sidebar-context-menu';popup.setAttribute('role','menu');document.body.append(popup);
  function clearDrag(){dragging=null;root.querySelectorAll('.drop-target,.dragging').forEach(n=>n.classList.remove('drop-target','dragging'));}
  function close(focus=false){if(opened){opened.setAttribute('aria-expanded','false');if(focus&&opened.isConnected)opened.focus();}opened=null;popup.hidden=true;popup.replaceChildren();}
  function place(){
    if(!opened)return;const rect=opened.getBoundingClientRect();
    popup.style.left=`${Math.max(8,Math.min(rect.right-popup.offsetWidth,innerWidth-popup.offsetWidth-8))}px`;
    popup.style.top=`${Math.max(8,Math.min(rect.bottom+4,innerHeight-popup.offsetHeight-8))}px`;
  }
  function trigger(label,actions){
    const button=make('button',undefined,'sidebar-menu-trigger');button.append(icon('menu'));button.type='button';button.setAttribute('aria-label',label);button.title=label;
    button.setAttribute('aria-haspopup','menu');button.setAttribute('aria-expanded','false');button.setAttribute('aria-controls',popup.id);
    button.onclick=e=>{
      e.stopPropagation();if(busy)return;const same=opened===button;close();if(same)return;
      opened=button;button.setAttribute('aria-expanded','true');popup.setAttribute('aria-label',label);
      for(const action of actions){const item=make('button',action.label,action.danger?'danger':'');item.type='button';item.setAttribute('role','menuitem');item.onclick=()=>{close();action.run();};popup.append(item);}
      popup.hidden=false;place();popup.querySelector('button')?.focus();
    };
    button.onkeydown=e=>{if(e.key==='ArrowDown'){e.preventDefault();if(!opened)button.click();}};
    return button;
  }
  popup.onkeydown=e=>{
    if(e.key==='Escape'){e.preventDefault();close(true);return;}
    const items=[...popup.querySelectorAll('button')];let i=items.indexOf(document.activeElement);
    if(e.key==='ArrowDown')i=(i+1)%items.length;else if(e.key==='ArrowUp')i=(i+items.length-1)%items.length;else if(e.key==='Home')i=0;else if(e.key==='End')i=items.length-1;else if(e.key==='Tab'){close();return;}else return;
    e.preventDefault();items[i].focus();
  };
  document.addEventListener('click',e=>{if(opened&&!popup.contains(e.target)&&!opened.contains(e.target))close();});
  window.addEventListener('resize',place);window.addEventListener('scroll',e=>{if(!(e.target instanceof Node)||!popup.contains(e.target))place();},true);
  document.addEventListener('dragend',clearDrag);
  return {
    setBusy(value){busy=value;if(value){close();clearDrag();}for(const b of root.querySelectorAll('button'))b.disabled=value;for(const b of root.querySelectorAll('.repo-item'))b.draggable=!value;},
    revealSession(repo, session, sessions) {
      if (selectedProject !== repo.id) panels.get(selectedProject)?.select(null);
      selectedProject = repo.id;
      expanded.set(repo.sectionId || null, true);
      openProjects.add(repo.id);
      sessionPanel(repo.id).reveal(session.id, sessions);
    },
    async refreshSessions(repoId) {
      if (openProjects.has(repoId)) await panels.get(repoId)?.refresh();
    },
    focusSessionMenu(id) {
      root.querySelector('[data-session="' + CSS.escape(id) + '"] .sidebar-menu-trigger')?.focus();
    },
    updateUpstream(repos) {
      const byId = new Map(repos.map(repo => [repo.id, repo]));
      for (const row of root.querySelectorAll('.repo-row')) {
        const repo = byId.get(row.dataset.repo);
        if (repo && repo.indexVersion === row.dataset.version) showUpstream(row.querySelector('.repo-update'), repo);
      }
    },
    render(sections,repos,active){
      close();clearDrag();
      const live = new Set(repos.map(r=>r.id));
      for (const id of panels.keys()) if (!live.has(id)) { panels.delete(id); openProjects.delete(id); }
      root.replaceChildren(...[...sections,{id:null,name:'未分区'}].map(section=>{
        const group=make('section',undefined,'repo-group');group.dataset.section=section.id||'';group.setAttribute('aria-label',`${section.name}分区`);
        const heading=make('div',undefined,'repo-group-heading'),items=make('div',undefined,'repo-group-items');items.id=`repo-group-items-${++serial}`;
        const members=repos.filter(r=>r.sectionId===section.id).sort((a,b)=>Number(b.pinned)-Number(a.pinned));
        const toggle=make('button',undefined,'repo-group-toggle');toggle.type='button';toggle.setAttribute('aria-controls',items.id);
        const folder = icon('folder');
        toggle.append(folder, make('span', section.name, 'sidebar-label'));
        toggle.title = section.name;
        function setOpen(value) {
          expanded.set(section.id, value);
          toggle.setAttribute('aria-expanded', String(value));
          folder.firstChild.setAttribute('d', value ? iconPaths.folder : iconPaths.closedFolder);
          items.hidden = !value;
        }
        setOpen(expanded.get(section.id)??true);toggle.onclick=()=>{if(!busy)setOpen(items.hidden);};
        const sectionActions=section.id?[
          {label:'重命名分区',run:()=>onSectionAction('rename',section)},
          {label:'删除空分区',danger:true,run:()=>onSectionAction('delete',section)},
          {label:'管理分区',run:()=>onSectionAction('manage',section)}
        ]:[{label:'新建分区',run:()=>onSectionAction('create',section)},{label:'管理分区',run:()=>onSectionAction('manage',section)}];
        heading.append(toggle,trigger(`分区菜单：${section.name}`,sectionActions));group.append(heading,items);
        for(const repo of members){
          const row=make('div',undefined,`repo-row${active?.id===repo.id?' selected':''}`);row.dataset.repo=repo.id;
          const button = make('button', undefined, 'repo-item');
          button.type = 'button';
          button.append(make('span', repo.id, 'sidebar-label'));
          row.dataset.version = repo.indexVersion;
          const badge = make('span', undefined, 'repo-update');
          button.append(badge);
          showUpstream(badge, repo);
          if (repo.pinned) button.append(icon('pin'));
          if (repo.pinned) button.setAttribute('aria-description', '已置顶');
          if (active?.id === repo.id) button.setAttribute('aria-current', 'true');
          button.draggable = !busy;
          button.onclick=()=>{if(!busy&&!dragging)onOpen(repo.id);};
          button.ondragstart=e=>{if(busy){e.preventDefault();return;}close();dragging={...repo};row.classList.add('dragging');e.dataTransfer.effectAllowed='move';e.dataTransfer.setData('application/x-repopilot-repo',repo.id);e.dataTransfer.setData('text/plain',repo.id);};
          button.ondragend=clearDrag;
          const disclosure = make('button', undefined, 'repo-session-toggle');
          disclosure.type = 'button';
          disclosure.setAttribute('aria-label', repo.id + ' 的会话列表');
          const panel = sessionPanel(repo.id).panel;
          panel.id ||= 'project-sessions-' + (++serial);
          disclosure.setAttribute('aria-controls', panel.id);
          function showSessions(show) {
            panel.hidden = !show;
            disclosure.setAttribute('aria-expanded', String(show));
            disclosure.textContent = show ? '▾' : '▸';
          }
          showSessions(openProjects.has(repo.id));
          disclosure.onclick = () => {
            if (busy) return;
            if (panel.hidden) {
              openProjects.add(repo.id);
              showSessions(true);
              sessionPanel(repo.id).refresh();
            } else {
              openProjects.delete(repo.id);
              showSessions(false);
            }
          };
          row.append(disclosure,button,trigger(`项目菜单：${repo.id}`,[
            {label:'新建会话',run:()=>onRepoAction('new-session',repo)},
            ...(repo.demo ? [] : [{label:'同步源码',run:()=>onRepoAction('sync',repo)}]),
            {label:repo.pinned?'取消置顶':'置顶项目',run:()=>onRepoAction('pin',repo)},
            {label:'移动到分区…',run:()=>onRepoAction('move',repo)},
            {label:'删除本地项目',danger:true,run:()=>onRepoAction('delete',repo)}
          ]));items.append(row,panel);
        }
        group.ondragover=e=>{if(busy||!dragging)return;e.preventDefault();e.stopPropagation();e.dataTransfer.dropEffect=dragging.sectionId===section.id?'none':'move';
          root.querySelectorAll('.drop-target').forEach(n=>n.classList.remove('drop-target'));if(dragging.sectionId!==section.id)group.classList.add('drop-target');if(items.hidden)setOpen(true);};
        group.ondragleave=e=>{if(!group.contains(e.relatedTarget))group.classList.remove('drop-target');};
        group.ondrop=e=>{if(busy||!dragging)return;e.preventDefault();e.stopPropagation();const repo=dragging;clearDrag();if(repo.sectionId!==section.id)onMove(repo,section.id);};
        return group;
      }));
      for(const b of root.querySelectorAll('button'))b.disabled=busy;
    }
  };
}

