function node(tag, text, className) {
  const element = document.createElement(tag);
  element.textContent = text == null ? '' : String(text);
  if (className) element.className = className;
  return element;
}

let confirmationSequence = 0;
let confirmationQueue = Promise.resolve();

function confirmationContainer(options, previous) {
  const requested = typeof options.container === 'string'
    ? document.querySelector(options.container) : options.container;
  const nearest = previous?.closest?.('.redeem-action-column, .split-content-panel');
  const candidates = [requested, nearest, ...document.querySelectorAll('.redeem-action-column, .split-content-panel')];
  return candidates.find(element => element?.isConnected && element.getClientRects().length &&
    element.getBoundingClientRect().width > 40 && element.getBoundingClientRect().height > 40) || null;
}

function openConfirmation(data, options) {
  return new Promise((resolve, reject) => {
    const previous = options.trigger || document.activeElement;
    const container = confirmationContainer(options, previous);
    const dialog = node('dialog', '', 'customer-confirmation');
    const buttonOnly = data.confirmation_mode === 'button';
    const typed = !buttonOnly && typeof data.typed_confirmation === 'string' && data.typed_confirmation.length > 0;
    const compactNotice = typed || buttonOnly;
    if (typed) dialog.classList.add('customer-confirmation--typed');
    if (compactNotice) dialog.classList.add('customer-confirmation--terms');
    const id = 'customerConfirmation' + (++confirmationSequence);
    dialog.id = id;
    dialog.setAttribute('aria-labelledby', id + 'Title');
    dialog.setAttribute('aria-describedby', id + 'Notice');
    dialog.setAttribute('aria-modal', 'true');
    dialog.tabIndex = -1;
    const header = node('header', '', 'confirmation-header');
    header.append(node('p', data.kicker || '核对本次操作', 'confirmation-kicker'));
    const title = node('h2', data.title || '请确认');
    title.id = id + 'Title';
    header.append(title);
    dialog.append(header);
    const subject = node('dl', '', 'confirmation-subject');
    if (options.subjectRows) subject.classList.add('confirmation-subject-expanded');
    for (const [label, value] of (options.subjectRows || [['账号', data.subject?.email || '由系统分配成品账号'], ['商品', data.subject?.product_name || 'Team 套餐']])) {
      subject.append(node('dt', label), node('dd', value));
    }
    if (subject.childElementCount) dialog.append(subject);
    const list = node('ol', '', 'confirmation-notice');
    list.id = id + 'Notice';
    for (const line of data.notice || []) list.append(node('li', line));
    dialog.append(list);
    if (options.downloadFormat) {
      const formats = node('fieldset', '', 'confirmation-download-formats');
      formats.append(node('legend', '文件格式'));
      for (const [value, text] of [['cpa', 'CPA JSON'], ['sub2api', 'Sub2API JSON']]) {
        const choice = node('label', '', 'confirmation-format-choice');
        const radio = document.createElement('input');
        radio.type = 'radio'; radio.name = id + 'Format'; radio.value = value;
        radio.checked = options.downloadFormat === value;
        radio.onchange = () => { if (radio.checked) options.onFormatChange?.(value); };
        choice.append(radio, node('span', text)); formats.append(choice);
      }
      dialog.append(formats);
    }
    const label = node('label', '', typed ? 'confirmation-typed' : 'confirmation-check');
    const acknowledgement = document.createElement('input');
    acknowledgement.type = typed ? 'text' : 'checkbox';
    if (typed) {
      acknowledgement.id = id + 'Acknowledgement';
      acknowledgement.autocomplete = 'off';
      acknowledgement.spellcheck = false;
      acknowledgement.maxLength = data.typed_confirmation.length;
      acknowledgement.setAttribute('autocapitalize', 'off');
      const caption = node('span', '请手动输入：' + data.typed_confirmation);
      label.append(caption, acknowledgement);
    } else label.append(acknowledgement, node('span', '我已核对账号并阅读以上内容'));
    if (!buttonOnly) dialog.append(label);
    const actions = node('div', '', 'confirmation-actions');
    const cancel = node('button', options.cancelLabel || '取消', 'customer-secondary');
    const confirm = node('button', data.confirm_label || '确认', 'customer-primary');
    cancel.type = confirm.type = 'button';
    confirm.disabled = !buttonOnly;
    let composing = false;
    const acknowledged = () => buttonOnly || (typed ? !composing && acknowledgement.value === data.typed_confirmation : acknowledgement.checked);
    const update = () => { confirm.disabled = !acknowledged(); };
    acknowledgement.onchange = update;
    if (typed) {
      acknowledgement.addEventListener('input', update);
      acknowledgement.addEventListener('compositionstart', () => { composing = true; update(); });
      acknowledgement.addEventListener('compositionend', () => { composing = false; update(); });
      for (const name of ['paste', 'drop']) acknowledgement.addEventListener(name, event => event.preventDefault());
      acknowledgement.addEventListener('beforeinput', event => {
        if (['insertFromPaste', 'insertFromDrop', 'insertReplacementText'].includes(event.inputType)) event.preventDefault();
      });
    }
    actions.append(cancel, confirm);
    dialog.append(actions);

    // A per-dialog rule does not depend on ::backdrop inheriting CSS variables.
    // The native modal still provides focus containment and inert background.
    const geometry = document.createElement('style');
    let finished = false;
    let frame = 0;
    let observer;
    const viewport = window.visualViewport;
    function position() {
      frame = 0;
      const width = window.innerWidth;
      const height = window.innerHeight;
      const visible = { left: viewport?.offsetLeft || 0, top: viewport?.offsetTop || 0,
        right: (viewport?.offsetLeft || 0) + (viewport?.width || width),
        bottom: (viewport?.offsetTop || 0) + (viewport?.height || height) };
      const bounds = !(compactNotice && width <= 900) && container?.isConnected && container.getClientRects().length ? container.getBoundingClientRect() : null;
      let area = bounds ? { left: Math.max(visible.left, bounds.left), top: Math.max(visible.top, bounds.top),
        right: Math.min(visible.right, bounds.right), bottom: Math.min(visible.bottom, bounds.bottom) } : visible;
      if (area.right - area.left < 40 || area.bottom - area.top < 40) area = visible;
      const availableWidth = area.right - area.left;
      const availableHeight = area.bottom - area.top;
      dialog.classList.toggle('customer-confirmation--compact', compactNotice && availableHeight < 460);
      const gap = availableWidth < 420 ? 12 : 20;
      dialog.style.left = (area.left + availableWidth / 2) + 'px';
      dialog.style.top = (area.top + availableHeight / 2) + 'px';
      dialog.style.width = Math.min(compactNotice ? 460 : 480, availableWidth - gap * 2) + 'px';
      dialog.style.maxHeight = Math.max(24, availableHeight - gap * 2) + 'px';
      geometry.textContent = '#' + id + '::backdrop { clip-path: inset(' +
        Math.max(0, area.top) + 'px ' + Math.max(0, width - area.right) + 'px ' +
        Math.max(0, height - area.bottom) + 'px ' + Math.max(0, area.left) + 'px); }';
    }
    const schedulePosition = () => { if (!finished && !frame) frame = requestAnimationFrame(position); };
    const finish = (value, error) => {
      if (finished) return;
      finished = true;
      if (frame) cancelAnimationFrame(frame);
      observer?.disconnect();
      window.removeEventListener('resize', schedulePosition);
      window.removeEventListener('scroll', schedulePosition, true);
      window.removeEventListener('pagehide', cancelOnLeave);
      viewport?.removeEventListener('resize', schedulePosition);
      viewport?.removeEventListener('scroll', schedulePosition);
      if (dialog.open) dialog.close();
      dialog.remove();
      geometry.remove();
      if (previous?.isConnected && typeof previous.focus === 'function') previous.focus({ preventScroll: true });
      if (error) reject(error);
      else resolve(value);
    };
    const cancelOnLeave = () => finish(false);
    cancel.onclick = () => finish(false);
    confirm.onclick = () => {
      if (!acknowledged()) return;
      if (typed) options.onAcknowledged?.(acknowledgement.value);
      finish(true);
    };
    dialog.addEventListener('cancel', event => { event.preventDefault(); finish(false); });
    dialog.addEventListener('close', () => finish(false));
    dialog.addEventListener('keydown', event => {
      if (event.key !== 'Tab') return;
      const focusable = [...dialog.querySelectorAll('button:not(:disabled), input:not(:disabled), [tabindex="0"]')]
        .filter(element => element.getClientRects().length && (element.type !== 'radio' || element.checked));
      const first = focusable[0], last = focusable.at(-1);
      if (!first) { event.preventDefault(); dialog.focus(); return; }
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog)) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && (document.activeElement === last || document.activeElement === dialog)) {
        event.preventDefault(); first.focus();
      }
    });
    document.head.append(geometry);
    document.body.append(dialog);
    try {
      position();
      dialog.showModal();
      dialog.focus({ preventScroll: true });
      window.addEventListener('resize', schedulePosition);
      window.addEventListener('scroll', schedulePosition, true);
      window.addEventListener('pagehide', cancelOnLeave);
      viewport?.addEventListener('resize', schedulePosition);
      viewport?.addEventListener('scroll', schedulePosition);
      if (window.ResizeObserver) {
        observer = new ResizeObserver(schedulePosition);
        if (container) observer.observe(container);
      }
    } catch (error) {
      finish(false, error);
    }
  });
}

