import { watchTaskStream } from './task-stream.js';
import { customerConfirm, downloadJsonInPlace } from './customer-confirmation.js';

const root = document.getElementById('cardRepair');
if (root) init();
function init() {
  const el = id => document.getElementById(id);
  const repairContainer = root.closest('.redeem-action-column, .split-content-panel');
  let positionFrame = 0;
  const positionRepairDialog = () => {
    positionFrame = 0;
    const dialog = el('repairOrder');
    if (!dialog || !repairContainer?.isConnected) return;
    const viewport = window.visualViewport;
    const vw = viewport?.width || window.innerWidth, vh = viewport?.height || window.innerHeight;
    const vx = viewport?.offsetLeft || 0, vy = viewport?.offsetTop || 0;
    const bounds = repairContainer.getBoundingClientRect();
    const left = Math.max(vx, bounds.left), top = Math.max(vy, bounds.top);
    const right = Math.min(vx + vw, bounds.right), bottom = Math.min(vy + vh, bounds.bottom);
    const area = right - left > 80 && bottom - top > 80 ? { left, top, right, bottom } : { left: vx, top: vy, right: vx + vw, bottom: vy + vh };
    const gap = area.right - area.left < 460 ? 16 : 24;
    dialog.style.left = (area.left + (area.right - area.left) / 2) + 'px';
    dialog.style.top = (area.top + (area.bottom - area.top) / 2) + 'px';
    dialog.style.width = Math.min(560, area.right - area.left - gap * 2) + 'px';
    dialog.style.maxHeight = Math.max(120, area.bottom - area.top - gap * 2) + 'px';
  };
  const scheduleRepairPosition = () => { if (!positionFrame) positionFrame = requestAnimationFrame(positionRepairDialog); };
  let verified = null, code = '', downloadToken = '', job = null, closeStream = null, busy = false, generation = 0;
  let elapsedTimer = null, jobStartedAt = 0;
  const fmtElapsed = ms => { const s = Math.max(0, Math.floor(ms / 1000)); return String(Math.floor(s / 60)).padStart(2, '0') + ':' + String(s % 60).padStart(2, '0'); };
  const stopElapsed = () => { if (elapsedTimer) { clearInterval(elapsedTimer); elapsedTimer = null; } };
  const startElapsed = () => { stopElapsed(); jobStartedAt = Date.now(); const node = el('repairElapsed'); if (node) node.textContent = '已耗时 00:00'; elapsedTimer = setInterval(() => { const n = el('repairElapsed'); if (n) n.textContent = '已耗时 ' + fmtElapsed(Date.now() - jobStartedAt); }, 1000); };
  const finishElapsed = () => { stopElapsed(); const n = el('repairElapsed'); if (n && jobStartedAt) n.textContent = '总耗时 ' + fmtElapsed(Date.now() - jobStartedAt); };
  const node = (tag, value) => { const element = document.createElement(tag); element.textContent = String(value ?? ''); return element; };
  const summarize = value => String(value || '').replace(/\s+/g, ' ').trim().slice(0, 240);
  const error = message => {
    const text = summarize(message);
    for (const id of ['repairAlert', 'repairDialogAlert']) {
      const target = el(id);
      if (target) { target.textContent = text; target.hidden = !text; }
    }
  };
  const icons = () => window.lucide?.createIcons();
  const stop = () => { closeStream?.(); closeStream = null; };
  function lock(value) {
    busy = value;
    el('repairVerifyButton').disabled = value;
    el('repairCode').disabled = value;
    el('repairDownloadToken').disabled = value;
    el('repairConfirmButton').disabled = value;
    el('repairChangeCode').disabled = value;
  }
  async function request(url, body) {
    const csrf = decodeURIComponent((document.cookie.split('; ').find(value => value.startsWith('csrf_token=')) || '=').split('=').slice(1).join('='));
    const response = await fetch(url, { method: 'POST', credentials: 'same-origin', cache: 'no-store',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': csrf }, body: JSON.stringify(body), signal: AbortSignal.timeout(30000) });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '请求未完成，请重新核对订单');
    return data;
  }
  function token() { return el('repairTurnstile')?.querySelector('input[name="cf-turnstile-response"]')?.value || ''; }
  function resetChallenge() { if (el('repairTurnstile')) window.resetTurnstile?.('repairTurnstile'); }
  function showOrder(data) {
    const subject = data.subject;
    const fields = [ ['订单记录', subject.order_no], ['交付账号', subject.email], ['商品套餐', subject.product_name],
      ['席位类型', subject.seat_type === 'premium' ? '高级席位' : '标准席位'], ['卡密', subject.code_hint],
      ['交付时间', String(subject.delivered_at || '').replace('T', ' ').slice(0, 19)],
      ['订单到期', subject.valid_until ? String(subject.valid_until).replace('T', ' ').slice(0, 19) : '未设置固定到期时间'] ];
    el('repairOrderDetails').replaceChildren(...fields.flatMap(([label, value]) => [node('dt', label), node('dd', value)]));
    el('repairCodeForm').hidden = true; el('repairTask').hidden = true;
    const orderDialog = el('repairOrder');
    orderDialog.hidden = false;
    positionRepairDialog();
    if (!orderDialog.open) orderDialog.showModal();
    el('repairConfirmButton').hidden = false; el('repairConfirmButton').querySelector('span').textContent = data.existing_status ? '确认账号并查看结果' : '确认账号并刷新 JSON';
    el('repairDownloadLink').hidden = true; el('repairDownloadLink').removeAttribute('href');
    el('repairReconnect').hidden = true; icons();
  }
  el('repairCodeForm').addEventListener('submit', async event => {
    event.preventDefault(); if (busy) return;
    const current = ++generation; stop(); error();
    code = el('repairCode').value.trim();
    if (!code) return error('请输入完整卡密');
    downloadToken = el('repairDownloadToken').value.trim();
    if (downloadToken.includes('/')) {
      try {
        const link = new URL(downloadToken, location.origin);
        if (link.origin !== location.origin || !/^\/redeem\/delivery\/[A-Za-z0-9_.-]+$/.test(link.pathname)) throw new Error();
        downloadToken = link.pathname.split('/').pop();
      } catch (_) { return error('原下载链接格式不正确'); }
    }
    if (el('repairTurnstile') && !token()) return error('请先完成人机验证');
    lock(true); el('repairVerifyButton').querySelector('span').textContent = '正在核对订单';
    try {
      const data = await request('/refresh/card/verify', { code, download_token: downloadToken || null, turnstile_token: token() || null });
      if (current !== generation) return;
      verified = data; job = null; showOrder(data);
    } catch (failure) { if (current === generation) error(failure.message); }
    finally { if (current === generation) { lock(false); resetChallenge(); el('repairVerifyButton').querySelector('span').textContent = '核对订单'; } }
  });
  function connect() {
    stop(); const current = generation;
    el('repairTask').hidden = false; el('repairConnection').textContent = '正在连接'; el('repairReconnect').hidden = true;
    startElapsed();
    closeStream = watchTaskStream('/refresh/events/' + encodeURIComponent(job.task_uuid), {
      headers: { 'X-Repair-Token': job.access_token },
      onSnapshot(state) {
        if (current !== generation) return;
        job.status = state.status;
        const labels = { pending: '等待刷新', running: '正在刷新 JSON', completed: 'JSON 已刷新', failed: '刷新未完成' };
        el('repairTaskStatus').textContent = labels[state.status] || state.status;
        const phaseMessage = state.status === 'pending' ? '任务已排队，等待执行' :
          state.status === 'running' ? '正在安全刷新账号凭据，请稍候' :
          state.status === 'completed' ? (state.download_token ? '更新后的文件已就绪' : '本次下载入口已使用或已过期') :
          '刷新未完成，请稍后重试';
        el('repairTaskMessage').textContent = state.error_message ? summarize(state.error_message) : phaseMessage;
        const bar = el('repairProgressBar');
        const stepLogin = el('repairStepLogin'), stepRefresh = el('repairStepRefresh'), stepReady = el('repairStepReady');
        const setPct = value => {
          const percent = Math.min(100, Math.max(0, Math.round(Number(value) || 0)));
          bar.value = percent / 100;
          const label = el('repairPercent');
          if (label) label.textContent = percent + '%';
        };
        if (state.status === 'running') {
          const text = (state.events || []).map(entry => String(entry.message || '')).join('\n');
          const doneLogin = /重新登录完成|已取得新 RT|完整重新授权完成|恢复工作区会话凭据|会话刷新成功/.test(text);
          const inRefresh = /保存更新|凭据有效期检查通过|等待写入|已入库/.test(text);
          // 按任务阶段显示进度：登录 30% → 授权完成 68% → 凭据就绪 88% → 完成 100%
          let pct = 8;
          if (/已触发邮箱验证码|执行完整重新登录/.test(text)) pct = 30;
          if (/codex 授权完成|恢复工作区凭据|完整重新授权取得新 RT/.test(text)) pct = 68;
          if (/重新登录完成|已取得新 RT 与工作区凭据|凭据有效期检查通过/.test(text)) pct = 88;
          setPct(pct);
          stepLogin.className = doneLogin ? 'is-done' : 'is-current';
          stepRefresh.className = doneLogin ? (inRefresh ? 'is-current' : '') : '';
          stepReady.className = '';
        } else if (state.status === 'pending') {
          setPct(5);
          stepLogin.className = 'is-current'; stepRefresh.className = ''; stepReady.className = '';
        } else if (state.status === 'completed') {
          setPct(100);
          stepLogin.className = 'is-done'; stepRefresh.className = 'is-done'; stepReady.className = 'is-current';
          finishElapsed();
        } else if (state.status === 'failed') {
          setPct(0);
          stepLogin.className = ''; stepRefresh.className = ''; stepReady.className = 'is-error';
          finishElapsed();
        }
        el('repairDownloadLink').hidden = !state.download_token;
        if (state.download_token) el('repairDownloadLink').href = '/refresh/download/' + encodeURIComponent(state.download_token);
        else el('repairDownloadLink').removeAttribute('href');
        el('repairConfirmButton').hidden = true;
        el('repairStopButton').hidden = !['pending', 'running'].includes(state.status);
        el('repairStopButton').disabled = false;
        if (state.status === 'pending' && state.queue_ahead > 0) {
          el('repairTaskMessage').textContent = '排队等待执行，前方还有 ' + state.queue_ahead + ' 个任务';
        }
        if (['pending', 'running'].includes(state.status)) el('repairChangeCode').disabled = true;
        else el('repairChangeCode').disabled = false;
      },
      onConnection(state) {
        if (current !== generation) return;
        el('repairConnection').textContent = ({ connected: '实时连接', reconnecting: '连接中断，正在重连', completed: '记录已同步' })[state] || state;
        el('repairReconnect').hidden = state !== 'reconnecting';
      },
      onError(failure) {
        if (current !== generation) return;
        el('repairConnection').textContent = failure.message; el('repairReconnect').hidden = false; el('repairChangeCode').disabled = false;
      },
    });
  }
  el('repairConfirmButton').onclick = async () => {
    if (!verified || busy) return;
    const current = generation; lock(true); error();
    const orderDialog = el('repairOrder');
    const orderWasOpen = Boolean(orderDialog?.open);
    // Keep only one native dialog in the top layer. The confirmation modal
    // must not overlap the order card or split its backdrop into two planes.
    if (orderWasOpen) orderDialog.close();
    const reopenOrder = () => {
      if (current === generation && orderDialog && !orderDialog.open) {
        orderDialog.hidden = false;
        orderDialog.showModal();
      }
    };
    try {
      if (!await customerConfirm(verified) || current !== generation) { reopenOrder(); return; }
      const data = await request('/refresh/card/confirm', { code, download_token: downloadToken || null, confirmation_token: verified.confirmation_token, accepted: true });
      if (current !== generation) return;
      job = data.job; el('repairConfirmButton').hidden = true; connect();
      reopenOrder();
    } catch (failure) {
      if (current === generation) { error(failure.message + '。可重新核对同一卡密确认结果，不会重复启动正在执行的任务。'); reopenOrder(); }
    }
    finally { if (current === generation) { lock(false); if (job && ['pending', 'running'].includes(job.status)) el('repairChangeCode').disabled = true; } }
  };
  el('repairReconnect').onclick = connect;
  el('repairStopButton').onclick = async () => {
    if (!job || busy) return;
    const button = el('repairStopButton');
    button.disabled = true; button.textContent = '正在停止…';
    try {
      const csrf = decodeURIComponent((document.cookie.split('; ').find(v => v.startsWith('csrf_token=')) || '=').split('=').slice(1).join('='));
      const response = await fetch('/refresh/cancel/' + encodeURIComponent(job.task_uuid), {
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers: { 'X-Repair-Token': job.access_token, 'X-CSRF-Token': csrf },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '停止未完成，请稍后再试');
      el('repairTaskMessage').textContent = '已停止本次修复，可重新核对卡密再次发起';
      el('repairStopButton').hidden = true;
      stop(); el('repairConnection').textContent = '已停止';
    } catch (failure) {
      error(failure.message || '停止未完成');
      button.disabled = false; button.textContent = '停止修复';
    }
  };
  el('repairDownloadLink').addEventListener('click', async event => {
    event.preventDefault();const button=el('repairDownloadLink');
    if(button.dataset.downloading==='true'||!button.getAttribute('href'))return;
    const current=generation;
    button.dataset.downloading='true';button.setAttribute('aria-disabled','true');error();
    try {
      const sent=await downloadJsonInPlace(button.getAttribute('href'),{trigger:button,onState(state){if(current===generation&&state==='downloading')el('repairTaskMessage').textContent='正在下载更新后的 JSON';}});
      if(sent&&current===generation){button.hidden=true;button.removeAttribute('href');el('repairTaskMessage').textContent='文件已发送，请查看浏览器下载记录';}
    } catch(failure){if(current===generation)error(failure.message || '下载未完成，请核对浏览器下载记录');}
    finally{delete button.dataset.downloading;button.removeAttribute('aria-disabled');}
  });
  function reset() {
    ++generation; stop(); stopElapsed(); verified = job = null; code = downloadToken = ''; error(); lock(false);
    const stopBtn = el('repairStopButton'); if (stopBtn) { stopBtn.hidden = true; stopBtn.disabled = false; stopBtn.textContent = '停止修复'; }
    el('repairCode').value = '';
    el('repairDownloadToken').value = '';
    const orderDialog = el('repairOrder');
    if (orderDialog.open) orderDialog.close();
    orderDialog.hidden = true;
    el('repairCodeForm').hidden = false;
    el('repairOrderDetails').replaceChildren(); el('repairDownloadLink').removeAttribute('href');
    el('repairCode').focus(); resetChallenge();
  }
  el('repairChangeCode').onclick = reset;
  window.addEventListener('pagehide', () => { ++generation; stop(); stopElapsed(); verified = job = null; code = downloadToken = ''; el('repairDownloadToken').value = ''; const orderDialog = el('repairOrder'); if (orderDialog?.open) orderDialog.close(); });
  window.addEventListener('resize', scheduleRepairPosition);
  window.visualViewport?.addEventListener('resize', scheduleRepairPosition);
  window.visualViewport?.addEventListener('scroll', scheduleRepairPosition);
  window.addEventListener('pageshow', event => { if (event.persisted) reset(); });
  icons();
}
