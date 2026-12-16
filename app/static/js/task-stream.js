// The server emits LF-delimited SSE with one JSON data line per snapshot.
// Proof headers stay out of URLs, access logs, browser history and referrers.
export function watchTaskStream(url, options = {}) {
  const page = typeof document === 'undefined' ? null : document;
  let controller, cursor = '', ended = false, retryTimer;
  const close = () => { ended = true; controller?.abort(); clearTimeout(retryTimer); page?.removeEventListener('visibilitychange', visibility); };
  function visibility() {
    clearTimeout(retryTimer); controller?.abort(); controller = undefined;
    if (ended) return;
    if (page?.hidden) options.onConnection?.('paused');
    else void connect();
  }
  async function connect() {
    if (ended || page?.hidden || controller) return;
    const active = new AbortController(); controller = active;
    try {
      const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', signal: active.signal,
        headers: { Accept: 'text/event-stream', ...(cursor ? { 'Last-Event-ID': cursor } : {}), ...options.headers } });
      if (!response.ok || !response.headers.get('content-type')?.includes('text/event-stream')) {
        if ([401, 403, 404, 429].includes(response.status)) ended = true;
        throw new Error(response.status === 429 ? '实时连接过多，请稍后刷新' : '实时连接未建立，请刷新页面确认登录状态');
      }
      options.onConnection?.('connected');
      const reader = response.body.getReader(), decoder = new TextDecoder();
      let pending = '';
      try {
        while (!ended && !active.signal.aborted) {
          const { value, done } = await reader.read();
          if (done || active.signal.aborted) break;
          pending += decoder.decode(value, { stream: true });
          if (pending.length > 2000000) throw new Error('实时数据超过限制');
          let split;
          while ((split = pending.indexOf('\n\n')) >= 0) {
            const frame = pending.slice(0, split); pending = pending.slice(split + 2);
            let event = '', id = '', data = [];
            for (const line of frame.split('\n')) {
              if (line.startsWith('event:')) event = line.slice(6).trim();
              else if (line.startsWith('id:')) id = line.slice(3).trim();
              else if (line.startsWith('data:')) data.push(line.slice(5).trimStart());
            }
            if (event === 'snapshot') {
              options.onSnapshot?.(JSON.parse(data.join('\n')));
              cursor = id;
            } else if (event === 'done') {
              ended = true; options.onConnection?.('completed'); options.onDone?.();
            } else if (event === 'unavailable') {
              ended = true; throw new Error(JSON.parse(data.join('\n')).message);
            }
          }
        }
      } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
    } catch (error) {
      if (active.signal.aborted) return;
      options.onError?.(error);
    } finally {
      if (controller === active) controller = undefined;
      if (ended) page?.removeEventListener('visibilitychange', visibility);
    }
    if (!ended && !page?.hidden) { options.onConnection?.('reconnecting'); retryTimer = setTimeout(connect, 2000); }
  }
  page?.addEventListener('visibilitychange', visibility);
  void connect();
  return close;
}