export function customerConfirm(data, options = {}) {
  // Distinct actions retain their own subject and acknowledgment, with one modal
  // visible at a time. A rejected request cannot poison later confirmations.
  const request = confirmationQueue.then(() => openConfirmation(data, options));
  confirmationQueue = request.catch(() => false);
  return request;
}
window.customerConfirm = customerConfirm;

const pendingDownloads = new Map();
function csrfToken() {
  const raw = document.cookie.split(';').map(value => value.trim()).find(value => value.startsWith('csrf_token='));
  try { return decodeURIComponent(raw ? raw.slice('csrf_token='.length) : ''); }
  catch { return ''; }
}
async function requestFailure(response, fallback) {
  try {
    const body = await response.json();
    const message = body.detail || body.error || body.message;
    if (typeof message === 'string') return new Error(message);
  } catch { /* Non-JSON errors must not display a server HTML page. */ }
  return new Error(fallback + '（HTTP ' + response.status + '）');
}
function downloadFilename(response, data) {
  const disposition = response.headers.get('Content-Disposition') || '';
  const encoded = disposition.match(/filename\*\s*=\s*(?:UTF-8'')?([^;]+)/i);
  const plain = disposition.match(/filename\s*=\s*(?:"([^"]+)"|([^;]+))/i);
  let filename = plain ? plain[1] || plain[2] : '';
  if (encoded) {
    try { filename = decodeURIComponent(encoded[1].trim().replace(/^"|"$/g, '')); } catch { /* Use ASCII fallback. */ }
  }
  return (filename || (data.subject?.action === 'repair_download' ? 'team-account-refreshed.json' : 'team-account.json'))
    .replace(/[\\/\x00-\x1f\x7f]/g, '_').trim().slice(0, 180);
}

