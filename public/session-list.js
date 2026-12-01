// Each project owns its search input, result list, and pending request generation.
export function createSessionList({repoId, load, onSelect, onAction, menuTrigger, isBusy}) {
  const panel = document.createElement('div');
  panel.className = 'project-sessions';
  const search = document.createElement('input');
  search.type = 'search';
  search.placeholder = '搜索会话…';
  search.setAttribute('aria-label', '搜索 ' + repoId + ' 的会话名称或内容');
  const list = document.createElement('div');
  list.setAttribute('role', 'list');
  list.setAttribute('aria-label', repoId + ' 的会话');
  panel.append(search, list);
  let request = 0, selected = null, items = [];
  function render() {
    list.replaceChildren(...items.map(session => {
      const row = document.createElement('div');
      row.className = 'session-row';
      row.setAttribute('role', 'listitem');
      row.dataset.session = session.id;
      const choose = document.createElement('button');
      choose.type = 'button';
      choose.className = 'session-select sidebar-label';
      choose.textContent = session.title;
      choose.title = session.title + ' · ' + (session.messageCount || 0) + ' 条回答';
      choose.setAttribute('aria-label', '切换会话：' + session.title);
      if (session.id === selected) choose.setAttribute('aria-current', 'page');
      if (session.pinned) {
        const pin = document.createElement('span');
        pin.textContent = '置顶';
        pin.className = 'session-pin';
        choose.append(pin);
      }
      choose.onclick = () => { if (!isBusy()) onSelect(repoId, session.id); };
      const menu = menuTrigger('会话菜单：' + session.title, [
        {label:session.pinned ? '取消置顶' : '置顶会话', run:()=>onAction('pin',repoId,session)},
        {label:'重命名会话', run:()=>onAction('rename',repoId,session)},
        {label:'删除会话', danger:true, run:()=>onAction('delete',repoId,session)},
      ]);
      choose.disabled = menu.disabled = isBusy();
      row.append(choose, menu);
      return row;
    }));
    if (!items.length) list.textContent = search.value ? '没有匹配的会话' : '暂无会话';
  }
  async function refresh() {
    const ticket = ++request;
    try {
      const result = await load(repoId, search.value);
      if (ticket === request) { items = result; render(); }
    } catch (error) {
      if (ticket === request) list.textContent = error.message;
    }
  }
  search.oninput = refresh;
  return {
    panel, refresh,
    select(id) { selected = id; render(); },
    reveal(id, rows) { ++request; selected = id; items = rows; search.value = ''; render(); },
  };
}
