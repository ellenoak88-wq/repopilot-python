const types = {checklist:'上手清单有误或遗漏',retrieval:'没找到相关内容',answer:'当前回答（自动调查）',interface:'功能或界面异常',other:'其他反馈或建议'};
const labels = {operationId:'原操作编号',operationSummary:'操作诊断记录',reviewRef:'授权复现此回答的引用与检索记录',traceId:'原始操作的追踪编号',project:'仓库名',appRelease:'RepoPilot 发布版本',version:'仓库版本与定位信息',task:'清单条目',question:'用户问题',answer:'模型回答',sentence:'有疑问的句子',retrieved:'当时的检索与已读证据',citations:'最终引用',excerpt:'来源摘录',expected:'预期文件或符号'};
const element = (tag,text) => {const node=document.createElement(tag);if(text!==undefined)node.textContent=text;return node;};
const range = source => source.path+(source.start ? ':L'+source.start+(source.end!==source.start?'–'+source.end:'') : '');
const shorten = text => text.length<=19000 ? text : text.slice(0,18960)+'\n…（仅附以上节选）';

/** Mount a feedback draft for this session. A clean or submitted draft may refresh on reopening. */
export function openFeedback(host, {repo,appRelease,session,turns,plan,api}) {
  const dialog=element('div'); dialog.id='project-feedback';
  // Static markup only. Repository content, user input and previews use DOM text properties.
  dialog.innerHTML = `<form aria-label="项目反馈">
    <section data-compose><label>反馈对象<select data-type></select></label>
    <label data-picker>关联对象<select data-target></select></label>
    <label>问题说明<textarea data-description required maxlength="4000" rows="3" placeholder="你遇到了什么？原本预期是什么？"></textarea></label>
    <fieldset><legend>调查授权</legend><label><input type="checkbox" data-bound>冻结所选回答或清单、当时的证据和仓库版本供本机核对。清单需附仓库名和定位信息。</label>
    <label><input type="checkbox" data-model disabled>允许维护者的模型服务读取本次问题、回答及相关仓库片段，运行一次诊断和一次端到端验证</label>
    <label><input type="checkbox" data-context disabled>复现追问时，允许本机冻结此前会话及摘要，并向评审模型提供相关历史内容。未勾选时仅单题盲测。</label>
    <label><input type="checkbox" data-keep disabled>保存为长期回归用例，允许维护者再次运行已授权的验证</label></fieldset>
    <fieldset><legend>发送到维护者后台的附件</legend><p>勾选要发送的内容，可在预览前编辑或删减。</p><div data-fields></div></fieldset></section>
    <section data-review hidden><h3>发送预览</h3><div data-preview></div></section>
    <p data-status role="status"></p><div class="fb-actions"><button type="button" data-back hidden>返回编辑</button><button data-submit>预览反馈</button></div></form>`;
  const get=name=>dialog.querySelector('[data-'+name+']');
  const category=get('type'),target=get('target'),form=dialog.querySelector('form');
  for(const [key,value] of Object.entries(types))category.add(new Option(value,key));
  category.value=turns.length?'answer':plan?'checklist':'other';
  let step='edit', pending=false, prior='', requestId='';
  const chosen=()=>turns.find(t=>String(t.id)===target.value);
  function options(){
    target.replaceChildren();
    if(category.value==='checklist'){
      if(plan?.failedAttempt || plan?.failure)target.add(new Option('最近一次生成失败','failed'));
      if(plan && !plan.failedAttempt)target.add(new Option('整份清单或遗漏项',''));
      for(const t of plan?.tasks||[])target.add(new Option(t.title,t.id));
    }else if(['retrieval','answer'].includes(category.value)){
      for(const t of [...turns].reverse())target.add(new Option(t.question.slice(0,90),String(t.id)));
      if(!target.length)target.add(new Option('当前会话还没有回答',''));
    }
    get('picker').hidden=!target.length;fields();
  }
  function fields(){
    for(const key of ['bound','model','keep','context'])get(key).checked=false;
    get('context').disabled=true;
    get('model').disabled=get('keep').disabled=true;
    const root=get('fields');root.replaceChildren();
    function add(key,value='',editable=false){
      if(!value && !editable)return;
      const row=element('div'),label=element('label'),check=element('input'),edit=element('textarea');
      check.type='checkbox';check.dataset.field=key;edit.setAttribute('aria-label',labels[key]);
      edit.readOnly=['reviewRef','traceId','operationId','operationSummary'].includes(key);edit.maxLength=key==='appRelease'?160:20000;edit.rows=3;edit.value=shorten(String(value));edit.hidden=true;
      check.onchange=()=>{
        edit.hidden=!check.checked;if(check.checked&&!edit.value)edit.focus();
        if(key==='operationSummary' && check.checked)root.querySelector('[data-field="operationId"]').checked=true;
        if(key==='operationId' && !check.checked){
          const summary=root.querySelector('[data-field="operationSummary"]');
          if(summary){summary.checked=false;summary.onchange();}
        }
      };
      label.append(check,document.createTextNode(labels[key]));row.append(label,edit);root.append(row);
      if(key==='reviewRef'){
        row.hidden=true;
        check.checked=get('bound').checked;
        
      }
    }
    const artifact = category.value==='checklist' ? (target.value==='failed' ? plan.failure || plan : plan)
      : ['retrieval','answer'].includes(category.value) ? chosen() : null;
    get('bound').disabled=category.value==='checklist' ? !artifact || !!artifact.failedAttempt : !artifact?.reviewRef;
    if (artifact && !artifact.appRelease) root.append(element('p','这项历史内容没有记录生成时的 RepoPilot 版本。'));
    if (artifact?.operationId) {
      const oid = artifact.operationId;
      add('operationId',oid);
      const marker = root.lastElementChild;
      api('/api/operations?id='+encodeURIComponent(oid)).then(info=>{
        if (step!=='edit' || marker.parentNode!==root || !info.events?.length) return;
        add('operationSummary',info.summary);
      }).catch(()=>{});
    }
    add('appRelease', artifact ? artifact.appRelease : appRelease);
    if (artifact?.traceId) {
      add('traceId',artifact.traceId);
    } else {
      const label=element('label'), check=element('input'), hint=element('small');
      check.type='checkbox';check.dataset.field='traceId';check.disabled=true;
      hint.id='feedback-trace-hint';check.setAttribute('aria-describedby',hint.id);
      if (category.value==='checklist') {
        hint.textContent=artifact?'这份清单生成时未记录追踪编号。':'当前没有可关联的清单。';
      } else if (['answer','retrieval'].includes(category.value)) {
        hint.textContent=artifact?'这条回答生成时未记录追踪编号。':'当前没有可关联的回答。';
      } else {
        hint.textContent='选择清单、检索或回答反馈，可关联对应操作的追踪编号。';
      }
      label.append(check,document.createTextNode(labels.traceId));
      const row=element('div');row.append(label,hint);root.append(row);
    }
    add('project',repo.id);
    if(category.value==='checklist' && plan && !artifact.failedAttempt){
      const tasks=target.value?plan.tasks.filter(t=>t.id===target.value):plan.tasks;
      add('version',[plan.sha,plan.id,'revision '+plan.revision,target.value].filter(Boolean).join(' · '));
      const gapText=!target.value?(plan.gaps||[]).map(g=>'待确认 · '+g.title+'：'+g.message):[];
      add('task',[...(!target.value && plan.introduction ? [plan.introduction] : []),...tasks.map(t=>t.title+'\n'+t.description),...gapText].join('\n\n'));
      add('excerpt',tasks.map(t=>range(t.source)+'\n'+t.source.text).join('\n\n'));
    }else if(['retrieval','answer'].includes(category.value)){
      const t=chosen();
      if(t){
        add('version',[t.repoSha,session?.id,'回答 '+t.id].filter(Boolean).join(' · '));
        add('reviewRef',t.reviewRef);
        add('question',t.question);add('answer',t.answer);
        const snap=t.evidenceSnapshot, sources=t.sources||[];
        if(snap){
          add('retrieved',snap.retrieved.map(r=>r.tool+' · '+range(r)+(r.id?' ['+r.id+']':'')).join('\n')||'本轮未返回证据片段。');
          add('citations',snap.citedIds.map(id=>{const s=sources.find(x=>x.id===id);return '['+id+'] '+(s?range(s):'');}).join('\n')||'本轮没有最终引用。');
        }else {
          root.append(element('p','这条历史回答未保存检索快照。可以附上当时的问答或来源摘录。'));
          add('retrieved','该轮历史检索记录不可用。');
        }
        add('excerpt',sources.map(s=>'['+s.id+'] '+range(s)+'\n'+s.text).join('\n\n'));
      }
      if(category.value==='retrieval')add('expected','',true);
      else add('sentence','',true);
    }
  }
  function contents(){
    const attachments={};
    for(const check of get('fields').querySelectorAll('input:checked')){
      const value=check.closest('div').querySelector('textarea').value.trim();
      if(value)attachments[check.dataset.field]=value;
    }
    if (!attachments.operationId) delete attachments.operationSummary;
    const bound=get('bound').checked;
    const kind=bound && category.value==='checklist' && plan && !plan.failedAttempt && attachments.project && attachments.version?'checklist':bound && attachments.reviewRef?'turn':'none';
    if(kind==='none')delete attachments.reviewRef;
    const includeContext=kind==='turn' && get('model').checked && get('context').checked;
    return {...(includeContext?{includeContext}:{}),consent:{target:kind,model:kind!=='none' && get('model').checked,regression:kind!=='none' && get('keep').checked},category:category.value,description:get('description').value.trim(),attachments};
  }
  function review(show){
    step=show?'review':'edit';get('compose').hidden=show;get('review').hidden=!show;
    get('back').hidden=!show;get('submit').textContent=show?'确认发送':'预览反馈';get('status').textContent='';
  }
  get('model').onchange=()=>{
    get('context').disabled=!get('model').checked || !['answer','retrieval'].includes(category.value);
    if(get('context').disabled)get('context').checked=false;
  };
  get('bound').onchange=()=>{
    const ref=get('fields').querySelector('[data-field="reviewRef"]');if(ref)ref.checked=get('bound').checked;
    if(!get('bound').checked)get('model').checked=get('keep').checked=false;
    if(category.value==='checklist' && get('bound').checked){
      for(const field of ['project','version']){
        const box=get('fields').querySelector('[data-field="'+field+'"]');
        if(box){box.checked=true;box.onchange();}
      }
    }
    get('model').disabled=get('keep').disabled=!get('bound').checked;
    get('model').onchange();
  };
  category.onchange=options;target.onchange=fields;get('back').onclick=()=>review(false);
  let dirty=false;
  form.addEventListener('input', () => { dirty=true; });
  form.addEventListener('change', () => { dirty=true; });
  form.onsubmit=async event=>{
    event.preventDefault();if(pending||step==='done')return;
    const values=contents(), key=JSON.stringify(values);
    if(!values.description){get('description').focus();return;}
    if(get('bound').checked && values.consent.target==='none'){
      get('status').textContent='请选择可调查的对象并保留必要的定位信息，或取消冻结授权。';return;
    }
    if(step==='edit'){
      if(new TextEncoder().encode(key).length>92000){get('status').textContent='附件过大，请删减后预览。';return;}
      const preview=get('preview');preview.replaceChildren(element('strong',types[values.category]),element('p',values.description));
      if(values.includeContext)preview.append(element('p','历史复现已授权。评审模型可以读取此前的会话内容。'));
      preview.append(element('p',values.consent.target==='none'?'仅提交所选附件。':[
        '已绑定当前对象及其仓库快照',values.consent.model?'允许维护者模型核对':'仅本地核对',
        values.consent.regression?'保留回归用例':'仅本次调查，结束后释放本地调查快照'].join(' · ')));
      for(const [name,value] of Object.entries(values.attachments))preview.append(element('h4',labels[name]),element('pre',name==='reviewRef'?'仅授权核对此次回答':value));
      if(!Object.keys(values.attachments).length)preview.append(element('small','仅发送反馈类型和问题说明。'));
      review(true);get('submit').focus();return;
    }
    if(key!==prior){requestId=crypto.randomUUID();prior=key;}
    pending=true;get('submit').disabled=get('back').disabled=true;
    try{
      const result=await api('/api/feedback',{requestId,...values});
      get('review').hidden=true;get('submit').hidden=get('back').hidden=true;
      get('status').textContent='已收到，反馈编号 FB-'+result.number+'。';step='done';
    }catch(error){get('status').textContent=error.message+' 表单已保留。';}
    finally{pending=false;get('submit').disabled=get('back').disabled=false;}
  };
  options();host.append(dialog);
  return () => !pending && (step==='done' || (!dirty && step==='edit'));
}