/** Resolve true after sending a blob to the browser, false on cancel; throw on errors.
 * onState: preparing → confirming → downloading (after acknowledgment) → completed.
 * A failure never replays a POST. A new click starts with a fresh GET/confirmation.
 */
export function downloadJsonInPlace(url, options = {}) {
  let target;
  try {
    target = new URL(url, window.location.href);
    if (target.origin !== window.location.origin || target.username || target.password || !/^https?:$/.test(target.protocol)) {
      throw new Error('下载地址无效，请重新获取下载入口');
    }
    target.hash = '';
  } catch (error) { return Promise.reject(error); }
  const key = target.href;
  if (pendingDownloads.has(key)) return pendingDownloads.get(key);
  let format = options.format || 'cpa';
  if (!['cpa', 'sub2api'].includes(format)) return Promise.reject(new Error('下载格式不正确'));
  const trigger = options.trigger;
  const oldDisabled = trigger && 'disabled' in trigger ? trigger.disabled : undefined;
  const oldBusy = trigger?.getAttribute('aria-busy');
  const state = value => { try { options.onState?.(value); } catch { /* Caller rendering must not replay a download. */ } };
  if (trigger) {
    trigger.setAttribute('aria-busy', 'true');
    if ('disabled' in trigger) trigger.disabled = true;
  }
  // Schedule work after installing the deduplication entry, including callbacks.
  const request = Promise.resolve().then(async () => {
    try {
      state('preparing');
      const preview = await fetch(key, { method: 'GET', credentials: 'same-origin', cache: 'no-store',
        redirect: 'error', headers: { Accept: 'application/json' } });
      if (!preview.ok) throw await requestFailure(preview, '无法核对下载信息');
      let data;
      try { data = await preview.json(); }
      catch { throw new Error('下载信息未能读取，请重新核对后重试'); }
      if (!data?.confirmation_token || !data.subject || !Array.isArray(data.notice)) {
        throw new Error('下载确认信息不完整，请重新获取下载入口');
      }
      state('confirming');
      if (!await customerConfirm(data, { ...options, downloadFormat: format, onFormatChange: value => { format = value; } })) {
        state('cancelled'); return false;
      }
      state('downloading');
      const response = await fetch(key, { method: 'POST', credentials: 'same-origin', cache: 'no-store',
        redirect: 'error', headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken() },
        body: JSON.stringify({ confirmation_token: data.confirmation_token, accepted: true, format }) });
      if (!response.ok) throw await requestFailure(response, '下载未完成，请核对后重新申请');
      const objectUrl = URL.createObjectURL(await response.blob());
      const link = document.createElement('a');
      link.href = objectUrl;
      link.download = downloadFilename(response, data);
      link.hidden = true;
      try { document.body.append(link); link.click(); }
      finally { link.remove(); setTimeout(() => URL.revokeObjectURL(objectUrl), 30000); }
      state('completed');
      return true;
    } catch (error) {
      state('error');
      throw error;
    } finally {
      pendingDownloads.delete(key);
      if (trigger) {
        if (oldBusy === null) trigger.removeAttribute('aria-busy');
        else trigger.setAttribute('aria-busy', oldBusy);
        if (oldDisabled !== undefined) trigger.disabled = oldDisabled;
        if (trigger.isConnected && typeof trigger.focus === 'function') trigger.focus({ preventScroll: true });
      }
    }
  });
  pendingDownloads.set(key, request);
  return request;
}
window.downloadJsonInPlace = downloadJsonInPlace;

