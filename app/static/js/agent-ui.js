/* Presentation controls only. Requests and business forms remain owned by agent.js. */
(() => {
    if (window.AgentWorkbenchUI) {
        window.AgentWorkbenchUI.refresh();
        return;
    }

    let sidebarCollapsed = false;
    try { sidebarCollapsed = localStorage.getItem('agent.sidebar.collapsed') === 'true'; } catch {}

    function syncSidebar() {
        if (!document.getElementById('agentSidebar')) return;
        document.body.classList.toggle('agent-sidebar-collapsed', sidebarCollapsed);
        document.querySelectorAll('[data-ui-sidebar-toggle]').forEach((button) => {
            button.setAttribute('aria-expanded', String(!sidebarCollapsed));
            button.title = button.ariaLabel = sidebarCollapsed ? '展开导航' : '折叠导航';
            button.querySelector('[data-ui-sidebar-collapse]').hidden = sidebarCollapsed;
            button.querySelector('[data-ui-sidebar-expand]').hidden = !sidebarCollapsed;
        });
    }

    function syncTheme() {
        const dark = document.documentElement.classList.contains('agent-theme-dark');
        document.querySelectorAll('[data-agent-theme-toggle]').forEach((button) => {
            button.setAttribute('aria-pressed', String(dark));
            button.title = button.ariaLabel = dark ? '切换浅色模式' : '切换深色模式';
            const icon = button.querySelector('[data-agent-theme-icon]');
            if (icon) icon.setAttribute('data-lucide', dark ? 'sun' : 'moon');
        });
    }

    function setSecret(button, visible) {
        const input = document.getElementById(button.dataset.uiReveal);
        if (!input) return;
        input.type = visible ? 'text' : 'password';
        button.setAttribute('aria-pressed', String(visible));
        const label = button.dataset.uiSecretLabel || button.getAttribute('aria-label').replace(/^显示/, '');
        button.dataset.uiSecretLabel = label;
        button.title = button.ariaLabel = `${visible ? '隐藏' : '显示'}${label}`;
        button.querySelector('[data-ui-eye]').hidden = visible;
        button.querySelector('[data-ui-eye-off]').hidden = !visible;
    }

    function selectTab(tab, focus = false) {
        const root = tab.closest('[data-ui-tabs]');
        root.querySelectorAll('[data-ui-tab]').forEach((item) => {
            const selected = item === tab;
            item.setAttribute('aria-selected', String(selected));
            item.tabIndex = selected ? 0 : -1;
            const panel = document.getElementById(item.dataset.uiTab);
            if (!panel || !root.contains(panel)) return;
            panel.hidden = !selected;
            panel.setAttribute('role', 'tabpanel');
            panel.setAttribute('aria-labelledby', item.id);
            if (!selected) panel.querySelectorAll('[data-ui-reveal]').forEach((button) => setSecret(button, false));
        });
        if (focus) tab.focus();
    }

    function syncQuantity(root) {
        const input = root.querySelector('input[type="number"]');
        if (!input) return;
        const value = input.valueAsNumber;
        const min = input.min === '' ? -Infinity : Number(input.min);
        const max = input.max === '' ? Infinity : Number(input.max);
        root.querySelectorAll('[data-ui-step]').forEach((button) => {
            button.hidden = false;
            const disabled = input.disabled || (Number(button.dataset.uiStep) < 0 ? value <= min : value >= max);
            if (button.disabled !== disabled) button.disabled = disabled;
        });
        root.dataset.uiReady = 'true';
    }

    function syncDirty(form) {
        const dirty = [...form.elements].some((field) => field.name && field.value !== field.defaultValue);
        const state = form.querySelector('[data-ui-dirty]');
        const reset = form.querySelector('[data-ui-reset]');
        if (state) state.hidden = !dirty;
        if (reset) { reset.hidden = false; if (reset.disabled !== !dirty) reset.disabled = !dirty; }
    }

    function refresh() {
        syncSidebar();
        syncTheme();
        document.querySelectorAll('[data-ui-tabs]:not([data-ui-ready])').forEach((root) => {
            const tab = root.querySelector('[data-ui-tab]');
            if (!tab) return;
            root.dataset.uiReady = 'true';
            root.querySelector('[role="tablist"]').hidden = false;
            selectTab(tab);
        });
        document.querySelectorAll('[data-ui-quantity]').forEach(syncQuantity);
        document.querySelectorAll('[data-ui-dirty-form]').forEach(syncDirty);
        document.querySelectorAll('[data-ui-reveal]').forEach((button) => { button.hidden = false; });
        if (document.querySelector('i[data-lucide]')) window.lucide?.createIcons();
    }

    document.addEventListener('click', (event) => {
        if (!(event.target instanceof Element)) return;
        if (event.target.closest('[data-ui-sidebar-toggle]')) {
            sidebarCollapsed = !sidebarCollapsed;
            try { localStorage.setItem('agent.sidebar.collapsed', String(sidebarCollapsed)); } catch {}
            syncSidebar();
        }
        const themeToggle = event.target.closest('[data-agent-theme-toggle]');
        if (themeToggle) {
            const dark = !document.documentElement.classList.contains('agent-theme-dark');
            document.documentElement.classList.toggle('agent-theme-dark', dark);
            try { localStorage.setItem('agent.theme', dark ? 'dark' : 'light'); } catch {}
            syncTheme();
            window.lucide?.createIcons();
        }
        const tab = event.target.closest('[data-ui-tab]');
        if (tab) selectTab(tab);
        const step = event.target.closest('[data-ui-step]');
        if (step && !step.disabled) {
            const input = step.closest('[data-ui-quantity]').querySelector('input');
            if (Number(step.dataset.uiStep) > 0) input.stepUp();
            else input.stepDown();
            input.dispatchEvent(new Event('input', {bubbles: true}));
            input.dispatchEvent(new Event('change', {bubbles: true}));
        }
        const reveal = event.target.closest('[data-ui-reveal]');
        if (reveal) setSecret(reveal, reveal.getAttribute('aria-pressed') !== 'true');
        const reset = event.target.closest('[data-ui-reset]');
        if (reset) reset.closest('form').reset();
    });

    document.addEventListener('keydown', (event) => {
        if (!(event.target instanceof Element)) return;
        const current = event.target.closest('[data-ui-tab]');
        if (!current || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        const tabs = [...current.closest('[data-ui-tabs]').querySelectorAll('[data-ui-tab]')];
        let index = tabs.indexOf(current);
        if (event.key === 'Home') index = 0;
        else if (event.key === 'End') index = tabs.length - 1;
        else index = (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
        event.preventDefault();
        selectTab(tabs[index], true);
    });

    document.addEventListener('input', (event) => {
        if (!(event.target instanceof Element)) return;
        const quantity = event.target.closest('[data-ui-quantity]');
        if (quantity) syncQuantity(quantity);
        const form = event.target.closest('[data-ui-dirty-form]');
        if (form) syncDirty(form);
    });
    document.addEventListener('reset', (event) => {
        if (event.target.matches('[data-ui-dirty-form]')) queueMicrotask(() => syncDirty(event.target));
    });

    window.AgentWorkbenchUI = {refresh};
    const start = () => {
        refresh();
        let scheduled = false;
        // Fast navigation can replace the main element without reloading this script.
        new MutationObserver(() => {
            if (scheduled) return;
            scheduled = true;
            requestAnimationFrame(() => { scheduled = false; refresh(); });
        }).observe(document.body, {childList: true, subtree: true, attributes: true, attributeFilter: ['min', 'max', 'disabled']});
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, {once: true});
    else start();
})();
