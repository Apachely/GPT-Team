(() => {
    'use strict';
    if (window.AgentAnnouncements) return;
    // HTML stays disabled; the parser also rejects executable URL schemes.
    const markdown = window.markdownit({ html: false, breaks: true, linkify: false }).disable('image');
    const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
    let current = null;
    let pending = false;
    let manuallyPaused = false;

    function destroy(state) {
        if (!state) return;
        state.animation?.cancel();
        state.resize?.disconnect();
        if (state.dialog.open) state.dialog.close();
    }

    function mount() {
        const root = document.querySelector('[data-agent-announcements]');
        if (current?.root === root) return;
        destroy(current);
        current = null;
        if (!root) return;
        const key = `agent-notices-v1:${root.dataset.account}`;
        let dismissed = {};
        try { dismissed = JSON.parse(localStorage.getItem(key) || '{}') || {}; } catch (_) { /* Storage may be disabled. */ }
        if (typeof dismissed !== 'object' || Array.isArray(dismissed)) dismissed = {};
        let seen = {};
        try { seen = JSON.parse(localStorage.getItem(`${key}:seen`) || '{}') || {}; } catch (_) {}
        if (typeof seen !== 'object' || Array.isArray(seen)) seen = {};
        const state = { root, key, dismissed, seen, items: [], index: 0, dialog: root.querySelector('dialog'), cache: new Map(),
            bar: root.querySelector('.agent-notice-bar'), viewport: root.querySelector('[data-notice-viewport]'),
            track: root.querySelector('[data-notice-summary]'), animation: null, signature: '', motionOptIn: false };
        current = state;
        state.items = JSON.parse(root.querySelector('[data-notice-data]').textContent);
        const preview = root.querySelector('[data-notice-open]');
        preview.addEventListener('pointerenter', event => { state.hovered = event.pointerType !== 'touch'; syncPause(state); });
        preview.addEventListener('pointerleave', () => { state.hovered = false; syncPause(state); });
        root.addEventListener('focusin', () => { state.restoredFocus = null; syncPause(state); });
        root.addEventListener('keydown', () => { state.restoredFocus = null; syncPause(state); });
        root.addEventListener('focusout', () => queueMicrotask(() => syncPause(state)));
        state.dialog.addEventListener('close', () => {
            state.seen[state.dialog.dataset.noticeId] = state.dialog.dataset.version;
            state.seen = Object.fromEntries(Object.entries(state.seen).slice(-200));
            try { localStorage.setItem(`${key}:seen`, JSON.stringify(state.seen)); } catch (_) {}
            // Restoring the opener on close is not a new keyboard request to pause.
            state.restoredFocus = document.activeElement;
            state.hovered = window.matchMedia('(hover: hover)').matches && preview.matches(':hover');
            syncPause(state);
            render(state);
        });
        state.resize = new ResizeObserver(() => setupMotion(state));
        state.resize.observe(state.viewport);
        render(state);
    }

    function syncPause(state) {
        if (state !== current) return;
        const focused = state.bar.contains(document.activeElement) && document.activeElement !== state.restoredFocus &&
            !document.activeElement.closest('[data-notice-pause]') &&
            document.activeElement.matches(':focus-visible');
        const paused = manuallyPaused || state.hovered || focused || state.dialog.open || document.hidden ||
            (reducedMotion.matches && !state.motionOptIn);
        state.paused = Boolean(paused);
        state.root.dataset.motionState = paused ? 'paused' : 'running';
        if (state.animation) {
            if (paused && state.animation.playState === 'running') state.animation.pause();
            else if (!paused && state.animation.playState === 'paused') state.animation.play();
        }
        const button = state.root.querySelector('[data-notice-pause]');
        const label = paused ? '继续公告滚动' : '暂停公告滚动';
        button.setAttribute('aria-label', label);
        button.title = label;
        button.setAttribute('aria-pressed', String(Boolean(paused)));
        state.root.querySelector('[data-notice-pause-icon]').hidden = Boolean(paused);
        state.root.querySelector('[data-notice-play-icon]').hidden = !paused;
    }

    function setupMotion(state) {
        if (state !== current) return;
        state.animation?.cancel();
        state.animation = null;
        const items = scrolling(state);
        const overflow = Math.max(0, state.track.scrollWidth - state.viewport.clientWidth);
        const moving = !state.root.hidden && (overflow > 1 || items.length > 1);
        state.root.querySelector('[data-notice-pause]').hidden = !moving;
        if (!moving) { syncPause(state); return; }
        // Hold both ends for reading, then move at a constant pixel speed.
        const duration = overflow > 1 ? Math.max(8000, overflow / 44 * 1000 + 4000) : 8000;
        const animation = state.track.animate([
            { transform: 'translateX(0)', offset: 0 },
            { transform: 'translateX(0)', offset: 2000 / duration },
            { transform: `translateX(-${overflow}px)`, offset: 1 - 2000 / duration },
            { transform: `translateX(-${overflow}px)`, offset: 1 },
        ], { duration, easing: 'linear', fill: 'both' });
        state.animation = animation;
        animation.onfinish = () => {
            if (current !== state || state.animation !== animation) return;
            const active = scrolling(state);
            if (active.length > 1) {
                state.index = (state.index + 1) % active.length;
                render(state);
            } else setupMotion(state);
        };
        syncPause(state);
    }

    function visible(state) {
        return state.items.filter(item => state.dismissed[item.id] !== item.updated_at &&
            (!item.ends_at || Date.parse(item.ends_at) > Date.now()));
    }

    function scrolling(state) {
        // Public redemption keeps its own marquee and only shares the dialog.
        if (state.root.hasAttribute('data-dialog-only')) return [];
        return visible(state).filter(item => item.display_mode !== 'modal');
    }

    function content(state, item) {
        const version = `${item.id}:${item.updated_at}`;
        if (!state.cache.has(version)) {
            const body = document.createElement('div');
            body.innerHTML = markdown.render(item.markdown || '');
            body.querySelectorAll('a').forEach(link => {
                link.target = '_blank';
                link.rel = 'noopener noreferrer';
            });
            state.cache.set(version, { html: body.innerHTML, text: body.textContent.trim().replace(/\s+/g, ' ') });
        }
        return state.cache.get(version);
    }

    function render(state) {
        const all = visible(state);
        const items = scrolling(state);
        state.index = Math.min(state.index, Math.max(0, items.length - 1));
        state.root.hidden = false;
        state.bar.hidden = !items.length;
        if (state.dialog.open) {
            const showing = all.find(entry => String(entry.id) === state.dialog.dataset.noticeId);
            if (!showing) state.dialog.close();
            else fillDialog(state, showing);
        }
        const popup = all.find(item => ['modal', 'both'].includes(item.display_mode) &&
            state.seen[item.id] !== `${item.id}:${item.updated_at}`);
        const blockingDialog = Array.from(document.querySelectorAll('dialog[open], .el-overlay-dialog'))
            .some(element => element.getClientRects().length && getComputedStyle(element).visibility !== 'hidden');
        if (popup && !state.dialog.open && !document.hidden && !blockingDialog) {
            fillDialog(state, popup);
            state.dialog.showModal();
            syncPause(state);
        }
        state.root.hidden = !items.length && !state.dialog.open;
        if (!items.length) {
            state.animation?.cancel();
            state.animation = null;
            state.signature = '';
            return;
        }
        const item = items[state.index];
        const rendered = content(state, item);
        const signature = JSON.stringify([item.id, item.updated_at, rendered.text, state.index, items.length]);
        if (signature !== state.signature) {
            state.signature = signature;
            state.track.textContent = `${item.is_pinned ? '置顶 · ' : ''}${item.title || '公告'}：${rendered.text}`;
            state.root.querySelector('[data-notice-open]').title = '查看公告全文';
            state.root.querySelector('[data-notice-count]').textContent = `${state.index + 1} / ${items.length}`;
            for (const button of state.root.querySelectorAll('[data-notice-prev], [data-notice-next]')) button.hidden = items.length < 2;
            setupMotion(state);
        }
    }

    function fillDialog(state, item) {
        const version = `${item.id}:${item.updated_at}`;
        if (state.dialog.dataset.version === version) return;
        state.dialog.dataset.version = version;
        state.dialog.dataset.noticeId = String(item.id);
        state.root.querySelector('#agentNoticeTitle').textContent = item.title || '公告';
        state.root.querySelector('[data-notice-body]').innerHTML = content(state, item).html;
        state.root.querySelector('[data-notice-updated]').textContent = item.updated_at ? new Date(item.updated_at).toLocaleString('zh-CN', { hour12: false }) : '';
    }

    async function refresh() {
        mount();
        const state = current;
        if (!state || pending || document.hidden || state.root.hasAttribute('data-static-notices')) return;
        pending = true;
        try {
            const response = await fetch('/agent/announcements', { headers: { Accept: 'application/json' }, cache: 'no-store' });
            if (current !== state) return;
            if (response.status === 401 || response.status === 403) { state.items = []; render(state); return; }
            if (!response.ok) return;
            const payload = await response.json();
            if (current !== state || !Array.isArray(payload.announcements)) return;
            const activeId = scrolling(state)[state.index]?.id;
            state.items = payload.announcements;
            state.cache.clear();
            state.index = Math.max(0, scrolling(state).findIndex(item => item.id === activeId));
            render(state);
        } catch (_) { /* Preserve the last valid announcement until its expiry. */ }
        finally { pending = false; }
    }

    document.addEventListener('click', event => {
        mount();
        const state = current;
        if (!state || !state.root.contains(event.target)) return;
        const items = scrolling(state);
        if (event.target.closest('[data-notice-close]') || event.target === state.dialog) { state.dialog.close(); return; }
        if (!items.length) return;
        if (event.target.closest('[data-notice-open]')) {
            fillDialog(state, items[state.index]);
            state.dialog.showModal();
            syncPause(state);
        } else if (event.target.closest('[data-notice-pause]')) {
            manuallyPaused = !state.paused;
            if (!manuallyPaused) {
                state.motionOptIn = true;
                state.restoredFocus = document.activeElement;
                state.hovered = false;
            }
            syncPause(state);
        } else if (event.target.closest('[data-notice-dismiss]')) {
            const item = items[state.index];
            state.dismissed[item.id] = item.updated_at;
            // Bound local history while preserving dismissals across server-side schedules.
            const entries = Object.entries(state.dismissed).slice(-200);
            state.dismissed = Object.fromEntries(entries);
            try { localStorage.setItem(state.key, JSON.stringify(state.dismissed)); } catch (_) { /* Session-only dismissal still works. */ }
            render(state);
        } else if (event.target.closest('[data-notice-next], [data-notice-prev]')) {
            const delta = event.target.closest('[data-notice-next]') ? 1 : -1;
            state.index = (state.index + delta + items.length) % items.length;
            render(state);
        }
    });
    new MutationObserver(mount).observe(document.body, { childList: true, subtree: true });
    document.addEventListener('visibilitychange', () => { if (current) syncPause(current); if (!document.hidden) refresh(); });
    reducedMotion.addEventListener('change', () => {
        if (current) { current.motionOptIn = false; setupMotion(current); }
    });
    window.addEventListener('storage', event => {
        if (event.key === current?.key) { destroy(current); current = null; mount(); }
    });
    window.setInterval(() => { if (current) render(current); }, 1000);
    window.setInterval(refresh, 60000);
    window.AgentAnnouncements = { refresh };
    mount();
})();