const form=document.getElementById('downloadConfirmForm');
if(form) {
  const data=JSON.parse(document.getElementById('downloadConfirmationData').textContent), checkbox=document.getElementById('downloadAccepted'),button=document.getElementById('downloadConfirmButton'),result=document.getElementById('downloadResult');
  let submitted=false;
  checkbox.onchange=()=>{button.disabled=submitted || !checkbox.checked};
  form.onsubmit=async event=>{
    event.preventDefault();if(submitted || !checkbox.checked) return; submitted=true; button.disabled=true;result.textContent='正在申请下载';
    try {
      const csrf=decodeURIComponent((document.cookie.split('; ').find(v=>v.startsWith('csrf_token=')) || '=').split('=').slice(1).join('='));
      const format=(document.querySelector('input[name="download-format"]:checked')||{value:'cpa'}).value;
      const response=await fetch(location.pathname,{method:'POST',credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},body:JSON.stringify({confirmation_token:data.confirmation_token,accepted:true,format})});
      if(!response.ok) { const error=await response.json();throw new Error(error.detail || '下载未完成') }
      const url=URL.createObjectURL(await response.blob()),a=document.createElement('a');a.href=url;
      const cd=response.headers.get('Content-Disposition')||'',fm=cd.match(/filename="?([^";]+)"?/i);
      a.download=fm?fm[1]:(data.subject.action==='repair_download'?'team-account-refreshed.json':'team-account.json');
      document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);
      result.textContent='文件已发送，请核对浏览器下载记录。';button.textContent='已申请下载';
    } catch(error) { result.textContent=error.message || '连接中断，请核对浏览器下载记录或联系管理员';button.textContent='请刷新核对状态' }
  };
}
