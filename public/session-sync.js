/** Follow committed messages. Each open session owns its cursor and outstanding request. */
export function createSessionSync(onChanges, onMissing) {
  let current = null;
  let controller = null;
  function pause() {
    controller?.abort();
    controller = null;
  }
  async function follow(session, signal) {
    let backoff = 1000;
    while (!signal.aborted) {
      try {
        const params = new URLSearchParams({
          repo: session.repo, session: session.id,
          revision: String(session.revision), after: String(session.after)
        });
        const requestSignal = AbortSignal.any([signal, AbortSignal.timeout(30000)]);
        const response = await fetch('/api/sessions/updates?' + params, {signal: requestSignal, cache:'no-store'});
        if (signal.aborted) return;
        if (response.status === 404) {
          onMissing(session);
          return;
        }
        if (response.status === 204) { backoff = 1000; continue; }
        if (!response.ok) throw Error('会话同步暂不可用');
        const batch = await response.json();
        if (signal.aborted) return;
        onChanges(batch.history);
        if (batch.history.length) session.after = batch.history.at(-1).id;
        if (!batch.more) session.revision = batch.revision;
        backoff = 1000;
      } catch (error) {
        if (signal.aborted) return;
        await new Promise(resolve => setTimeout(resolve, backoff));
        backoff = Math.min(10000, backoff * 2);
      }
    }
  }
  function resume() {
    if (current && !controller) {
      controller = new AbortController();
      void follow(current, controller.signal);
    }
  }
  return {
    open(repo, id, revision, after) {
      pause();
      current = {repo, id, revision, after};
      resume();
    },
    pause, resume,
    close() { pause(); current = null; }
  };
}
