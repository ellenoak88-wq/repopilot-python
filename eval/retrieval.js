/** Mount the benchmark controls on first opening a supported repository in the evaluation environment. */
export function createRetrieval() {
  document.getElementById('tool-search').insertAdjacentHTML('beforeend', `<fieldset id="evaluation-panel" class="hidden">
          <legend>检索评测</legend>
          <div class="retrieval-actions">
            <label>题集 <select id="evaluation-split"><option value="dev">开发集</option><option value="test">保留测试集</option></select></label>
            <label><input id="evaluation-post-search" type="checkbox">含 Agent 调查问答（调用模型）</label>
            <button id="evaluation-run" type="button" class="secondary">运行对照评测</button>
            <a id="evaluation-download" class="hidden" download>下载最近报告</a>
          </div>
          <p id="evaluation-status" role="status"></p>
        </fieldset>`);
  const $ = id => document.getElementById(id);
  let repo = null, busy = false;
  let evaluation = null, evaluationTimer, starting = false;
  const split = $('evaluation-split');
  function sync() {
    $('evaluation-run').disabled = busy || starting || !evaluation?.matched || evaluation?.job?.state === 'running';
    split.disabled = starting || evaluation?.job?.state === 'running';
    $('evaluation-post-search').disabled = split.disabled;
  }
  async function request(path, body) {
    const response = await fetch(path, body === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const result = await response.json();
    if (!response.ok) throw Error(result.error || '评测请求失败。');
    return result;
  }
  function showEvaluation(value) {
    evaluation = value;
    clearTimeout(evaluationTimer);
    $('evaluation-panel').classList.toggle('hidden', !value);
    if (!value || !repo) { sync(); return; }
    const job = value.job;
    const link = $('evaluation-download');
    const params = new URLSearchParams({repo: repo.id, split: split.value});
    link.href = '/api/evaluation/report?' + params;
    link.classList.toggle('hidden', !value.reports.includes(split.value));
    const running = job?.state === 'running';
    const relevant = running || job?.split === split.value;
    $('evaluation-status').textContent = !value.matched ? '当前仓库版本与题集不匹配。'
      : relevant && job ? job.message : split.value === 'test' ? '保留集仅输出汇总指标。' : '同一份 JSON 报告对比 BM25 与混合检索。';
    sync();
    if (running) {
      const id = repo.id;
      evaluationTimer = setTimeout(async () => {
        try {
          const status = await request('/api/evaluation/status?repo=' + encodeURIComponent(id));
          if (repo?.id === id) showEvaluation(status);
        } catch (error) {
          if (repo?.id === id) {
            $('evaluation-status').textContent = error.message + '，请重新打开项目重试。';
          }
        }
      }, 2500);
    }
  }
  split.onchange = () => showEvaluation(evaluation);
  $('evaluation-run').onclick = async () => {
    if (!repo || !evaluation?.matched || starting) return;
    const id = repo.id;
    starting = true; sync();
    try {
      const job = await request('/api/evaluation/run', {repo:id, split:split.value, postSearch:$('evaluation-post-search').checked});
      if (repo?.id === id) showEvaluation({...evaluation, job});
    } catch (error) {
      if (repo?.id === id) $('evaluation-status').textContent = error.message;
    } finally { starting = false; sync(); }
  };
  return {
    setRepository(value, status) {
      repo = value;
      split.value = 'dev';
      showEvaluation(status);
    },
    setBusy(value) { busy=value; sync(); },
  };
}
