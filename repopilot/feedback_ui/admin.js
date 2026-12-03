const $ = id => document.getElementById(id);
const categories = {checklist:'上手清单',retrieval:'检索召回',answer:'回答与引用',interface:'功能或界面',other:'其他'};
const states = {open:'待处理',active:'处理中',closed:'已关闭'};
const fields = {traceId:'原始操作的追踪编号',project:'项目',version:'版本与定位',task:'清单内容',question:'问题',answer:'回答',sentence:'有疑问的句子',retrieved:'检索与已读证据',citations:'最终引用',excerpt:'来源摘录',expected:'预期文件或符号'};
const el = (tag,text) => { const node=document.createElement(tag);node.textContent=text;return node; };
for (const [id,options] of [['state',states],['category',categories],['edit-state',states],['edit-category',categories]]) {
  if (!id.startsWith('edit')) $(id).add(new Option('全部',''));
  for (const [value,label] of Object.entries(options)) $(id).add(new Option(label,value));
}
$('state').value='open';
let cursor=0, selected=null, sequence=0, filters;
async function api(path,body) {
  const res=await fetch('/admin/api/feedback'+path,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});
  const data=await res.json();if(!res.ok)throw Error(data.detail || '读取失败');return data;
}
async function refresh(append=false) {
  const token=++sequence;
  if(!append){filters={state:$('state').value,category:$('category').value,project:$('project').value.trim(),issue:$('issue-filter').value.trim()};cursor=0;}
  $('more').disabled=true;
  try{
    const result=await api('?'+new URLSearchParams({...filters,before:cursor}));
    if(token!==sequence)return;
    const list=$('list');if(!append)list.replaceChildren();
    for(const row of result.items){
      const button=el('button','');
      button.append(el('strong','FB-'+row.number+' · '+categories[row.category]),el('span',row.description),
        el('small',[states[row.state],row.project,row.issue,new Date(row.created_at).toLocaleString()].filter(Boolean).join(' · ')));
      button.onclick=()=>openItem(row.number).catch(e=>$('status').textContent=e.message);list.append(button);cursor=row.number;
    }
    $('pending').textContent=result.pending+' 条待处理';
    $('status').textContent=list.childElementCount?'':'没有符合条件的反馈。';
    $('more').hidden=!result.more;
  }catch(e){if(token===sequence)$('status').textContent=e.message;}
  finally{if(token===sequence)$('more').disabled=false;}
}
async function openItem(id){
  const row=await api('/'+id);selected=row;
  $('number').textContent='FB-'+row.number;
  $('received').textContent=new Date(row.created_at).toLocaleString()+' · 提交类型：'+categories[row.snapshot.category];
  $('description').textContent=row.snapshot.description;$('message').textContent='';
  $('snapshot').replaceChildren();
  for(const [key,text] of Object.entries(row.snapshot.attachments)){
    if(key==='appRelease'||key==='reviewRef')continue;
    const box=el('details','');box.append(el('summary',fields[key]||key),el('pre',text));$('snapshot').append(box);
  }
  if(row.traceUrl){
    const link=el('a','在 Jaeger 查看原始操作');link.href=row.traceUrl;link.target='_blank';link.rel='noopener noreferrer';
    $('snapshot').append(link);
  }
  setupReview(row);
  $('edit-category').value=row.category;$('edit-state').value=row.state;$('note').value=row.note;
  $('release').textContent='RepoPilot 发布版本 · '+(row.snapshot.attachments.appRelease || '未提供');
  $('edit-issue').value=row.issue || '';
  $('regression').value=row.regression || '';
  $('fixed-in').value=row.fixed_in || '';
  $('issue-actions').hidden=!row.issue;
  if(row.issue){
    const [repo, number]=row.issue.split('#');
    $('visit-issue').href='https://github.com/'+repo+'/issues/'+number;
  }
  if(!$('item').open)$('item').showModal();
}
let reviewTimer;
function setupReview(row){
  clearTimeout(reviewTimer);
  const answer=row.snapshot.category==='answer';
  $('review-panel').hidden=!answer && row.snapshot.category!=='retrieval';
  if($('review-panel').hidden)return;
  $('path-field').hidden=answer;
  $('source-field').hidden=$('quote-field').hidden=!answer;
  $('source-id').value=row.review?.source || '';
  $('quote').value=row.review?.quote || row.snapshot.attachments.sentence || '';
  $('expected-path').value=row.review?.expected || row.snapshot.attachments.expected || '';
  showReview(row,row.review);
}
function showReview(row,job){
  clearTimeout(reviewTimer);
  const busy=job && job.state!=='done', status=$('review-status');
  $('run-review').disabled=Boolean(busy)||!row.snapshot.attachments.reviewRef;
  status.replaceChildren();
  if(job?.report){
    for(const [title,key] of [['原反馈','original'],['重放结果','replay'],['依据与限制','evidence']])
      status.append(el('strong',title),el('p',job.report[key]));
  }else if(busy){
    status.textContent=job.state==='running'?'正在复现…':'已排队，等待执行器。';
    reviewTimer=setTimeout(async()=>{
      if(!sameItem(row))return;
      try{const next=await api('/'+row.number);if(sameItem(row))showReview(row,next.review);}
      catch(e){if(sameItem(row)){showReview(row,job);status.textContent='连接中断，正在重试。';}}
    },2200);
  }else if(!row.snapshot.attachments.reviewRef){
    status.textContent='缺少复现授权。请针对原回答重新提交反馈并勾选授权。';
  }
}
function sameItem(row){return selected===row && $('item').open;}
$('run-review').onclick=async()=>{
  const row=selected;
  $('run-review').disabled=true;
  try{
    const job=await api('/'+row.number+'/review',{source:$('source-id').value.trim(),quote:$('quote').value,expected:$('expected-path').value.trim()});
    if(sameItem(row))showReview(row,job);
  }catch(e){if(sameItem(row)){$('review-status').textContent=e.message;$('run-review').disabled=false;}}
};
$('edit-issue').oninput=()=>{$('issue-actions').hidden=!selected.issue || $('edit-issue').value!==selected.issue;};
$('related').onclick=()=>{
  $('filters').reset();$('state').value='';$('issue-filter').value=selected.issue;
  $('item').close();refresh();
};
$('filters').onsubmit=e=>{e.preventDefault();refresh();};
$('dismiss').onclick=()=>$('item').close();$('more').onclick=()=>refresh(true);
$('editor').onsubmit=async e=>{
  e.preventDefault();$('save').disabled=true;
  try{await api('/'+selected.number,{category:$('edit-category').value,state:$('edit-state').value,note:$('note').value,
      issue:$('edit-issue').value,regression:$('regression').value,fixed_in:$('fixed-in').value,revision:selected.revision});
    $('item').close();await refresh();
  }catch(err){$('message').textContent=err.message;}finally{$('save').disabled=false;}
};
refresh();
