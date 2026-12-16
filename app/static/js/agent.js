/* 客户工作台脚本。所有能力挂在 AgentUI 命名空间，避免污染 main.js 全局函数。 */
(() => {
    'use strict';
    function jsonLogLevelClass(line) {
        if (/ERROR|FATAL|\u274c|失败/.test(line)) return 'is-error';
        if (/WARN|警告|\u26a0/.test(line)) return 'is-warn';
        return 'is-info';
    }



    const AgentUI = window.AgentUI = window.AgentUI || {};
    const state = {
        revealTimers: new WeakMap(),
        confirmResolver: null,
        fastNavigationController: null,
        fastNavigationCache: new Map(),
        fastNavigationPending: new Map(),
        fastNavigationUrl: window.location.href,
        adminRejectButton: null,
        inventoryTimer: null,
        inventoryGeneration: 0,
        lifecycleTimer: null,
        applicationTimer: null,
        jsonLogTimer: null,
        purchasePending: new WeakSet(),
        cdkImportRequests: new WeakMap(),
        cdkRedemptionPending: new WeakSet(),
    };

    const byId = (id) => document.getElementById(id);
    const text = (value, fallback = '') => value === null || value === undefined ? fallback : String(value);
    const isObject = (value) => value && typeof value === 'object';

    function bindOnce(node, eventName, key, handler, options) {
        if (!node) return;
        const marker = `agentBound${key}`;
        if (node.dataset?.[marker] === '1') return;
        node.addEventListener(eventName, handler, options);
        if (node.dataset) node.dataset[marker] = '1';
    }

    function fastNavigationFamily(input) {
        let url;
        try { url = input instanceof URL ? input : new URL(input, window.location.href); } catch (_) { return ''; }
        if (url.origin !== window.location.origin) return '';
        const path = url.pathname.replace(/\/+$/, '') || '/';
        const adminPaths = [
            /^\/admin\/agents(?:\/applications(?:\/\d+)?|\/\d+)?$/,
            /^\/admin\/(?:agent-levels|card-products|agent-pricing|agent-orders|recharge-cards|wallet-ledger)(?:\/.*)?$/,
        ];
        if (adminPaths.some((pattern) => pattern.test(path))) return 'admin-agent';
        if (path === '/admin/json-assets') return 'admin-account';
        if (/^\/agent(?:\/(?:level|orders|products|pricing|recharge|ledger|invites|network|support|cdks)(?:\/.*)?)?$/.test(path)) return 'agent-portal';
        return '';
    }

    function canFastNavigate(input) {
        const currentFamily = fastNavigationFamily(state.fastNavigationUrl);
        return Boolean(currentFamily && currentFamily === fastNavigationFamily(input));
    }

    function setFastNavigationBusy(busy) {
        const root = document.querySelector('[data-fast-nav-root]');
        if (root) {
            root.toggleAttribute('aria-busy', busy);
            root.classList.toggle('is-fast-navigating', busy);
        }
        if (window.AdminMotion) window.AdminMotion.busy(busy);
        else document.documentElement.classList.toggle('agent-fast-nav-busy', busy);
    }

    async function fetchFastPage(url, force = false, signal = undefined) {
        const key = url.href;
        const cached = state.fastNavigationCache.get(key);
        if (!force && cached && Date.now() - cached.createdAt < 15000) return cached.html;
        if (!force && state.fastNavigationPending.has(key)) return state.fastNavigationPending.get(key);
        const pending = (async () => {
            const response = await fetch(key, {
                method: 'GET',
                credentials: 'same-origin',
                cache: 'no-store',
                headers: { 'Accept': 'text/html', 'X-Fast-Navigation': '1' },
                signal,
            });
            if (!response.ok) throw new Error(`页面加载失败（${response.status}）`);
            if (fastNavigationFamily(response.url) !== fastNavigationFamily(url)) {
                const error = new Error('页面需要重新登录或跳转');
                error.fullNavigation = true;
                throw error;
            }
            const html = await response.text();
            if (fastNavigationFamily(url) !== 'admin-account') {
                if (state.fastNavigationCache.size >= 20) state.fastNavigationCache.delete(state.fastNavigationCache.keys().next().value);
                state.fastNavigationCache.set(key, { html, createdAt: Date.now() });
            }
            return html;
        })();
        if (!force) state.fastNavigationPending.set(key, pending);
        try {
            return await pending;
        } finally {
            if (state.fastNavigationPending.get(key) === pending) state.fastNavigationPending.delete(key);
        }
    }

    function syncAdminShell(nextDocument) {
        document.body.dataset.workspaceArea = nextDocument.body.dataset.workspaceArea || '';
        const currentItems = Array.from(document.querySelectorAll('.sidebar-menu > .menu-item'));
        const nextItems = Array.from(nextDocument.querySelectorAll('.sidebar-menu > .menu-item'));
        currentItems.forEach((item, index) => {
            const next = nextItems[index];
            if (next) item.className = next.className;
            const link = item.querySelector('a');
            if (link) {
                if (next?.querySelector('a')?.hasAttribute('aria-current')) link.setAttribute('aria-current', 'page');
                else link.removeAttribute('aria-current');
            }
        });
        const currentContext = document.querySelector('.topbar-context');
        const nextContext = nextDocument.querySelector('.topbar-context');
        if (currentContext && nextContext) currentContext.innerHTML = nextContext.innerHTML;
    }

    function syncAgentShell(nextDocument) {
        const currentSidebar = document.querySelector('.agent-sidebar');
        const nextSidebar = nextDocument.querySelector('.agent-sidebar');
        if (currentSidebar && nextSidebar) currentSidebar.innerHTML = nextSidebar.innerHTML;
        const currentFooter = document.querySelector('.agent-footer');
        const nextFooter = nextDocument.querySelector('.agent-footer');
        if (currentFooter && nextFooter) currentFooter.innerHTML = nextFooter.innerHTML;
        if (nextDocument.body?.dataset?.page !== undefined) document.body.dataset.page = nextDocument.body.dataset.page;
    }

    async function fastNavigate(input, { replace = false, force = false } = {}) {
        const url = input instanceof URL ? input : new URL(input, window.location.href);
        if (!canFastNavigate(url)) {
            window.location.href = url.href;
            return false;
        }
        state.fastNavigationController?.abort();
        if (!force && url.href === state.fastNavigationUrl) {
            state.fastNavigationController = null;
            setFastNavigationBusy(false);
            return true;
        }
        const controller = state.fastNavigationController = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), 15000);
        const scrollY = replace ? window.scrollY : 0;
        setFastNavigationBusy(true);
        try {
            const html = await fetchFastPage(url, force || fastNavigationFamily(url) === 'admin-account', controller.signal);
            if (controller.signal.aborted) throw new DOMException('Navigation aborted', 'AbortError');
            const nextDocument = new DOMParser().parseFromString(html, 'text/html');
            const currentRoot = document.querySelector('[data-fast-nav-root]');
            const nextRoot = nextDocument.querySelector('[data-fast-nav-root]');
            if (!currentRoot || !nextRoot) {
                const error = new Error('目标页面不支持快速切换');
                error.fullNavigation = true;
                throw error;
            }
            document.dispatchEvent(new CustomEvent('agentui:navigation-before', { detail: { url: url.href } }));
            document.querySelectorAll('body > .modal-overlay[data-agent-page-modal="1"]').forEach((modal) => modal.remove());
            document.body.classList.remove('modal-open', 'agent-modal-open', 'json-drawer-open');
            document.querySelector('#adminSidebar')?.classList.remove('open');
            document.querySelector('#sidebarOverlay')?.classList.remove('show');
            if (document.querySelector('body > #agentToastStack')) nextRoot.querySelector('#agentToastStack')?.remove();
            currentRoot.innerHTML = nextRoot.innerHTML;
            document.title = nextDocument.title || document.title;
            if (fastNavigationFamily(url).startsWith('admin-')) syncAdminShell(nextDocument);
            else syncAgentShell(nextDocument);
            if (replace) window.history.replaceState({ fastNavigation: true }, '', url.href);
            else window.history.pushState({ fastNavigation: true }, '', url.href);
            state.fastNavigationUrl = url.href;
            window.scrollTo({ top: scrollY, behavior: 'instant' });
            boot();
            if (window.lucide) window.lucide.createIcons();
            if (!replace) {
                const focus = currentRoot.querySelector('.json-tab.active') || currentRoot;
                if (focus === currentRoot) focus.tabIndex = -1;
                focus.focus({ preventScroll: true });
                window.AdminMotion?.enter(currentRoot);
            }
            document.dispatchEvent(new CustomEvent('agentui:navigation-complete', { detail: { url: url.href } }));
            return true;
        } catch (error) {
            if (state.fastNavigationController !== controller) return false;
            if (error.fullNavigation || replace) window.location.href = url.href;
            else showToast(error?.name === 'AbortError' ? '页面加载超时，请重试' : '页面加载失败，请重试', 'error');
            return false;
        } finally {
            window.clearTimeout(timeout);
            if (state.fastNavigationController === controller) {
                state.fastNavigationController = null;
                setFastNavigationBusy(false);
            }
        }
    }

    function navigateOrAssign(input) {
        const url = new URL(input, window.location.href);
        if (canFastNavigate(url)) fastNavigate(url);
        else window.location.href = url.href;
    }

    function refreshCurrentView(delay = 0) {
        const sourceUrl = window.location.href;
        window.setTimeout(() => {
            if (window.location.href !== sourceUrl || state.fastNavigationController) return;
            if (canFastNavigate(window.location.href)) fastNavigate(window.location.href, { replace: true, force: true });
            else window.location.reload();
        }, delay);
    }

    function escapeHtml(value) {
        return text(value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#039;');
    }

    function showToast(message, type = 'info', duration = 3800) {
        const stack = byId('agentToastStack');
        if (!stack) return;
        // Toasts may be triggered immediately before fast navigation. Mount the
        // stack at body level so page-local overflow/stacking contexts cannot
        // clip the feedback or remove it with the replaced main content.
        if (stack.parentElement !== document.body) document.body.appendChild(stack);
        const item = document.createElement('div');
        item.className = `agent-toast ${['success', 'error', 'warning', 'info'].includes(type) ? type : 'info'}`;
        item.setAttribute('role', type === 'error' ? 'alert' : 'status');
        const messageNode = document.createElement('span');
        messageNode.textContent = text(message, '操作完成');
        const close = document.createElement('button');
        close.type = 'button';
        close.setAttribute('aria-label', '关闭提示');
        close.textContent = '×';
        item.append(messageNode, close);
        stack.appendChild(item);
        const remove = () => {
            item.classList.remove('show');
            window.setTimeout(() => item.remove(), 180);
        };
        close.addEventListener('click', remove);
        window.requestAnimationFrame(() => item.classList.add('show'));
        if (duration > 0) window.setTimeout(remove, duration);
        return { close: remove };
    }
    AgentUI.toast = showToast;

    function setLoading(button, loading, label = '处理中…') {
        if (!button) return;
        if (loading) {
            if (button.dataset.agentLoading === '1') return;
            button.dataset.agentLoading = '1';
            button.dataset.agentOriginalHtml = button.innerHTML;
            button.disabled = true;
            button.setAttribute('aria-busy', 'true');
            button.classList.add('is-loading');
            const spinner = document.createElement('span');
            spinner.className = 'ui-action-spinner';
            spinner.setAttribute('aria-hidden', 'true');
            button.replaceChildren(spinner, document.createTextNode(label));
        } else {
            button.disabled = false;
            button.removeAttribute('aria-busy');
            button.classList.remove('is-loading');
            if (button.dataset.agentOriginalHtml !== undefined) button.innerHTML = button.dataset.agentOriginalHtml;
            delete button.dataset.agentOriginalHtml;
            delete button.dataset.agentLoading;
        }
    }
    AgentUI.setLoading = setLoading;

    function formJsonPayload(formData) {
        const payload = Object.fromEntries(formData.entries());
        const turnstileToken = String(payload['cf-turnstile-response'] || '').trim();
        delete payload['cf-turnstile-response'];
        if (turnstileToken) payload.turnstile_token = turnstileToken;
        return payload;
    }

    function turnstileTokenFor(node) {
        const form = node?.closest?.('form') || node;
        return form?.querySelector?.('[name="cf-turnstile-response"]')?.value?.trim() || '';
    }

    function resetTurnstile(node) {
        const widget = node?.closest?.('form')?.querySelector?.('.cf-turnstile');
        if (!widget || !window.turnstile?.reset) return;
        try { window.turnstile.reset(widget); } catch (_) { /* Widget may not be ready yet. */ }
    }

    function publicErrorMessage(value, fallback) {
        let candidate = '';
        if (typeof value === 'string') candidate = value;
        else if (Array.isArray(value)) candidate = value.map((item) => [item?.loc?.slice?.(1)?.join('.'), item?.msg].filter(Boolean).join(': ')).join('; ');
        else if (isObject(value)) candidate = publicErrorMessage(value.message || value.error || value.detail, '');
        candidate = String(candidate || '').trim();
        if (!candidate || candidate.length > 160 || /[\r\n<>]/.test(candidate)) return fallback;
        if (/(?:access[_ -]?token|refresh[_ -]?token|session[_ -]?token|id[_ -]?token|password|secret|authorization|cookie|private-cdk)/i.test(candidate)) return fallback;
        if (/[A-Za-z0-9+/=_-]{24,}/.test(candidate)) return fallback;
        return /(余额不足|库存不足|席位库存不足|卡密|CDK|兑换|邀请码|订单|工单|预约|排队|状态已变化|请先|不能|不可|无效|过期|已退款|已停用|不存在|冲突|权限)/.test(candidate) ? candidate : fallback;
    }

    async function parseResponse(response) {
        const contentType = response.headers.get('content-type') || '';
        const raw = await response.text().catch(() => '');
        let data = {};
        if (raw && contentType.includes('json')) {
            try { data = JSON.parse(raw); } catch (_) { data = {}; }
        }
        if (!response.ok) {
            const detail = isObject(data) ? data.detail : '';
            const error = isObject(data)
                ? (data.error || (isObject(detail) ? (detail.message || detail.error || detail.detail) : detail) || data.message)
                : '';
            const safeMessages = {
                400: '提交内容无效，请检查填写项。',
                401: '登录状态已失效，请重新登录。',
                403: '当前账号没有执行此操作的权限。',
                404: '请求的内容不存在或已被移除。',
                409: '操作发生冲突，请刷新页面后重试。',
                422: '提交内容无效，请检查填写项。',
                429: '操作过于频繁，请稍后再试。',
            };
            const fallback = safeMessages[response.status] || (response.status >= 500 ? '服务暂时不可用，请稍后重试。' : '操作未完成，请稍后重试。');
            const message = publicErrorMessage(error, fallback);
            const failure = new Error(message);
            failure.status = response.status;
            failure.retryAfter = Number(response.headers.get('Retry-After')) || 0;
            throw failure;
        }
        return { data, raw, contentType, response };
    }

    async function request(url, options = {}) {
        const controller = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), Number(options.timeoutMs || 30000));
        const requestOptions = { credentials: 'same-origin', cache: options.cache || 'no-store', ...options, signal: controller.signal };
        delete requestOptions.timeoutMs;
        try {
            const response = await fetch(url, requestOptions);
            const result = await parseResponse(response);
            if ((options.method || 'GET').toUpperCase() !== 'GET') state.fastNavigationCache.clear();
            return result;
        } catch (error) {
            if (error.name === 'AbortError') throw new Error('请求超时，请稍后重试');
            throw error;
        } finally {
            window.clearTimeout(timeout);
        }
    }
    AgentUI.request = request;

    function formatMoneyMinor(minor) {
        const value = Number(minor);
        if (!Number.isFinite(value)) return '0.00 积分';
        return `${(value / 100).toFixed(2)} 积分`;
    }

    function revealAmount(button) {
        const target = button.closest('.agent-sensitive-inline')?.querySelector('[data-amount-minor]')
            || button.parentElement?.querySelector('[data-amount-minor]');
        if (!target) return;
        const isRevealed = target.dataset.revealed === '1';
        if (isRevealed) {
            target.textContent = target.dataset.masked || '积分••••';
            target.dataset.revealed = '0';
            button.textContent = '查看';
            return;
        }
        target.textContent = formatMoneyMinor(target.dataset.amountMinor);
        target.dataset.revealed = '1';
        button.textContent = '隐藏';
        const existingTimer = state.revealTimers.get(target);
        if (existingTimer) window.clearTimeout(existingTimer);
        state.revealTimers.set(target, window.setTimeout(() => {
            if (!document.contains(target)) return;
            target.textContent = target.dataset.masked || '积分••••';
            target.dataset.revealed = '0';
            button.textContent = '查看';
        }, 30000));
    }

    function revealCode(button) {
        const wrapper = button.closest('[data-sensitive-container], .agent-invite-code, .agent-sensitive-inline');
        const target = wrapper?.querySelector('[data-secret], .js-sensitive-code');
        if (!target) return;
        const isRevealed = target.dataset.revealed === '1';
        if (isRevealed) {
            target.textContent = target.dataset.masked || '••••••••••••';
            target.dataset.revealed = '0';
            button.textContent = '查看';
            return;
        }
        target.textContent = target.dataset.secret || '暂无可显示内容';
        target.dataset.revealed = '1';
        button.textContent = '隐藏';
        const existingTimer = state.revealTimers.get(target);
        if (existingTimer) window.clearTimeout(existingTimer);
        state.revealTimers.set(target, window.setTimeout(() => {
            if (!document.contains(target)) return;
            target.textContent = target.dataset.masked || '••••••••••••';
            target.dataset.revealed = '0';
            button.textContent = '查看';
        }, 30000));
    }

    async function writeClipboard(value) {
        if (navigator.clipboard?.writeText && window.isSecureContext) {
            await navigator.clipboard.writeText(value);
            return;
        }
        const fallback = document.createElement('textarea');
        fallback.value = value;
        fallback.setAttribute('readonly', '');
        fallback.style.position = 'fixed';
        fallback.style.opacity = '0';
        document.body.appendChild(fallback);
        fallback.select();
        const copied = document.execCommand('copy');
        fallback.remove();
        if (!copied) throw new Error('clipboard unavailable');
    }

    async function copySensitive(button) {
        const target = button.closest('.agent-invite-code')?.querySelector('[data-secret]');
        if (!target?.dataset.secret) {
            showToast('请先点击“查看”加载邀请码', 'warning');
            return;
        }
        try {
            await writeClipboard(target.dataset.secret);
            showToast('邀请码已复制，请注意保管', 'success');
        } catch (_) {
            showToast('复制失败，请手动选择邀请码', 'error');
        }
    }

    async function copyValue(button) {
        const value = button.dataset.copyValue || '';
        if (!value) {
            showToast('暂无可复制内容', 'warning');
            return;
        }
        try {
            await writeClipboard(value);
            showToast(button.dataset.copySuccess || '内容已复制', 'success');
        } catch (_) {
            showToast('复制失败，请手动选择内容', 'error');
        }
    }

    function togglePassword(button) {
        const target = byId(button.dataset.togglePassword);
        if (!target) return;
        const visible = target.type === 'password';
        target.type = visible ? 'text' : 'password';
        button.textContent = visible ? '隐藏' : '显示';
        button.setAttribute('aria-pressed', String(visible));
    }

    function toggleSensitiveInput(button) {
        const target = byId(button.dataset.toggleSensitiveInput);
        if (!target) return;
        const visible = target.type === 'password';
        target.type = visible ? 'text' : 'password';
        button.textContent = visible ? '隐藏' : '显示';
    }

    function fillError(form, message) {
        let node = form.querySelector('.agent-form-error');
        if (!node && !message) return;
        if (!node) {
            node = document.createElement('p');
            node.className = 'agent-form-error';
            node.style.cssText = 'margin:0;color:#c33b4a;font-size:12px;';
            form.prepend(node);
        }
        node.textContent = message;
        node.hidden = !message;
    }

    // Keep registration failures next to the field that needs attention while
    // retaining the global toast for users who are on a narrow/mobile layout.
    function setRegisterFieldError(form, inputId, message) {
        const input = form?.querySelector?.(`#${inputId}`);
        if (!input) return;
        const field = input.closest('.agent-field') || input.parentElement;
        if (!field) return;
        const errorId = `${inputId}Error`;
        let node = field.querySelector(`#${errorId}`);
        if (!node) {
            node = document.createElement('p');
            node.id = errorId;
            node.className = 'agent-field-error';
            node.setAttribute('role', 'alert');
            field.appendChild(node);
        }
        node.textContent = message || '';
        node.hidden = !message;
        input.setAttribute('aria-invalid', message ? 'true' : 'false');
    }

    function clearRegisterFieldErrors(form) {
        ['agentRegisterInvite', 'agentRegisterEmail', 'agentRegisterCode'].forEach((id) => setRegisterFieldError(form, id, ''));
    }

    function registerErrorTarget(message) {
        const value = String(message || '');
        if (value.includes('邀请码')) return 'agentRegisterInvite';
        if (value.includes('邮箱验证码') || value.includes('验证码')) return 'agentRegisterCode';
        return '';
    }

    function showOneTimeSecret(data) {
        const inviteSecret = data?.invite_code || '';
        const inviteUrl = data?.invite_url || '';
        const generatedCdk = data?.cdk?.plaintext_code || '';
        const generatedCodes = Array.isArray(data?.cdks) ? data.cdks.map((item) => item?.plaintext_code).filter(Boolean).join('\n') : '';
        const secret = inviteSecret || data?.api_key || data?.code || generatedCodes || generatedCdk || (Array.isArray(data?.codes) ? data.codes.map((item) => typeof item === 'string' ? item : item?.code || '').filter(Boolean).join('\n') : '');
        if (!secret) return false;
        const persistedInvite = data?.invite_code_persisted === true && Boolean(inviteSecret || data?.code);
        const persistedCards = data?.codes_persisted === true && Array.isArray(data?.codes);
        const cardList = data?.recharge_card_list === true;
        const persistedSecret = persistedInvite || persistedCards;
        const title = data.cdk_redemption_result ? '商品兑换结果' : generatedCdk ? '平台 CDK 已生成' : cardList ? '充值卡号' : persistedInvite ? '邀请码已创建' : persistedCards ? '充值卡已生成' : inviteSecret ? '邀请码明文' : data.api_key ? 'API Key 明文（仅显示一次）' : data.code ? '邀请码明文' : '充值卡明文（仅显示一次）';
        const eyebrow = data.cdk_redemption_result ? '兑换成功' : persistedSecret ? '已加密保存' : '一次性安全凭证';
        let help = data.cdk_redemption_result ? '请保存以下商品卡密，并按商品说明使用。' : persistedInvite ? '完整邀请码已加密保存，关闭后仍可在邀请码列表中查看和复制。' : persistedCards ? '完整卡号已加密保存，关闭后仍可在充值卡批次中查看和复制。' : '完整明文不会再次从服务器读取。请立即复制并保存到安全位置。';
        if (cardList && Number(data?.unavailable_count || 0) > 0) help += ` ${data.unavailable_count} 张历史卡未保存可恢复明文。`;
        const doneLabel = persistedSecret ? '完成' : '我已安全保存';
        const overlay = document.createElement('div');
        overlay.className = 'modal-overlay agent-secret-overlay show';
        overlay.setAttribute('aria-hidden', 'false');
        overlay.innerHTML = `<div class="modal agent-secret-dialog" role="dialog" aria-modal="true" aria-labelledby="agentSecretTitle"><div class="modal-header"><div><span class="agent-secret-eyebrow">${eyebrow}</span><h3 id="agentSecretTitle"></h3></div><button type="button" class="modal-close" data-secret-close aria-label="关闭">×</button></div><div class="modal-body"><p class="form-help">${help}</p><textarea class="form-control" rows="${Array.isArray(data?.codes) ? 8 : 3}" readonly data-secret-value></textarea>${inviteUrl ? '<label class="form-help" style="display:block;margin-top:12px">邀请链接（打开后直接进入注册）</label><input class="form-control" readonly data-invite-url-value>' : ''}</div><div class="modal-footer"><button type="button" class="btn btn-secondary agent-btn agent-btn-secondary" data-secret-copy>复制明文</button>${inviteUrl ? '<button type="button" class="btn btn-secondary agent-btn agent-btn-secondary" data-invite-url-copy>复制链接</button>' : ''}<button type="button" class="btn btn-primary agent-btn agent-btn-primary" data-secret-close>${doneLabel}</button></div></div>`;
        document.body.appendChild(overlay);
        overlay.querySelector('#agentSecretTitle').textContent = title;
        overlay.querySelector('[data-secret-value]').value = secret;
        if (inviteUrl) overlay.querySelector('[data-invite-url-value]').value = inviteUrl;
        const remove = () => {
            overlay.remove();
            if (data?.reload) refreshCurrentView(80);
        };
        overlay.querySelectorAll('[data-secret-close]').forEach((button) => button.addEventListener('click', remove));
        overlay.addEventListener('click', (event) => { if (event.target === overlay) remove(); });
        overlay.querySelector('[data-secret-copy]')?.addEventListener('click', async () => {
            try {
                await writeClipboard(secret);
                showToast('明文已复制，请及时清理剪贴板', 'success');
            } catch (_) {
                overlay.querySelector('[data-secret-value]')?.select();
                showToast('复制失败，请手动复制', 'warning');
            }
        });
        overlay.querySelector('[data-invite-url-copy]')?.addEventListener('click', async () => {
            try {
                await writeClipboard(inviteUrl);
                showToast('邀请链接已复制', 'success');
            } catch (_) {
                overlay.querySelector('[data-invite-url-value]')?.select();
                showToast('复制失败，请手动复制', 'warning');
            }
        });
        overlay.querySelector('[data-secret-value]')?.focus();
        return true;
    }

    function orderIdempotencyKey(form, formData) {
        const fingerprint = [formData.get('product_id') || '', formData.get('quantity') || ''].join('|');
        if (form.dataset.orderFingerprint !== fingerprint || !form.dataset.orderIdempotencyKey) {
            form.dataset.orderFingerprint = fingerprint;
            form.dataset.orderIdempotencyKey = window.crypto?.randomUUID?.()
                || `agent-order-${Date.now()}-${window.crypto?.getRandomValues ? Array.from(window.crypto.getRandomValues(new Uint32Array(2))).join('') : Math.random().toString(36).slice(2)}`;
        }
        return form.dataset.orderIdempotencyKey;
    }

    function adminIdempotencyKey(form) {
        if (form.hasAttribute('data-cdk-import')) {
            const fingerprint = new URLSearchParams(new FormData(form)).toString();
            const previous = state.cdkImportRequests.get(form);
            if (previous?.fingerprint === fingerprint) return previous.key;
            const key = window.crypto?.randomUUID?.() || `cdk-import-${Date.now()}-${Math.random().toString(36).slice(2)}`;
            state.cdkImportRequests.set(form, { fingerprint, key });
            return key;
        }
        return form.dataset.adminIdempotencyKey
            || (form.dataset.adminIdempotencyKey = window.crypto?.randomUUID?.() || `admin-op-${Date.now()}`);
    }

    function submitButtonFor(form) {
        if (!form) return null;
        const local = form.querySelector('button[type="submit"]');
        if (local) return local;
        const formId = form.id;
        if (!formId) return null;
        return Array.from(document.querySelectorAll('button[type="submit"]'))
            .find((button) => button.form === form || button.getAttribute('form') === formId) || null;
    }

    function openPurchasedOrder(data) {
        const orderId = Number(data.order_id);
        if (data.success === false || !Number.isSafeInteger(orderId) || orderId < 1) return false;
        // Fetch the current order and balance; only the order ID belongs in the URL.
        window.location.assign(`/agent/orders/${orderId}#order-delivery`);
        return true;
    }

    async function handlePurchaseForm(form) {
        const ui = window.AgentPurchaseUI;
        if (state.purchasePending.has(form) || !form.reportValidity()) return;
        state.purchasePending.add(form);
        const formData = new FormData(form);
        let navigating = false;
        try {
            if (!await ui.confirm(form)) return;
            ui.busy(form, true);
            fillError(form, '');
            const result = await request(form.action, {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'Accept': 'application/json', 'Idempotency-Key': orderIdempotencyKey(form, formData)},
                body: JSON.stringify(formJsonPayload(formData)),
            });
            const data = result.data || {};
            if (form.hasAttribute('data-cdk-generate-batch') && Array.isArray(data.cdks)) {
                data.codes = data.cdks.map((item) => item?.plaintext_code).filter(Boolean);
            }
            if (data.success === false) throw new Error(data.message || '采购未完成');
            delete form.dataset.orderIdempotencyKey;
            delete form.dataset.orderFingerprint;
            ui.cooldown(Number(data.cooldown_seconds) || 0);
            const balance = document.querySelector('.agent-balance-link .agent-amount');
            if (balance && Number.isFinite(data.balance_minor)) balance.textContent = formatMoneyMinor(data.balance_minor);
            navigating = openPurchasedOrder(data);
            if (navigating) return;
            if (data.order) ui.deliver(data.order);
            startSeatInventoryUpdates();
        } catch (error) {
            if (error.status === 429) ui.cooldown(error.retryAfter);
            fillError(form, error.message || '采购未完成');
            showToast(error.message || '采购未完成，请在订单中核对结果', 'error');
        } finally {
            if (!navigating) {
                state.purchasePending.delete(form);
                ui.busy(form, false);
            }
        }
    }

    async function handleForm(event) {
        event.preventDefault();
        const form = event.currentTarget;
        const submit = submitButtonFor(form);
        if (submit?.disabled) return;
        if (form.hasAttribute('data-cdk-redeem') && form.querySelector('[data-cdk-batch-input]')) return handleCdkRedemption(form);
        if (form.hasAttribute('data-purchase-confirm') && window.AgentPurchaseUI) return handlePurchaseForm(form);
        if (form.hasAttribute('data-purchase-confirm')) {
            const quantity = form.querySelector('[name="quantity"]')?.value || '1';
            const message = `${form.dataset.productName || '该商品'} × ${quantity} 张`;
            const note = form.dataset.policyRule || [
                form.dataset.seatRule,
                form.dataset.timingRule,
                `有效期：${form.dataset.validDuration || '按商品规则'}`,
                '确认后将立即扣除会员余额并生成卡密。',
            ].filter(Boolean).join('；');
            if (!await confirm(message, note)) return;
        }
        if (form.hasAttribute('data-register-form') && !form.checkValidity()) {
            clearRegisterFieldErrors(form);
            const invalid = form.querySelector(':invalid');
            const fieldId = invalid?.id || '';
            const message = fieldId === 'agentRegisterInvite'
                ? '请先填写邀请码'
                : fieldId === 'agentRegisterCode'
                    ? '请填写邮箱验证码'
                    : fieldId === 'agentRegisterEmail'
                        ? '请填写联系邮箱'
                        : '请填写完整的注册信息';
            if (fieldId) setRegisterFieldError(form, fieldId, message);
            fillError(form, message);
            showToast(message, 'warning');
            invalid?.focus?.();
            return;
        }
        const confirmInput = form.querySelector('[name="password_confirm"], [name="confirm"]');
        if (confirmInput && form.querySelector('[name="password"]')?.value !== confirmInput.value) {
            fillError(form, '两次输入的密码不一致');
            showToast('请确认密码后再提交', 'error');
            return;
        }
        fillError(form, '');
        clearRegisterFieldErrors(form);
        setLoading(submit, true, '提交中…');
        let navigating = false;
        const method = (form.getAttribute('method') || 'POST').toUpperCase();
        const url = form.getAttribute('action') || window.location.href;
        const isMultipart = form.enctype === 'multipart/form-data';
        const formData = new FormData(form);
        const isJson = form.hasAttribute('data-json');
        const body = isMultipart ? formData : (isJson ? JSON.stringify(formJsonPayload(formData)) : new URLSearchParams(formData));
        const headers = isMultipart ? {} : (isJson ? { 'Content-Type': 'application/json', 'Accept': 'application/json' } : { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8', 'Accept': 'application/json' });
        const isOrder = method === 'POST' && new URL(url, window.location.href).pathname === '/agent/orders';
        if (isOrder) headers['Idempotency-Key'] = orderIdempotencyKey(form, formData);
        if (form.hasAttribute('data-auto-idempotency')) {
            headers['Idempotency-Key'] = adminIdempotencyKey(form);
        }
        try {
            const result = await request(url, { method, body, headers });
            const data = result.data || {};
            if (isOrder && data.success === false) throw new Error(data.message || '采购未完成');
            const isCdkRedemption = form.hasAttribute('data-cdk-redeem');
            const cdkView = isCdkRedemption ? cdkDeliveryView(data) : null;
            if (isCdkRedemption) {
                data.cdk_redemption_result = true;
                const codeInput = form.querySelector('[name="code"]');
                if (codeInput && (!cdkView.product || cdkView.delivered)) codeInput.value = '';
                data.reload = false;
            }
            const message = cdkView ? (cdkView.product ? cdkView.label : cdkBalanceMessage(data)) : data.message || '操作成功';
            showToast(message, 'success');
            if (isOrder) {
                delete form.dataset.orderIdempotencyKey;
                delete form.dataset.orderFingerprint;
                navigating = openPurchasedOrder(data);
                if (navigating) return;
            }
            if (form.hasAttribute('data-auto-idempotency')) delete form.dataset.adminIdempotencyKey;
            const secretShown = isCdkRedemption ? showCdkDelivery(data, false) : showOneTimeSecret(data);
            if (form.hasAttribute('data-cdk-generate-batch')) form.closest('dialog')?.close();
            if (isCdkRedemption) document.querySelectorAll('[data-cdk-redemptions]').forEach((host) => loadCdkRedemptions(host));
            if (form.dataset.authReady) {
                const ready = document.querySelector(form.dataset.authReady);
                const copyTarget = form.dataset.copyEmail ? byId(form.dataset.copyEmail) : null;
                const sourceEmail = form.querySelector('[name="email"]')?.value?.trim() || '';
                if (copyTarget) copyTarget.value = sourceEmail;
                if (ready) {
                    ready.hidden = false;
                    ready.classList.add('is-visible');
                    ready.querySelector('button, a')?.focus?.({ preventScroll: true });
                }
                return;
            }
            const redirect = data.redirect || form.dataset.successUrl;
            if (!secretShown && redirect) window.setTimeout(() => navigateOrAssign(redirect), 550);
            else if (!secretShown && data.reload) refreshCurrentView(550);
        } catch (error) {
            const message = error.message || '提交失败，请稍后重试';
            const target = registerErrorTarget(message);
            if (target) setRegisterFieldError(form, target, message);
            fillError(form, message);
            showToast(message, 'error');
        } finally {
            if (!navigating) setLoading(submit, false);
        }
    }

    async function sendVerificationCode(button) {
        const cooldown = window.VerificationCooldown.attach(button, button.dataset.verificationScope);
        if (button.disabled || cooldown.remaining() > 0) return;
        const inviteField = button.dataset.inviteField || '';
        const invite = inviteField ? (byId(inviteField)?.value?.trim() || '') : '';
        const email = byId(button.dataset.emailField)?.value?.trim() || '';
        const inviteContextField = button.dataset.inviteContextField || '';
        const inviteContext = inviteContextField ? (byId(inviteContextField)?.value?.trim() || '') : '';
        if (inviteField && !invite) {
            showToast('请先填写邀请码', 'warning');
            setRegisterFieldError(button.closest('form'), inviteField, '请先填写邀请码');
            byId(inviteField)?.focus?.();
            return;
        }
        if (!email) {
            showToast('请先填写联系邮箱', 'warning');
            setRegisterFieldError(button.closest('form'), button.dataset.emailField, '请先填写联系邮箱');
            byId(button.dataset.emailField)?.focus?.();
            return;
        }
        const turnstileToken = turnstileTokenFor(button);
        if (button.closest('form')?.querySelector('.cf-turnstile') && !turnstileToken) {
            showToast('请先完成人机验证', 'warning');
            return;
        }
        setLoading(button, true, '发送中…');
        try {
            const payload = { email };
            if (inviteField) payload.invite_code = invite;
            if (inviteContext) payload.invite_context = inviteContext;
            if (turnstileToken) payload.turnstile_token = turnstileToken;
            const result = await request(button.dataset.url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
                body: JSON.stringify(payload),
            });
            if (result.data?.success !== true) throw new Error(result.data?.message || '验证码发送失败');
            cooldown.start();
            showToast(result.data?.message || '验证码已发送', 'success');
        } catch (error) {
            if (error.status === 429) cooldown.start(error.retryAfter);
            const message = error.message || '验证码发送失败';
            const target = registerErrorTarget(message);
            if (target) setRegisterFieldError(button.closest('form'), target, message);
            showToast(message, 'error');
        } finally {
            setLoading(button, false);
            cooldown.refresh();
            resetTurnstile(button);
        }
    }

    function closeConfirm(result) {
        const modal = byId('agentConfirmModal');
        if (modal) {
            modal.classList.remove('show');
            modal.setAttribute('aria-hidden', 'true');
        }
        document.body.classList.remove('agent-modal-open');
        const resolver = state.confirmResolver;
        state.confirmResolver = null;
        if (resolver) resolver(result);
    }

    function confirm(message, note = '') {
        const modal = byId('agentConfirmModal');
        if (!modal) return Promise.resolve(window.confirm(message));
        byId('agentConfirmMessage').textContent = text(message, '确定继续吗？');
        const noteNode = byId('agentConfirmNote');
        noteNode.textContent = note;
        noteNode.hidden = !note;
        modal.classList.add('show');
        modal.setAttribute('aria-hidden', 'false');
        document.body.classList.add('agent-modal-open');
        byId('agentConfirmOk')?.focus();
        return new Promise((resolve) => { state.confirmResolver = resolve; });
    }
    AgentUI.confirm = confirm;

    function startSeatInventoryUpdates() {
        if (state.inventoryTimer) window.clearInterval(state.inventoryTimer);
        state.inventoryTimer = null;
        const generation = ++state.inventoryGeneration;
        let refreshing = false;
        let stopped = false;
        if (!document.querySelector('[data-seat-pool], [data-product-seat-type]')) return;
        const refresh = async () => {
            if (stopped || refreshing || document.hidden || generation !== state.inventoryGeneration) return;
            refreshing = true;
            try {
                const result = await request('/agent/seat-inventory', { method: 'GET', timeoutMs: 10000 });
                if (generation !== state.inventoryGeneration) return;
                const summary = result.data?.summary || {};
                document.querySelectorAll('[data-seat-pool]').forEach((node) => {
                    // 会员端所有商品都展示扣除当前成员和卡密锁定后的可分配席位。
                    const bucket = summary[node.dataset.seatPool] || {};
                    const sellable = Number(bucket.sellable || 0);
                    node.textContent = String(sellable);
                });
                document.querySelectorAll('[data-product-seat-type]').forEach((node) => {
                    const card = node.closest('[data-product-id]');
                    const productStock = result.data?.products?.[card?.dataset.productId];
                    const bucket = productStock || summary[node.dataset.productSeatType] || {};
                    const available = Math.max(0, Math.floor(Number(bucket.sellable) || 0));
                    const gated = card?.dataset.deliveryMode === 'json' || card?.dataset.allocationMode === 'order' || card?.dataset.inventoryGatesPurchase !== 'false';
                    const supported = card?.dataset.purchaseSupported !== 'false';
                    const limited = productStock?.mode === 'manual';
                    const purchaseLimit = supported ? Number.isFinite(productStock?.purchase_limit)
                        ? Math.max(0, productStock.purchase_limit)
                        : gated || limited ? Math.min(1000, available) : 1000 : 0;
                    const inventoryLabel = limited ? '可售库存' : card?.dataset.deliveryMode === 'json' ? '可交付账号' : gated ? '可锁定席位' : '当前可兑换席位';
                    const unit = limited ? '件' : card?.dataset.deliveryMode === 'json' ? '个账号' : '席';
                    node.textContent = `${available} ${unit}`;
                    const label = card?.querySelector('[data-product-seat-label]');
                    if (label) label.textContent = gated || limited ? `单次可开 ${purchaseLimit} 张` : '单次最多开 1000 张';
                    const stockValue = card?.querySelector('[data-product-stock-value]');
                    if (stockValue) stockValue.textContent = `${inventoryLabel} ${available} ${unit}`;
                    const quantity = card?.querySelector('[data-product-quantity]');
                    if (quantity) {
                        const maximum = Math.max(purchaseLimit, 1);
                        quantity.max = String(maximum);
                        if (Number(quantity.value || 1) > maximum) quantity.value = String(maximum);
                    }
                    const submit = card?.querySelector('button[type="submit"]');
                    if (submit) {
                        if (window.AgentPurchaseUI) submit.dataset.uiStockEmpty = String(purchaseLimit <= 0);
                        else {
                            submit.disabled = purchaseLimit <= 0;
                            submit.textContent = purchaseLimit <= 0 ? '暂不可采购' : '采购并开卡';
                        }
                    }
                });
                window.AgentPurchaseUI?.cooldown(Number(result.data?.cooldown_seconds) || 0);
                window.AgentPurchaseUI?.refresh();
                document.querySelectorAll('[data-seat-next-release]').forEach((node) => {
                    const value = String(result.data?.next_release_at || '').trim();
                    node.dataset.releaseAt = value;
                    if (!value) {
                        node.textContent = '暂无排期';
                        return;
                    }
                    const parsed = new Date(value);
                    node.textContent = Number.isNaN(parsed.getTime())
                        ? value
                        : parsed.toLocaleString('zh-CN', { hour12: false });
                });
            } catch (error) {
                if (generation !== state.inventoryGeneration) return;
                if (error.status === 401 || error.status === 403) {
                    stopped = true;
                    window.clearInterval(state.inventoryTimer);
                    state.inventoryTimer = null;
                    document.querySelectorAll('[data-product-seat-label]').forEach((node) => { node.textContent = '库存更新已暂停'; });
                    const root = document.querySelector('[data-fast-nav-root]') || byId('mainContent');
                    if (root && !byId('agentInventoryAuthNotice')) {
                        const notice = document.createElement('p');
                        notice.id = 'agentInventoryAuthNotice';
                        notice.className = 'agent-security-note';
                        notice.setAttribute('role', 'status');
                        notice.textContent = error.status === 401
                            ? '登录已失效，库存自动更新已暂停。'
                            : '当前账号无法查看库存，自动更新已暂停。';
                        const link = document.createElement('a');
                        link.href = '/agent/login';
                        link.textContent = '重新登录';
                        notice.append(' ', link);
                        root.prepend(notice);
                    }
                }
                // Transient network errors preserve the last value until the next interval.
            } finally {
                refreshing = false;
            }
        };
        document.querySelectorAll('[data-seat-next-release]').forEach((node) => {
            const value = String(node.dataset.releaseAt || '').trim();
            if (!value) return;
            const parsed = new Date(value);
            if (!Number.isNaN(parsed.getTime())) node.textContent = parsed.toLocaleString('zh-CN', { hour12: false });
        });
        void refresh();
        state.inventoryTimer = window.setInterval(refresh, 3000);
    }

    async function handleConfirmAction(button) {
        const accepted = await confirm(button.dataset.message || '确定执行该操作吗？', button.dataset.note || '该操作将提交给服务器处理。');
        if (!accepted) return;
        const url = button.dataset.url;
        if (!url) return;
        setLoading(button, true, '处理中…');
        try {
            const result = await request(url, { method: (button.dataset.method || 'POST').toUpperCase(), headers: { 'Accept': 'application/json' } });
            showToast(result.data?.message || '操作成功', 'success');
            if (result.data?.redirect) navigateOrAssign(result.data.redirect);
            else if (result.data?.reload !== false) refreshCurrentView(550);
        } catch (error) {
            showToast(error.message || '操作失败，请稍后重试', 'error');
        } finally {
            setLoading(button, false);
        }
    }

    async function downloadFile(button) {
        const accepted = await confirm('确定下载交付文件吗？', '文件请求会使用 no-store，下载后请不要在共享设备保留。');
        if (!accepted) return;
        const url = button.dataset.url;
        if (!url) return;
        setLoading(button, true, '准备下载…');
        try {
            const result = await request(url, { method: 'GET', cache: 'no-store', headers: { 'Accept': 'application/octet-stream, text/plain, application/json' } });
            const blob = new Blob([result.raw], { type: result.contentType || 'application/octet-stream' });
            const objectUrl = URL.createObjectURL(blob);
            const link = document.createElement('a');
            link.href = objectUrl;
            link.download = button.dataset.filename || 'agent-download.txt';
            link.rel = 'noopener';
            document.body.appendChild(link);
            link.click();
            link.remove();
            window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
            showToast('文件已开始下载，请及时清理本地副本', 'success');
        } catch (error) {
            showToast(error.message || '下载失败，请稍后重试', 'error');
        } finally {
            setLoading(button, false);
        }
    }

    async function refreshPage(button) {
        const url = button.dataset.url || window.location.href;
        setLoading(button, true, '刷新中…');
        try {
            await request(url, { method: 'GET', cache: 'no-store', headers: { 'Accept': 'text/html, application/json' } });
            refreshCurrentView();
        } catch (error) {
            showToast(error.message || '刷新失败，请稍后重试', 'error');
            setLoading(button, false);
        }
    }

    function setupSidebar() {
        document.querySelectorAll('[data-agent-sidebar-open]').forEach((button) => bindOnce(button, 'click', 'SidebarOpen', () => document.body.classList.add('agent-sidebar-open')));
        document.querySelectorAll('[data-agent-sidebar-close]').forEach((button) => bindOnce(button, 'click', 'SidebarClose', () => document.body.classList.remove('agent-sidebar-open')));
        if (!state.sidebarKeyBound) {
            window.addEventListener('keydown', (event) => { if (event.key === 'Escape') document.body.classList.remove('agent-sidebar-open'); });
            state.sidebarKeyBound = true;
        }
    }

    async function logout(button) {
            const accepted = await confirm('确定退出客户工作台吗？');
        if (!accepted) return;
        const url = button.dataset.url || '/agent/auth/logout';
        setLoading(button, true, '退出中…');
        try {
            const result = await request(url, { method: 'POST', headers: { 'Accept': 'application/json' } });
            window.location.href = result.data?.redirect || '/agent/login';
        } catch (error) {
            showToast(error.message || '退出失败，请稍后重试', 'error');
            setLoading(button, false);
        }
    }

    function setupNetworkFilter() {
        const select = document.querySelector('[data-agent-network-filter]');
        if (!select) return;
        bindOnce(select, 'change', 'NetworkFilter', () => {
            const value = select.value;
            document.querySelectorAll('.agent-network-node[data-level]').forEach((node) => { node.hidden = Boolean(value && node.dataset.level !== value); });
        });
    }

    function setupConfirmModal() {
        document.querySelectorAll('[data-agent-confirm-cancel]').forEach((button) => bindOnce(button, 'click', 'ConfirmCancel', () => closeConfirm(false)));
        bindOnce(byId('agentConfirmOk'), 'click', 'ConfirmOk', () => closeConfirm(true));
        bindOnce(byId('agentConfirmModal'), 'click', 'ConfirmBackdrop', (event) => { if (event.target.id === 'agentConfirmModal') closeConfirm(false); });
    }

    function adminModalFromTarget(target) {
        if (!target) return null;
        const selector = target.dataset.adminOpenForm;
        if (!selector) return null;
        return document.querySelector(selector);
    }

    function showAdminModal(modal) {
        if (!modal) return;
        // Settings panels create their own paint/animation context. Keep every
        // floating layer directly under body so it always sits above the page.
        if (modal.closest('[data-fast-nav-root]')) modal.dataset.agentPageModal = '1';
        if (modal.parentElement !== document.body) document.body.appendChild(modal);
        modal.classList.add('show');
        modal.setAttribute('aria-hidden', 'false');
        document.body.classList.add('modal-open');
        modal.querySelector('[role="dialog"], .modal')?.focus?.({ preventScroll: true });
    }

    function hideAdminModal(modal) {
        if (!modal) return;
        modal.classList.remove('show');
        modal.setAttribute('aria-hidden', 'true');
        if (!document.querySelector('.modal-overlay.show')) document.body.classList.remove('modal-open');
    }

    async function handleAdminForm(event) {
        event.preventDefault();
        const form = event.currentTarget;
        const submit = submitButtonFor(form);
        if (submit?.disabled) return;
        if (typeof form.checkValidity === 'function' && !form.checkValidity()) {
            const invalid = form.querySelector(':invalid');
            invalid?.focus?.({ preventScroll: false });
            fillError(form, '请先填写完整的必填项');
            showToast('请先填写完整的必填项', 'warning');
            return;
        }
        setLoading(submit, true, form.hasAttribute('data-json-job-action') ? '' : '保存中…');
        const body = form.enctype === 'multipart/form-data' ? new FormData(form) : new URLSearchParams(new FormData(form));
        const headers = form.enctype === 'multipart/form-data' ? { 'Accept': 'application/json' } : { 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8' };
        if (form.hasAttribute('data-auto-idempotency')) {
            headers['Idempotency-Key'] = adminIdempotencyKey(form);
        }
        try {
            const result = await request(form.action || window.location.href, { method: (form.method || 'POST').toUpperCase(), body, headers });
            showToast(result.data?.message || '保存成功', 'success');
            if (form.hasAttribute('data-auto-idempotency')) delete form.dataset.adminIdempotencyKey;
            const secretShown = showOneTimeSecret(result.data || {});
            const modal = form.closest('.modal-overlay');
            if (modal) hideAdminModal(modal);
            if (form.hasAttribute('data-json-job-action')) {
                document.querySelector('[data-json-center]')?.dispatchEvent(new CustomEvent('json:action-complete'));
            } else if (!secretShown && result.data?.redirect) navigateOrAssign(result.data.redirect);
            else if (!secretShown && result.data?.reload !== false) refreshCurrentView(500);
        } catch (error) {
            showToast(error.message || '保存失败，请稍后重试', 'error');
        } finally {
            setLoading(submit, false);
        }
    }

    async function handleAdminReveal(button) {
        const host = button.closest('.agent-admin-sensitive');
        const valueNode = host?.querySelector('code');
        if (!host || !valueNode || !button.dataset.url) return;
        if (host.dataset.revealed === '1') {
            valueNode.textContent = host.dataset.masked || '积分••••';
            host.dataset.revealed = '0';
            button.textContent = '主动查看';
            return;
        }
        setLoading(button, true, '读取中…');
        try {
            const result = await request(button.dataset.url, { method: 'GET', cache: 'no-store', headers: { 'Accept': 'application/json' } });
            const data = result.data?.data || result.data || {};
            const value = data.value || data.secret || (data.amount_minor !== undefined ? formatMoneyMinor(data.amount_minor) : '暂无可显示内容');
            valueNode.textContent = value;
            host.dataset.revealed = '1';
            host.dataset.masked = host.dataset.masked || '积分••••';
            button.textContent = '隐藏';
            showToast('敏感信息已显示 30 秒', 'warning');
            window.setTimeout(() => {
                if (!document.contains(valueNode) || host.dataset.revealed !== '1') return;
                valueNode.textContent = host.dataset.masked || '积分••••';
                host.dataset.revealed = '0';
                button.textContent = '主动查看';
            }, 30000);
        } catch (error) {
            showToast(error.message || '读取失败，请稍后重试', 'error');
        } finally {
            setLoading(button, false);
        }
    }

    async function handleAdminCardList(button) {
        if (!button.dataset.url) return;
        setLoading(button, true, '读取中…');
        try {
            const result = await request(button.dataset.url, {
                method: 'GET',
                cache: 'no-store',
                headers: { 'Accept': 'application/json' },
            });
            const data = result.data || {};
            if (!Array.isArray(data.codes) || data.codes.length === 0) {
                showToast(data.message || '该批次没有可恢复的卡号', 'warning');
                return;
            }
            showOneTimeSecret(data);
        } catch (error) {
            showToast(error.message || '读取卡号失败，请稍后重试', 'error');
        } finally {
            setLoading(button, false);
        }
    }

    let adminConfirmResolver = null;
    function closeAdminConfirm(result) {
        const modal = byId('agentAdminConfirmModal');
        if (modal) hideAdminModal(modal);
        if (adminConfirmResolver) adminConfirmResolver(result);
        adminConfirmResolver = null;
    }

    function askAdminConfirm(message) {
        const modal = byId('agentAdminConfirmModal');
        if (!modal) return Promise.resolve(window.confirm(message || '确定继续吗？'));
        const messageNode = byId('agentAdminConfirmMessage');
        if (messageNode) messageNode.textContent = message || '确定继续吗？';
        showAdminModal(modal);
        return new Promise((resolve) => { adminConfirmResolver = resolve; });
    }

    async function handleAdminConfirm(button) {
        const accepted = await askAdminConfirm(button.dataset.message);
        if (!accepted || !button.dataset.url) return;
        setLoading(button, true, '处理中…');
        try {
            const result = await request(button.dataset.url, { method: (button.dataset.method || 'POST').toUpperCase(), headers: { 'Accept': 'application/json' } });
            showToast(result.data?.message || '操作成功', 'success');
            if (result.data?.redirect) navigateOrAssign(result.data.redirect);
            else if (result.data?.reload !== false) refreshCurrentView(500);
        } catch (error) {
            showToast(error.message || '操作失败，请稍后重试', 'error');
        } finally {
            setLoading(button, false);
        }
    }

    function closeAdminReject() {
        hideAdminModal(byId('agentAdminRejectModal'));
        state.adminRejectButton = null;
        const errorNode = byId('agentAdminRejectError');
        if (errorNode) {
            errorNode.hidden = true;
            errorNode.textContent = '';
        }
    }

    function openAdminReject(button) {
        state.adminRejectButton = button;
        const reason = byId('agentAdminRejectReason');
        const title = byId('agentAdminRejectTitle');
        if (title) title.textContent = button.dataset.application ? `拒绝注册 ${button.dataset.application}` : '拒绝注册申请';
        if (reason) reason.value = '';
        showAdminModal(byId('agentAdminRejectModal'));
        window.setTimeout(() => reason?.focus(), 0);
    }

    async function submitAdminReject(button) {
        const source = state.adminRejectButton;
        const reasonNode = byId('agentAdminRejectReason');
        const errorNode = byId('agentAdminRejectError');
        const reason = reasonNode?.value?.trim() || '';
        if (!source?.dataset.url) return;
        if (!reason) {
            if (errorNode) {
                errorNode.textContent = '请填写拒绝原因后再提交。';
                errorNode.hidden = false;
            }
            reasonNode?.focus();
            return;
        }
        if (errorNode) errorNode.hidden = true;
        setLoading(button, true, '提交中…');
        try {
            const result = await request(source.dataset.url, {
                method: 'POST',
                headers: { 'Accept': 'application/json', 'Content-Type': 'application/json' },
                body: JSON.stringify({ reason }),
            });
            showToast(result.data?.message || '注册申请已拒绝', 'success');
            closeAdminReject();
            refreshCurrentView(350);
        } catch (error) {
            if (errorNode) {
                errorNode.textContent = error.message || '拒绝申请失败，请稍后重试';
                errorNode.hidden = false;
            }
            showToast(error.message || '拒绝申请失败，请稍后重试', 'error');
        } finally {
            setLoading(button, false);
        }
    }

    function setupDurationControls() {
        document.querySelectorAll('[data-duration-control]').forEach((control) => {
            const input = control.querySelector('input[name="valid_duration_value"]');
            const unit = control.querySelector('select[name="valid_duration_unit"]');
            if (!input || !unit) return;
            const syncLimit = () => { input.max = unit.value === 'days' ? '365' : '8760'; };
            bindOnce(unit, 'change', 'DurationUnit', syncLimit);
            syncLimit();
        });
        const yuan = byId('rcAmountYuan');
        const minor = byId('rcAmountMinor');
        const expiryMode = byId('rcExpiryMode');
        const expiresGroup = byId('rcExpiresGroup');
        const expiresAt = byId('rcExpiresAt');
        const syncAmount = () => {
            const value = Number.parseFloat(yuan?.value || '');
            if (minor) minor.value = Number.isFinite(value) ? String(Math.round(value * 100)) : '';
        };
        const syncExpiry = () => {
            const scheduled = expiryMode?.value === 'scheduled';
            if (expiresGroup) expiresGroup.hidden = !scheduled;
            if (expiresAt) {
                expiresAt.disabled = !scheduled;
                expiresAt.required = scheduled;
            }
        };
        bindOnce(yuan, 'input', 'RechargeAmount', syncAmount);
        bindOnce(expiryMode, 'change', 'RechargeExpiry', syncExpiry);
        syncAmount();
        syncExpiry();
    }

    function setupFastNavigation() {
        if (state.fastNavigationBound) return;
        document.addEventListener('click', (event) => {
            if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
            const link = event.target.closest('a[href]');
            if (!link || link.target || link.hasAttribute('download') || link.dataset.noFastNav !== undefined) return;
            const url = new URL(link.href, window.location.href);
            if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) return;
            if (!canFastNavigate(url)) {
                state.fastNavigationController?.abort();
                state.fastNavigationController = null;
                setFastNavigationBusy(false);
                return;
            }
            event.preventDefault();
            document.body.classList.remove('agent-sidebar-open');
            fastNavigate(url);
        });
        document.addEventListener('submit', (event) => {
            const form = event.target;
            if (!(form instanceof HTMLFormElement) || form.target || event.defaultPrevented || (form.method || 'get').toLowerCase() !== 'get') return;
            const url = new URL(form.action || window.location.href, window.location.href);
            url.search = '';
            new FormData(form).forEach((value, key) => { if (typeof value === 'string' && value !== '') url.searchParams.set(key, value); });
            if (!canFastNavigate(url)) return;
            event.preventDefault();
            fastNavigate(url);
        });
        document.addEventListener('pointerover', (event) => {
            const link = event.target.closest('a[href]');
            if (!link) return;
            const url = new URL(link.href, window.location.href);
            if (!canFastNavigate(url) || fastNavigationFamily(url) === 'admin-account' || state.fastNavigationCache.has(url.href)) return;
            fetchFastPage(url).catch(() => {});
        }, { passive: true });
        window.addEventListener('popstate', () => {
            if (!fastNavigationFamily(state.fastNavigationUrl)) return;
            if (canFastNavigate(window.location.href)) fastNavigate(window.location.href, { replace: true, force: true });
            else window.location.reload();
        });
        state.fastNavigationBound = true;
    }

    function setupJsonLiveLog() {
        if (state.jsonLogTimer) {
            window.clearInterval(state.jsonLogTimer);
            state.jsonLogTimer = null;
        }
        const root = document.querySelector('[data-json-center]');
        if (!root) return;
        const output = root.querySelector('[data-json-live-log]');
        const table = root.querySelector('[data-json-job-table]');
        const tableStatus = root.querySelector('[data-json-table-sync]');
        const status = root.querySelector('[data-json-live-status]');
        const updated = root.querySelector('[data-json-live-updated]');
        const pause = root.querySelector('[data-json-live-pause]');
        const filter = root.querySelector('[data-json-log-filter]');
        const drawer = root.querySelector('#jsonTaskDrawer');
        let selectedId = new URL(window.location.href).searchParams.get('job') || '';
        if (!/^\d+$/.test(selectedId)) selectedId = '';
        let returnFocus = null;
        let paused = false;
        let refreshing = false;
        let tableRefreshing = false;
        let selectionVersion = 0;
        let logLines = [];
        const markSelection = () => {
            root.querySelectorAll('[data-json-job-row]').forEach((row) => {
                const selected = row.dataset.jsonJobRow === selectedId;
                row.classList.toggle('is-selected', selected);
            });
        };
        const setStatus = (value, label) => {
            if (!status) return;
            status.dataset.state = value;
            status.textContent = label;
        };
        const renderJob = (job) => {
            const snapshot = root.querySelector('[data-json-task-snapshot]');
            if (snapshot) snapshot.hidden = !job;
            if (!job) return;
            root.querySelector('[data-json-terminal-task]').textContent = job.email;
            root.querySelector('[data-json-task-email]').textContent = job.stage_label;
            root.querySelector('[data-json-task-status]').textContent = job.status_label;
            root.querySelector('[data-json-task-attempt]').textContent = `执行 ${job.attempt_count} 次`;
            root.querySelector('[data-json-task-id]').textContent = job.public_job_id;
            const stages = ['queued', 'register', 'verify', 'workspace', 'export', 'persist', 'completed'];
            const current = stages.indexOf(job.stage);
            root.querySelectorAll('[data-json-stage]').forEach((node) => {
                const index = stages.indexOf(node.dataset.jsonStage);
                node.classList.toggle('is-current', index === current);
                node.classList.toggle('is-done', index < current);
                if (index === current) node.setAttribute('aria-current', 'step');
                else node.removeAttribute('aria-current');
            });
            const error = root.querySelector('[data-json-task-error]');
            error.hidden = !job.error;
            error.textContent = [job.error_code, job.error].filter(Boolean).join(' · ');
        };
        const refreshLog = async (force = false) => {
            if (!output || !drawer?.open || refreshing || !selectedId || (!force && (paused || document.hidden)) || !document.contains(root)) return;
            refreshing = true;
            const version = selectionVersion;
            const url = new URL(output.dataset.url, window.location.origin);
            if (selectedId) url.searchParams.set('job_id', selectedId);
            if (filter) new FormData(filter).forEach((value, key) => { if (value) url.searchParams.set(key, value); });
            setStatus('loading', '正在刷新');
            try {
                const result = await request(url.href, { method: 'GET', cache: 'no-store', timeoutMs: 12000 });
                if (!document.contains(root) || !drawer.open || version !== selectionVersion) return;
                if (!result.data?.success || !Array.isArray(result.data.lines)) throw new Error('会话已失效，请重新登录');
                logLines = result.data.lines;
                const content = logLines.length ? logLines.join('\n') : '暂无已记录的操作日志';
                if (output.textContent !== content) {
                    output.textContent = '';
                    const frag = document.createDocumentFragment();
                    for (const line of logLines) {
                        const el = document.createElement('div');
                        el.className = 'json-log-line ' + jsonLogLevelClass(line);
                        el.textContent = line;
                        frag.appendChild(el);
                    }
                    output.appendChild(frag);
                    if (root.querySelector('[data-json-log-follow]')?.checked) output.scrollTop = output.scrollHeight;
                }
                renderJob(result.data.job);
                setStatus(paused ? 'paused' : 'connected', paused ? '刷新已暂停' : '已同步');
                updated.textContent = `${logLines.length} / 200 条 · ${text(result.data.generated_at, '-')}`;
            } catch (error) {
                if (version === selectionVersion && document.contains(root)) {
                    setStatus('error', '刷新失败');
                    updated.textContent = error.message || '保留上次日志，等待重试';
                    if (!logLines.length) output.textContent = '无法读取任务日志';
                }
            } finally {
                refreshing = false;
                if (version !== selectionVersion) refreshLog(true);
            }
        };
        const refreshTable = async (force = false) => {
            if (!table || tableRefreshing || !document.contains(root)) return;
            if (!force && (document.hidden || document.querySelector('dialog[open]') || table.contains(document.activeElement) || document.querySelector('.modal-overlay.show'))) return;
            if (!force && table.querySelector('[data-agent-loading="1"]')) return;
            tableRefreshing = true;
            try {
                const url = new URL('/admin/json-assets/jobs/table', window.location.origin);
                const current = new URL(window.location.href);
                ['q', 'status', 'page'].forEach((key) => { if (current.searchParams.has(key)) url.searchParams.set(key, current.searchParams.get(key)); });
                const result = await request(url.href, { method: 'GET', headers: { Accept: 'text/html' }, timeoutMs: 12000 });
                if (!document.contains(root) || drawer?.open) return;
                const next = new DOMParser().parseFromString(result.raw, 'text/html');
                if (!next.querySelector('.json-job-table')) throw new Error('列表更新失败，请检查登录状态');
                const nextViewport = next.querySelector('[data-json-revision]');
                const currentViewport = table.querySelector('[data-json-revision]');
                if (nextViewport?.dataset.jsonRevision && nextViewport.dataset.jsonRevision === currentViewport?.dataset.jsonRevision) {
                    tableStatus.textContent = '已同步';
                    tableStatus.dataset.state = 'connected';
                    tableStatus.removeAttribute('title');
                    return;
                }
                // Preserve open error details and horizontal position during background updates.
                const expanded = new Set(Array.from(table.querySelectorAll('details[open]')).map((node) => node.closest('[data-json-job-row]')?.dataset.jsonJobRow));
                const selected = new Set(Array.from(table.querySelectorAll('[data-workspace-select]:checked')).map(node => node.value));
                const scrollLeft = table.querySelector('.json-table-wrap')?.scrollLeft || 0;
                const scrollTop = table.querySelector('.json-table-wrap')?.scrollTop || 0;
                table.innerHTML = result.raw;
                table.querySelectorAll('[data-json-job-row]').forEach((row) => {
                    if (expanded.has(row.dataset.jsonJobRow)) row.querySelector('details')?.setAttribute('open', '');
                    const checkbox = row.querySelector('[data-workspace-select]');
                    if (checkbox && !checkbox.disabled) checkbox.checked = selected.has(checkbox.value);
                });
                document.dispatchEvent(new CustomEvent('workspace:table-updated'));
                const viewport = table.querySelector('.json-table-wrap');
                viewport.scrollLeft = scrollLeft;
                viewport.scrollTop = scrollTop;
                const counts = JSON.parse(viewport.dataset.jsonStatusCounts || '{}');
                const statusFilter = root.querySelector('#accountStatus');
                if (statusFilter) Array.from(statusFilter.options).forEach((option) => {
                    option.textContent = option.value ? `${option.dataset.jsonStatusLabel} · ${counts[option.value] || 0}` : `全部状态 · ${viewport.dataset.jsonListTotal}`;
                });
                setupAdminEvents();
                markSelection();
                window.lucide?.createIcons();
                tableStatus.textContent = '已同步';
                tableStatus.dataset.state = 'connected';
                tableStatus.removeAttribute('title');
            } catch (error) {
                tableStatus.textContent = '更新失败';
                tableStatus.dataset.state = 'error';
                tableStatus.title = error.message;
            } finally {
                tableRefreshing = false;
            }
        };
        bindOnce(root.querySelector('[data-json-table-refresh]'), 'click', 'JsonTableRefresh', () => table ? refreshTable(true) : refreshCurrentView());
        if (!output || !drawer) return;
        const openDrawer = (jobId, trigger = null) => {
            document.querySelectorAll('dialog.workspace-drawer[open]').forEach(other => other.close());
            selectedId = jobId;
            returnFocus = trigger;
            selectionVersion += 1;
            logLines = [];
            filter?.reset();
            paused = false;
            pause.setAttribute('aria-pressed', 'false');
            pause.title = pause.ariaLabel = '暂停刷新';
            pause.innerHTML = '<i data-lucide="pause" aria-hidden="true"></i>';
            output.textContent = '正在读取任务日志...';
            root.querySelector('[data-json-terminal-task]').textContent = '';
            updated.textContent = '最近 200 条操作日志';
            renderJob(null);
            if (!drawer.open) drawer.showModal();
            document.body.classList.add('json-drawer-open');
            const url = new URL(window.location.href);
            url.searchParams.set('job', selectedId);
            window.history.replaceState(window.history.state, '', url);
            markSelection();
            window.lucide?.createIcons();
            refreshLog(true);
        };
        bindOnce(root, 'click', 'JsonTaskSelect', (event) => {
            const button = event.target.closest('[data-json-select-job]');
            if (!button || !root.contains(button)) return;
            openDrawer(button.dataset.jsonSelectJob, button);
        });
        bindOnce(root.querySelector('[data-json-drawer-close]'), 'click', 'JsonDrawerClose', () => drawer.close());
        bindOnce(drawer, 'keydown', 'JsonDrawerFocus', (event) => {
            if (event.key !== 'Tab') return;
            const focusable = Array.from(drawer.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), a[href], [tabindex="0"]'))
                .filter((node) => node.getClientRects().length);
            const first = focusable[0];
            const last = focusable[focusable.length - 1];
            if (event.shiftKey && document.activeElement === first) {
                event.preventDefault();
                last?.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault();
                first?.focus();
            }
        });
        bindOnce(drawer, 'click', 'JsonDrawerBackdrop', (event) => {
            if (event.target !== drawer) return;
            const rect = drawer.getBoundingClientRect();
            if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) drawer.close();
        });
        bindOnce(drawer, 'close', 'JsonDrawerClosed', () => {
            if (!document.contains(root)) return;
            const previousId = selectedId;
            selectionVersion += 1;
            selectedId = '';
            logLines = [];
            output.textContent = '';
            document.body.classList.remove('json-drawer-open');
            const url = new URL(window.location.href);
            url.searchParams.delete('job');
            window.history.replaceState(window.history.state, '', url);
            markSelection();
            const target = returnFocus?.isConnected ? returnFocus : root.querySelector(`[data-json-select-job="${previousId}"]`) || root.querySelector('.json-tab.active');
            target?.focus({ preventScroll: true });
            returnFocus = null;
        });
        bindOnce(root, 'json:action-complete', 'JsonActionRefresh', async () => {
            await refreshTable(true);
            await refreshLog(true);
        });
        bindOnce(root.querySelector('[data-json-live-refresh]'), 'click', 'JsonLiveLogRefresh', () => refreshLog(true));
        bindOnce(pause, 'click', 'JsonLogPause', () => {
            paused = !paused;
            pause.setAttribute('aria-pressed', String(paused));
            pause.title = paused ? '恢复刷新' : '暂停刷新';
            pause.setAttribute('aria-label', pause.title);
            pause.innerHTML = `<i data-lucide="${paused ? 'play' : 'pause'}" aria-hidden="true"></i>`;
            window.lucide?.createIcons();
            setStatus(paused ? 'paused' : 'connected', paused ? '刷新已暂停' : '已同步');
            if (!paused) refreshLog(true);
        });
        bindOnce(filter, 'submit', 'JsonLogFilter', (event) => {
            event.preventDefault();
            selectionVersion += 1;
            refreshLog(true);
        });
        bindOnce(root.querySelector('[data-json-log-download]'), 'click', 'JsonLogDownload', () => {
            if (!logLines.length) { showToast('当前没有可下载的日志', 'info'); return; }
            const url = URL.createObjectURL(new Blob([logLines.join('\n')], { type: 'text/plain;charset=utf-8' }));
            const link = document.createElement('a');
            link.href = url;
            link.download = `account-task-${selectedId || 'all'}.log`;
            link.click();
            window.setTimeout(() => URL.revokeObjectURL(url), 1000);
        });
        if (selectedId) openDrawer(selectedId);
        state.jsonLogTimer = window.setInterval(async () => {
            await refreshTable();
            await refreshLog();
        }, 5000);
    }

    function setupAdminEvents() {
        document.querySelectorAll('[data-admin-open-form]').forEach((button) => bindOnce(button, 'click', 'AdminOpen', () => showAdminModal(adminModalFromTarget(button))));
        document.querySelectorAll('[data-admin-close-form]').forEach((button) => bindOnce(button, 'click', 'AdminClose', () => hideAdminModal(button.closest('.modal-overlay'))));
        document.querySelectorAll('[data-admin-form]').forEach((form) => bindOnce(form, 'submit', 'AdminForm', handleAdminForm));
        document.querySelectorAll('[data-admin-reveal]').forEach((button) => bindOnce(button, 'click', 'AdminReveal', () => handleAdminReveal(button)));
        document.querySelectorAll('[data-admin-card-list]').forEach((button) => bindOnce(button, 'click', 'AdminCards', () => handleAdminCardList(button)));
        document.querySelectorAll('[data-admin-confirm]').forEach((button) => bindOnce(button, 'click', 'AdminConfirm', () => handleAdminConfirm(button)));
        document.querySelectorAll('[data-admin-confirm-cancel]').forEach((button) => bindOnce(button, 'click', 'AdminConfirmCancel', () => closeAdminConfirm(false)));
        bindOnce(byId('agentAdminConfirmModal'), 'click', 'AdminConfirmBackdrop', (event) => { if (event.target.id === 'agentAdminConfirmModal') closeAdminConfirm(false); });
        document.querySelectorAll('[data-admin-confirm-ok]').forEach((button) => bindOnce(button, 'click', 'AdminConfirmOk', () => closeAdminConfirm(true)));
        document.querySelectorAll('[data-admin-reject]').forEach((button) => bindOnce(button, 'click', 'AdminRejectOpen', () => openAdminReject(button)));
        document.querySelectorAll('[data-admin-reject-cancel]').forEach((button) => bindOnce(button, 'click', 'AdminRejectCancel', closeAdminReject));
        document.querySelectorAll('[data-admin-reject-ok]').forEach((button) => bindOnce(button, 'click', 'AdminRejectOk', () => submitAdminReject(button)));
        document.querySelectorAll('[data-agent-auto-review]').forEach((input) => bindOnce(input, 'change', 'AutoReview', async () => {
            const control = input.closest('.agent-auto-review-control');
            const status = control?.querySelector('[data-agent-auto-review-status]');
            const enabled = input.checked;
            input.disabled = true;
            control?.classList.add('is-saving');
            control?.setAttribute('aria-busy', 'true');
            if (status) status.textContent = '正在保存…';
            try {
                const { data } = await request(input.dataset.url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ enabled }),
                });
                if (status) status.textContent = data.enabled ? '新申请自动通过' : '新申请进入人工审核';
                showToast(data.message || '自动审核设置已保存', 'success');
            } catch (error) {
                input.checked = !enabled;
                if (status) status.textContent = input.checked ? '新申请自动通过' : '新申请进入人工审核';
                showToast(error.message || '自动审核设置保存失败', 'error');
            } finally {
                input.disabled = false;
                control?.classList.remove('is-saving');
                control?.removeAttribute('aria-busy');
            }
        }));
        bindOnce(byId('agentAdminRejectModal'), 'click', 'AdminRejectBackdrop', (event) => { if (event.target.id === 'agentAdminRejectModal') closeAdminReject(); });
        if (!state.adminEscapeBound) {
            document.addEventListener('keydown', (event) => {
                if (event.key !== 'Escape') return;
                const modal = document.querySelector('.modal-overlay.show');
                if (modal?.id === 'agentAdminRejectModal') closeAdminReject();
                else if (modal) hideAdminModal(modal);
                if (byId('agentAdminConfirmModal')?.classList.contains('show')) closeAdminConfirm(false);
            });
            state.adminEscapeBound = true;
        }
    }

    function formatLifecycleRemaining(milliseconds) {
        const total = Math.max(0, Math.ceil(milliseconds / 1000));
        const days = Math.floor(total / 86400);
        const hours = Math.floor((total % 86400) / 3600);
        const minutes = Math.floor((total % 3600) / 60);
        const seconds = total % 60;
        const clock = [hours, minutes, seconds].map((value) => String(value).padStart(2, '0')).join(':');
        return days > 0 ? `${days} 天 ${clock}` : clock;
    }

    function updateLifecycleCountdowns() {
        document.querySelectorAll('[data-agent-countdown]').forEach((node) => {
            const value = node.querySelector('[data-countdown-value]');
            const label = node.querySelector('span');
            if (!value || !label) return;
            let status = node.dataset.timerStatus || '';
            let targetText = status === 'buffering' ? node.dataset.startAt : node.dataset.releaseAt;
            let target = targetText ? Date.parse(targetText) : Number.NaN;
            if (!Number.isFinite(target)) return;
            let remaining = target - Date.now();
            if (remaining <= 0 && status === 'buffering' && node.dataset.releaseAt) {
                status = 'running';
                node.dataset.timerStatus = status;
                label.textContent = '卡密有效期剩余';
                target = Date.parse(node.dataset.releaseAt);
                remaining = target - Date.now();
            }
            if (remaining > 0) {
                value.textContent = formatLifecycleRemaining(remaining);
                return;
            }
            node.dataset.timerStatus = 'finished';
            label.textContent = '计时状态';
            value.textContent = '计时已结束';
            node.classList.add('is-finished');
            if (node.dataset.refreshQueued !== '1') {
                node.dataset.refreshQueued = '1';
                window.setTimeout(() => refreshCurrentView(), 1200);
            }
        });
    }

    function startLifecycleCountdowns() {
        if (state.lifecycleTimer) {
            window.clearInterval(state.lifecycleTimer);
            state.lifecycleTimer = null;
        }
        if (!document.querySelector('[data-agent-countdown]')) return;
        updateLifecycleCountdowns();
        state.lifecycleTimer = window.setInterval(updateLifecycleCountdowns, 1000);
    }

    function setupPublicAuthFlows() {
        document.querySelectorAll('[data-auth-continue]').forEach((button) => bindOnce(button, 'click', 'AuthContinue', () => {
            const target = document.querySelector(button.dataset.target || '');
            const previous = document.querySelector(button.dataset.hide || '');
            if (previous) previous.hidden = true;
            if (target) {
                target.hidden = false;
                target.classList.add('is-visible');
                target.querySelector('input:not([type="hidden"])')?.focus?.({ preventScroll: true });
            }
            document.querySelectorAll('[data-auth-step]').forEach((step) => {
                step.classList.toggle('is-current', step.dataset.authStep === button.dataset.step);
                if (step.dataset.authStep === '1') step.classList.add('is-complete');
            });
        }));

        if (state.applicationTimer) {
            window.clearInterval(state.applicationTimer);
            state.applicationTimer = null;
        }
        const statusNode = document.querySelector('[data-application-status]');
        if (!statusNode || statusNode.dataset.status !== 'pending') return;
        const refresh = async () => {
            try {
                const result = await request('/agent/auth/application-status', { method: 'GET', cache: 'no-store' });
                const nextStatus = result.data?.application?.status;
                if (nextStatus && nextStatus !== statusNode.dataset.status) refreshCurrentView();
            } catch (_) {
                // The status page remains usable; the next interval retries quietly.
            }
        };
        state.applicationTimer = window.setInterval(refresh, 10000);
    }

    async function handleCdkRedemption(form) {
        if (state.cdkRedemptionPending.has(form) || !form.reportValidity()) return;
        state.cdkRedemptionPending.add(form);
        const submit = submitButtonFor(form);
        const batchInput = form.querySelector('[data-cdk-batch-input]');
        const singleInput = form.querySelector('[name="code"]');
        const batch = !batchInput.disabled;
        const input = batch ? batchInput : singleInput;
        const originalControls = Array.from(form.querySelectorAll('input, textarea, button')).map(node => [node, node.disabled]);
        let cancelled = false;
        const stop = () => { cancelled = true; };
        const unload = event => { event.preventDefault(); event.returnValue = ''; };
        fillError(form, '');
        try {
            const assetVersion = encodeURIComponent(window.__ASSET_VERSION__ || 'dev');
            const { parseCdkInput, redeemCdkBatch } = await import(`/static/js/cdk-redemption.mjs?v=${assetVersion}`);
            const { codes } = parseCdkInput(input.value, batch);
            const remaining = new Set(codes);
            originalControls.forEach(([node]) => { node.disabled = true; });
            setLoading(submit, true, '兑换中…');
            window.addEventListener('beforeunload', unload);
            document.addEventListener('agentui:navigation-before', stop, { once: true });
            const resultsHost = form.querySelector('[data-cdk-batch-results]');
            const progress = form.querySelector('[data-cdk-batch-progress]');
            const rows = form.querySelector('[data-cdk-batch-rows]');
            resultsHost.hidden = false;
            progress.textContent = `正在兑换 0 / ${codes.length}`;
            const channel = form.querySelector('[name="channel_agent_no"]')?.value;
            const outcome = await redeemCdkBatch(codes, async code => {
                const result = await request(form.action, {
                    method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                    body: JSON.stringify({ code, ...(channel ? { channel_agent_no: channel } : {}) }),
                });
                if (!result.contentType.includes('json') || !result.data || !Object.keys(result.data).length) throw new Error('兑换结果待确认');
                return result.data;
            }, (item, results) => {
                if (item.status === 'success') remaining.delete(codes[item.index - 1]);
                input.value = [...remaining].join('\n');
                if (!form.isConnected) return;
                const row = document.createElement('li');
                row.className = 'agent-redemption-result';
                row.dataset.status = item.status;
                const code = document.createElement('span');
                code.textContent = `${item.index}. ${item.maskedCode}`;
                const status = document.createElement('span');
                const view = item.data ? cdkDeliveryView(item.data) : null;
                status.textContent = view ? (view.product ? view.label : cdkBalanceMessage(item.data)) : item.message;
                row.append(code, status);
                if (item.status === 'success') {
                    const detail = document.createElement('button');
                    detail.type = 'button'; detail.className = 'agent-btn agent-btn-secondary agent-btn-sm'; detail.textContent = '查看详情';
                    detail.addEventListener('click', () => showCdkDelivery(item.data));
                    row.append(detail);
                }
                rows.append(row);
                progress.textContent = `已处理 ${results.filter(entry => entry.status !== 'unprocessed').length} / ${codes.length}`;
            }, () => !cancelled && form.isConnected);
            if (!form.isConnected) return;
            input.value = outcome.retryCodes.join('\n');
            const successful = outcome.results.filter(item => item.status === 'success');
            const repeated = successful.filter(item => item.data?.idempotent === true).length;
            const failed = outcome.results.filter(item => ['failed', 'uncertain'].includes(item.status)).length;
            const unprocessed = outcome.results.filter(item => item.status === 'unprocessed').length;
            progress.textContent = `本次兑换 ${successful.length - repeated} 张 · 已兑换 ${repeated} 张（未重复入账） · 失败或待确认 ${failed} 张 · 未处理 ${unprocessed} 张`;
            if (outcome.retryCodes.length) progress.textContent += '。输入框已保留待处理卡密。';
            if (!batch && successful.length) showCdkDelivery(successful[0].data, false);
            document.querySelectorAll('[data-cdk-redemptions]').forEach(host => loadCdkRedemptions(host));
        } catch (error) {
            fillError(form, error.message || '兑换未完成，请稍后重试');
        } finally {
            state.cdkRedemptionPending.delete(form);
            window.removeEventListener('beforeunload', unload);
            document.removeEventListener('agentui:navigation-before', stop);
            setLoading(submit, false);
            originalControls.forEach(([node, disabled]) => { node.disabled = disabled; });
            batchInput.dispatchEvent(new Event('input'));
        }
    }

    function setupCdkRedemption() {
        document.querySelectorAll('[data-cdk-redeem]').forEach(form => {
            const batchInput = form.querySelector('[data-cdk-batch-input]');
            if (!batchInput) return;
            const singleInput = form.querySelector('[name="code"]');
            form.querySelectorAll('[data-cdk-mode]').forEach(button => bindOnce(button, 'click', 'CdkMode', () => {
                if (state.cdkRedemptionPending.has(form)) return;
                const batch = button.dataset.cdkMode === 'batch';
                if (batch && !batchInput.value) { batchInput.value = singleInput.value; singleInput.value = ''; }
                form.querySelector('[data-cdk-single-field]').hidden = batch;
                form.querySelector('[data-cdk-batch-field]').hidden = !batch;
                singleInput.disabled = batch; singleInput.required = !batch;
                batchInput.disabled = !batch; batchInput.required = batch;
                form.querySelectorAll('[data-cdk-mode]').forEach(mode => mode.setAttribute('aria-pressed', String(mode === button)));
                batchInput.dispatchEvent(new Event('input'));
                (batch ? batchInput : singleInput).focus();
            }));
            bindOnce(batchInput, 'input', 'CdkBatchCount', () => {
                const codes = String(batchInput.value).split(/\r?\n/).map(code => code.trim()).filter(Boolean);
                const unique = new Set(codes).size;
                form.querySelector('[data-cdk-batch-count]').textContent = `${unique} 张卡密 · 每批最多 20 张${codes.length > unique ? ` · 已去重 ${codes.length - unique} 张` : ''}`;
            });
        });
    }

    function cdkDeliveryView(item) {
        const product = item.purpose === 'product' || item.redemption_kind === 'product' || Boolean(item.order_id);
        const closed = ['cancelled', 'refunded'].includes(item.order_status) || item.fulfillment_status === 'cancelled';
        const delivered = product && item.fulfillment_status === 'fulfilled' && !closed;
        const codes = delivered && Array.isArray(item.codes) ? item.codes.map((entry) => typeof entry === 'string' ? entry : entry?.code).filter(Boolean) : [];
        const manual = delivered && Array.isArray(item.manual_delivery_items) ? item.manual_delivery_items.map((entry) => typeof entry.payload === 'string' ? entry.payload : JSON.stringify(entry.payload ?? '')).filter(Boolean) : [];
        return { product, delivered, content: [...codes, ...manual], label: !product ? '已入账' : closed ? '已结束' : delivered ? '已交付' : item.fulfillment_status === 'manual_review' ? '待人工处理' : '待交付' };
    }

    function cdkBalanceMessage(item) {
        const total = Number(item.amount_minor ?? item.balance_amount ?? 0);
        const offset = Math.max(0, Number(item.debt_offset_amount ?? 0));
        const credited = Number(item.credited_amount ?? Math.max(0, total - offset));
        if (item.idempotent === true) {
            return `已兑换，本次未新增积分；原入账 ${formatMoneyMinor(credited)}${offset > 0 ? `；原抵扣欠款 ${formatMoneyMinor(offset)}` : ''}`;
        }
        return offset > 0 ? `可用积分入账 ${formatMoneyMinor(credited)}；抵扣欠款 ${formatMoneyMinor(offset)}` : `已入账 ${formatMoneyMinor(credited)}`;
    }

    function showCdkDelivery(item, notify = true) {
        const view = cdkDeliveryView(item);
        if (view.content.length) return showOneTimeSecret({ codes: view.content, cdk_redemption_result: true, reload: false });
        const message = view.product ? `${view.label}。可在 CDK 兑换记录中重新查询交付内容。` : cdkBalanceMessage(item);
        const status = document.querySelector('[data-cdk-redemptions-status]');
        if (status) status.textContent = message;
        if (notify) showToast(message, view.product && !view.delivered ? 'info' : 'success');
        return false;
    }

    function formatCdkRedemptionTime(value) {
        if (!value) return '—';
        let source = String(value).trim().replace(' ', 'T');
        if (!/^\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d(?:\.\d+)?)?)?(?:Z|[+-]\d\d:\d\d)?$/i.test(source)) return '—';
        if (!source.includes('T')) source += 'T00:00:00';
        // Legacy timestamps are Beijing wall time; explicit offsets represent instants.
        if (!/(?:Z|[+-]\d\d:\d\d)$/i.test(source)) source += '+08:00';
        const date = new Date(source);
        if (!Number.isFinite(date.getTime())) return '—';
        return new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(date);
    }

    async function loadCdkRedemptions(host, selectedId = null) {
        if (host.dataset.loading === '1') return;
        host.dataset.loading = '1';
        const refresh = host.querySelector('[data-cdk-redemptions-refresh]');
        setLoading(refresh, true, '读取中…');
        try {
            const page = Math.max(1, Number(host.dataset.page || 1));
            let url = selectedId == null ? `/agent/cdks/redemptions?page=${page}&page_size=50` : `/agent/cdks/redemptions/${encodeURIComponent(selectedId)}`;
            if (host.dataset.channelAgentNo) url += `${url.includes('?') ? '&' : '?'}channel_agent_no=${encodeURIComponent(host.dataset.channelAgentNo)}`;
            const result = await request(url, { method: 'GET', cache: 'no-store', headers: { Accept: 'application/json' } });
            if (!host.isConnected) return;
            if (selectedId != null) {
                if (result.data?.item) showCdkDelivery({ ...result.data.item, idempotent: true });
                else showToast('兑换记录暂不可用，请刷新后重试', 'warning');
                return;
            }
            const items = result.data?.items || [];
            const body = host.querySelector('[data-cdk-redemptions-rows]');
            const empty = host.querySelector('[data-cdk-redemptions-empty]');
            const table = host.querySelector('[data-cdk-redemptions-table]');
            body.replaceChildren();
            items.forEach((item) => {
                const view = cdkDeliveryView(item);
                const row = document.createElement('tr');
                const values = [view.product ? item.product_name || `商品订单 #${item.order_id}` : `账户积分 ${formatMoneyMinor(item.amount_minor ?? item.balance_amount ?? 0)}`, view.label, formatCdkRedemptionTime(item.redeemed_at)];
                values.forEach((value) => { const cell = document.createElement('td'); cell.textContent = value; row.appendChild(cell); });
                const cell = document.createElement('td');
                const button = document.createElement('button');
                button.type = 'button'; button.className = 'agent-btn agent-btn-secondary agent-btn-sm'; button.textContent = view.product ? '查询交付' : '查看凭证';
                button.addEventListener('click', () => loadCdkRedemptions(host, item.id));
                cell.appendChild(button); row.appendChild(cell); body.appendChild(row);
            });
            host.querySelector('[data-cdk-redemptions-status]').textContent = items.length ? '交付状态已更新。' : '记录已同步。';
            empty?.toggleAttribute('hidden', items.length > 0);
            table?.toggleAttribute('hidden', items.length === 0);
            const total = Number(result.data?.total ?? items.length);
            const currentPage = Number(result.data?.page || page);
            const pages = Math.max(1, Math.ceil(total / Number(result.data?.page_size || 50)));
            host.dataset.page = String(currentPage);
            host.dataset.loadedPage = String(currentPage);
            host.querySelector('[data-cdk-redemptions-page]').textContent = `共 ${total} 条 · 第 ${currentPage} / ${pages} 页`;
            host.querySelector('[data-cdk-redemptions-prev]').disabled = currentPage <= 1;
            host.querySelector('[data-cdk-redemptions-next]').disabled = currentPage >= pages;
        } catch (error) {
            host.dataset.page = host.dataset.loadedPage || '1';
            if (host.isConnected) host.querySelector('[data-cdk-redemptions-status]').textContent = error.message || '兑换记录读取失败，请刷新重试。';
        } finally {
            host.dataset.loading = '0';
            setLoading(refresh, false);
        }
    }

    function setupPricingDialogs() {
        document.querySelectorAll('[data-pricing-open]').forEach((button) => bindOnce(button, 'click', 'PricingOpen', () => {
            const dialog = document.getElementById(button.dataset.pricingOpen);
            if (dialog && !dialog.open) dialog.showModal();
            dialog?.querySelector('[data-pricing-mode]')?.dispatchEvent(new Event('change'));
        }));
        document.querySelectorAll('[data-pricing-close]').forEach((button) => bindOnce(button, 'click', 'PricingClose', () => button.closest('dialog')?.close()));
        document.querySelectorAll('[data-pricing-reset]').forEach((button) => bindOnce(button, 'click', 'PricingReset', () => {
            button.closest('dialog')?.close();
            handleConfirmAction(button);
        }));
        document.querySelectorAll('[data-pricing-mode]').forEach((select) => bindOnce(select, 'change', 'PricingMode', () => {
            const form = select.closest('[data-pricing-form]');
            const percent = select.value === 'percent';
            form?.querySelector('[data-pricing-field="fixed"]')?.toggleAttribute('hidden', percent);
            form?.querySelector('[data-pricing-field="percent"]')?.toggleAttribute('hidden', !percent);
            const fixed = form?.querySelector('[name="fixed_price_yuan"]');
            const percentInput = form?.querySelector('[name="markup_percent"]');
            if (fixed) fixed.disabled = percent;
            if (percentInput) percentInput.disabled = !percent;
        }));
        document.querySelectorAll('.agent-pricing-dialog').forEach((dialog) => bindOnce(dialog, 'click', 'PricingBackdrop', (event) => {
            if (event.target !== dialog) return;
            const rect = dialog.getBoundingClientRect();
            if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) dialog.close();
        }));
    }

    function setupCdkDialogs() {
        document.querySelectorAll('[data-cdk-open]').forEach((button) => bindOnce(button, 'click', 'CdkDialogOpen', () => {
            document.getElementById(button.dataset.cdkOpen)?.showModal();
        }));
        document.querySelectorAll('[data-cdk-close]').forEach((button) => bindOnce(button, 'click', 'CdkDialogClose', () => button.closest('dialog')?.close()));
        document.querySelectorAll('.agent-cdk-dialog').forEach((dialog) => bindOnce(dialog, 'click', 'CdkDialogBackdrop', (event) => {
            if (event.target === dialog) dialog.close();
        }));
    }

    function setupEvents() {
        setupCdkRedemption();
        document.querySelectorAll('[data-cdk-redemptions]').forEach((host) => {
            bindOnce(host.querySelector('[data-cdk-redemptions-refresh]'), 'click', 'CdkRedemptions', () => loadCdkRedemptions(host));
            for (const [selector, direction] of [['[data-cdk-redemptions-prev]', -1], ['[data-cdk-redemptions-next]', 1]]) {
                bindOnce(host.querySelector(selector), 'click', 'CdkPage', () => {
                    if (host.dataset.loading === '1') return;
                    host.dataset.page = String(Math.max(1, Number(host.dataset.page || 1) + direction));
                    loadCdkRedemptions(host);
                });
            }
            loadCdkRedemptions(host);
        });
        setupPricingDialogs();
        setupCdkDialogs();
        document.querySelectorAll('[data-cdk-import]').forEach((form) => {
            const kind = form.querySelector('[data-cdk-kind]');
            const codes = form.querySelector('[data-cdk-codes]');
            const updateKind = () => form.querySelectorAll('[data-cdk-fields]').forEach((group) => {
                const active = group.dataset.cdkFields === kind?.value;
                group.hidden = !active;
                group.querySelectorAll('input, select, textarea').forEach((input) => { input.disabled = !active; });
            });
            const updateCount = () => {
                const count = String(codes?.value || '').split(/\r?\n/).filter((code) => code.trim()).length;
                const node = form.querySelector('[data-cdk-count]');
                if (node) node.textContent = `本批 ${count} 张卡密`;
            };
            bindOnce(kind, 'change', 'CdkKind', updateKind);
            bindOnce(codes, 'input', 'CdkCount', updateCount);
            updateKind();
            updateCount();
        });
        document.querySelectorAll('[data-agent-form]').forEach((form) => bindOnce(form, 'submit', 'AgentForm', handleForm));
        document.querySelectorAll('[data-agent-send-code]').forEach((button) => bindOnce(button, 'click', 'SendCode', () => sendVerificationCode(button)));
        document.querySelectorAll('[data-reveal-amount]').forEach((button) => bindOnce(button, 'click', 'RevealAmount', () => revealAmount(button)));
        document.querySelectorAll('[data-reveal-code]').forEach((button) => bindOnce(button, 'click', 'RevealCode', () => revealCode(button)));
        document.querySelectorAll('[data-copy-sensitive]').forEach((button) => bindOnce(button, 'click', 'CopySensitive', () => copySensitive(button)));
        document.querySelectorAll('[data-copy-value]').forEach((button) => bindOnce(button, 'click', 'CopyValue', () => copyValue(button)));
        document.querySelectorAll('[data-toggle-password]').forEach((button) => bindOnce(button, 'click', 'TogglePassword', () => togglePassword(button)));
        document.querySelectorAll('[data-toggle-sensitive-input]').forEach((button) => bindOnce(button, 'click', 'ToggleSensitive', () => toggleSensitiveInput(button)));
        document.querySelectorAll('[data-agent-confirm]').forEach((button) => bindOnce(button, 'click', 'AgentConfirm', () => handleConfirmAction(button)));
        document.querySelectorAll('[data-agent-download]').forEach((button) => bindOnce(button, 'click', 'Download', () => downloadFile(button)));
        document.querySelectorAll('[data-agent-refresh]').forEach((button) => bindOnce(button, 'click', 'Refresh', () => refreshPage(button)));
        document.querySelectorAll('[data-agent-logout]').forEach((button) => bindOnce(button, 'click', 'Logout', () => logout(button)));
        startSeatInventoryUpdates();
        startLifecycleCountdowns();
        setupPublicAuthFlows();
    }

    function boot() {
        if (window.lucide) window.lucide.createIcons();
        setupSidebar();
        setupConfirmModal();
        setupEvents();
        setupNetworkFilter();
        setupAdminEvents();
        setupDurationControls();
        setupFastNavigation();
        setupJsonLiveLog();
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot, { once: true });
    else boot();

    // 仅暴露必要的调试/扩展接口，不定义 showToast、confirmAction、apiCall 等通用名字。
    AgentUI.formatMoneyMinor = formatMoneyMinor;
    AgentUI.escapeHtml = escapeHtml;
    AgentUI.boot = boot;
    AgentUI.navigate = fastNavigate;
    AgentUI.toast = showToast;
    AgentUI.confirm = askAdminConfirm;
})();
