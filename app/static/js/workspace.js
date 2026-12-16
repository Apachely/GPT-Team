(() => {
    'use strict';
    const selectors = '[data-workspace-select]';
    let previousFocus = null;
    let activeRequest = null;
    let allPages = false;

    async function request(url, options = {}) {
        const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store',
            ...options, headers: { Accept: 'application/json', ...options.headers } });
        const data = await response.json();
        if (!response.ok || data.success === false) {
            const detail = data.detail || data.error || '操作失败';
            throw new Error(typeof detail === 'string' ? detail : '填写内容不符合要求，请检查后重试');
        }
        return data;
    }
    function feedback(message, error = false) {
        if (window.AgentUI?.toast) window.AgentUI.toast(message, error ? 'error' : 'success');
        else window.showToast?.(message, error ? 'error' : 'success');
    }
    function syncSelection() {
        const inputs = [...document.querySelectorAll(selectors)].filter(input => !input.disabled);
        const selected = inputs.filter(input => input.checked);
        document.querySelectorAll('[data-workspace-select-all]').forEach(input => {
            input.checked = inputs.length > 0 && selected.length === inputs.length;
            input.indeterminate = selected.length > 0 && selected.length < inputs.length;
        });
        document.querySelectorAll('[data-workspace-bulk]').forEach(bar => {
            const total = Number(bar.dataset.workspaceTotal || 0);
            const count = allPages && bar.dataset.workspaceBulk === 'mailboxes' ? total : selected.length;
            bar.hidden = count === 0;
            bar.querySelector('[data-workspace-selected-count]').textContent = count;
            bar.querySelectorAll('[data-workspace-all-pages]').forEach(btn => {
                btn.classList.toggle('btn-primary', allPages);
                btn.querySelector('[data-workspace-all-count]').textContent = total;
            });
        });
    }
    function closeDrawers() {
        document.querySelectorAll('dialog.workspace-drawer[open]').forEach(drawer => drawer.close());
    }
    function requestClose(drawer) {
        const form = drawer.querySelector('[data-runtime-form]');
        if (form?.dataset.saving === '1') return;
        if (form?.dataset.dirty === '1' && !window.confirm('运行配置尚未保存，确定放弃修改吗？')) return;
        drawer.close();
    }
    function openDrawer(drawer) {
        document.querySelectorAll('dialog[open]').forEach(other => { if (other !== drawer) other.close(); });
        previousFocus = document.activeElement;
        drawer.showModal();
        drawer.querySelector('button, input, select, textarea')?.focus();
    }
    function runtimeStatus(form, text, error = false) {
        const node = form.querySelector('[data-runtime-status]');
        node.textContent = text;
        node.dataset.error = String(error);
    }
    function syncRuntimeModes(form) {
        form.querySelectorAll('[data-proxy-modes]').forEach(group => {
            group.hidden = !group.dataset.proxyModes.split(',').includes(form.elements.proxy_mode.value);
        });
        form.querySelectorAll('[data-sms-fields]').forEach(group => { group.hidden = form.elements.sms_platform.value === 'disabled'; });
    }
    function fillRuntime(form, data) {
        form.dataset.dirty = '0';
        for (const [name, value] of Object.entries(data.config)) {
            const field = form.elements.namedItem(name);
            if (field) field.value = value ?? '';
        }
        form.dataset.revision = data.revision;
        form.querySelectorAll('[data-runtime-secret]').forEach(field => {
            field.value = '';
            field.placeholder = data.configured_secrets.includes(field.name) ? '已保存，留空保持不变' : '未配置';
        });
        form.querySelectorAll('[name^="clear_"]').forEach(field => { field.checked = false; });
        syncRuntimeModes(form);
        runtimeStatus(form, '执行器未接入；配置仅保存为新任务默认值。');
    }
    async function loadRuntime(form) {
        activeRequest?.abort();
        activeRequest = new AbortController();
        form.querySelector('button[type="submit"]').disabled = true;
        runtimeStatus(form, '正在读取配置…');
        try {
            const data = await request('/admin/json-assets/runtime-config', { signal: activeRequest.signal });
            fillRuntime(form, data);
            form.querySelector('button[type="submit"]').disabled = false;
        } catch (error) {
            if (error.name !== 'AbortError') runtimeStatus(form, error.message, true);
        }
    }
    function boot() {
        syncSelection();
        document.querySelectorAll('form[data-product-fields]').forEach(form => {
            const update = () => form.querySelectorAll('[data-delivery-field]').forEach(group => {
                group.hidden = group.dataset.deliveryField !== form.elements.delivery_mode.value;
            });
            update();
            if (!form.dataset.modeBound) {
                form.elements.delivery_mode.addEventListener('change', update);
                form.dataset.modeBound = '1';
            }
        });
        document.querySelectorAll('[data-runtime-form]').forEach(form => {
            if (form.dataset.bound) return;
            form.dataset.bound = '1';
            form.addEventListener('invalid', event => {
                const panel = event.target.closest('[data-runtime-panel]');
                if (panel?.hidden) form.querySelector(`[data-runtime-tab="${panel.dataset.runtimePanel}"]`)?.click();
            }, true);
            form.addEventListener('input', () => { form.dataset.dirty = '1'; });
            form.addEventListener('change', () => { form.dataset.dirty = '1'; syncRuntimeModes(form); });
            form.addEventListener('submit', async event => {
                event.preventDefault();
                if (form.dataset.saving === '1') return;
                form.dataset.saving = '1';
                const button = form.querySelector('button[type="submit"]');
                button.disabled = true;
                try {
                    const values = Object.fromEntries(new FormData(form));
                    values.revision = form.dataset.revision;
                    const data = await request('/admin/json-assets/runtime-config', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(values),
                    });
                    fillRuntime(form, data);
                    runtimeStatus(form, '已保存。现有任务的配置快照保持不变。');
                } catch (error) { runtimeStatus(form, error.message, true); }
                finally { form.dataset.saving = '0'; button.disabled = false; }
            });
            if (!form.closest('dialog')) loadRuntime(form);
        });
        document.querySelectorAll('dialog.workspace-drawer').forEach(drawer => {
            if (drawer.dataset.bound) return;
            drawer.dataset.bound = '1';
            drawer.addEventListener('close', () => {
                activeRequest?.abort();
                if (previousFocus?.isConnected) previousFocus.focus({ preventScroll: true });
            });
            drawer.addEventListener('cancel', event => { event.preventDefault(); requestClose(drawer); });
            drawer.addEventListener('click', event => { if (event.target === drawer && event.clientX < drawer.getBoundingClientRect().left) requestClose(drawer); });
        });
        window.lucide?.createIcons();
    }
    document.addEventListener('change', event => {
        if (event.target.matches('[data-workspace-select-all]')) {
            document.querySelectorAll(selectors).forEach(input => { if (!input.disabled) input.checked = event.target.checked; });
        }
        if (event.target.matches(`${selectors}, [data-workspace-select-all]`)) syncSelection();
    });
    document.addEventListener('click', async event => {
        const target = event.target.closest('button');
        if (!target) return;
        if (target.matches('[data-workspace-clear]')) {
            allPages = false;
            document.querySelectorAll(selectors).forEach(input => { input.checked = false; });
            syncSelection();
        }
        if (target.matches('[data-workspace-all-pages]')) {
            allPages = !allPages;
            syncSelection();
        }
        if (target.matches('[data-runtime-open]')) {
            const drawer = document.getElementById('runtimeConfigDrawer');
            openDrawer(drawer);
            loadRuntime(drawer.querySelector('form'));
        }
        if (target.matches('[data-workspace-open]')) openDrawer(document.getElementById(target.dataset.workspaceOpen));
        if (target.matches('[data-workspace-close]')) requestClose(target.closest('dialog'));
        if (target.matches('[data-runtime-tab]')) {
            const form = target.closest('form');
            form.querySelectorAll('[data-runtime-tab]').forEach(tab => {
                tab.setAttribute('aria-selected', String(tab === target));
                tab.tabIndex = tab === target ? 0 : -1;
            });
            form.querySelectorAll('[data-runtime-panel]').forEach(panel => { panel.hidden = panel.dataset.runtimePanel !== target.dataset.runtimeTab; });
        }
        if (target.matches('[data-mailbox-edit]')) {
            const item = JSON.parse(target.dataset.mailboxEdit);
            const form = document.getElementById('mailboxEditBody');
            form.action = `/admin/json-assets/mailboxes/${item.id}`;
            form.elements.email.value = item.email;
            form.elements.batch_id.value = item.batch_id;
            form.elements.status.value = '';
            form.elements.verification_url.value = '';
        }
        if (target.matches('[data-workspace-support]')) {
            const ticket = JSON.parse(target.dataset.workspaceSupport);
            const form = document.getElementById('supportEditBody');
            form.action = `/admin/support/${ticket.id}`;
            form.elements.expected_status.value = ticket.status;
            form.elements.expected_updated_at.value = ticket.updated_at;
            form.elements.status.value = ticket.status === 'pending' ? 'reviewing' : ticket.status;
            form.elements.resolution.value = ticket.resolution;
        }
        if (target.matches('[data-agent-support-reply]')) {
            const form = document.getElementById('agentSupportReplyForm');
            form.action = `/agent/support/${Number(target.dataset.agentSupportReply)}/reply`;
            form.elements.reason.value = '';
        }
        if (target.matches('[data-workspace-bulk-action]')) {
            const bar = target.closest('[data-workspace-bulk]');
            const resource = bar.dataset.workspaceBulk;
            const useAll = allPages && resource === 'mailboxes' && bar.dataset.workspaceTotal > 0;
            const ids = [...document.querySelectorAll(`${selectors}:checked`)].map(input => Number(input.value));
            const count = useAll ? Number(bar.dataset.workspaceTotal) : ids.length;
            if (!count) return;
            const action = target.dataset.workspaceBulkAction;
            if (!await window.AgentUI.confirm(action === 'delete' ? `确定删除选中的 ${count} 条记录吗？其中任何一条不可删除时，整批操作会取消。` : `确定更新选中的 ${count} 条邮箱状态吗？`)) return;
            target.disabled = true;
            try {
                const body = useAll
                    ? { scope: 'all', action, query: JSON.parse(bar.dataset.workspaceQuery || '""'), mailbox_status: JSON.parse(bar.dataset.workspaceStatus || '""') }
                    : { ids, action };
                const data = await request(`/admin/json-assets/${resource}/bulk`, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
                });
                feedback(data.message);
                await window.AgentUI.navigate(window.location.href, { replace: true, force: true });
            } catch (error) { feedback(error.message, true); }
            finally { target.disabled = false; }
        }
    });
    document.addEventListener('keydown', event => {
        if (!event.target.matches('[data-runtime-tab]') || !['ArrowLeft', 'ArrowRight'].includes(event.key)) return;
        const tabs = [...event.target.parentElement.querySelectorAll('[data-runtime-tab]')];
        const next = tabs[(tabs.indexOf(event.target) + (event.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length];
        event.preventDefault();
        next.click();
        next.focus();
    });
    document.addEventListener('agentui:navigation-before', () => { activeRequest?.abort(); closeDrawers(); });
    document.addEventListener('agentui:navigation-complete', boot);
    document.addEventListener('workspace:table-updated', syncSelection);
    document.addEventListener('DOMContentLoaded', boot);
})();
