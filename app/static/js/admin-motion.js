/* Progressive motion for legacy documents and locally updated admin views. */
(() => {
    'use strict';
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    const animations = new WeakMap();
    let busyTimer = null;
    let expiryTimer = null;

    function busy(value) {
        window.clearTimeout(busyTimer);
        window.clearTimeout(expiryTimer);
        if (!value) {
            document.documentElement.classList.remove('admin-navigation-pending');
            return;
        }
        busyTimer = window.setTimeout(() => {
            document.documentElement.classList.add('admin-navigation-pending');
        }, 140);
        expiryTimer = window.setTimeout(() => busy(false), 15000);
    }

    function enter(node) {
        if (!node || reduced.matches || !node.animate) return;
        animations.get(node)?.cancel();
        const animation = node.animate([
            { opacity: .78, transform: 'translateY(4px)' },
            { opacity: 1, transform: 'translateY(0)' },
        ], { duration: 180, easing: 'cubic-bezier(.2,.7,.2,1)' });
        animations.set(node, animation);
    }

    window.AdminMotion = { busy, enter };
    document.addEventListener('DOMContentLoaded', () => window.lucide?.createIcons(), { once: true });
    window.addEventListener('pagereveal', (event) => {
        busy(false);
        if (reduced.matches) event.viewTransition?.skipTransition();
        else if (!event.viewTransition) enter(document.querySelector('.main-content'));
    });
    window.addEventListener('pageshow', () => {
        busy(false);
        if (!('onpagereveal' in window)) enter(document.querySelector('.main-content'));
    });

    // Native document transitions handle full navigations. Only show delayed
    // progress here; never hide the old document while the server is working.
    document.addEventListener('click', (event) => {
        if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        const link = event.target.closest('a[href]');
        if (!link || link.target || link.hasAttribute('download')) return;
        const url = new URL(link.href, window.location.href);
        if (url.origin !== window.location.origin || !url.pathname.startsWith('/admin')) return;
        if (url.pathname === location.pathname && url.search === location.search) return;
        queueMicrotask(() => { if (!event.defaultPrevented) busy(true); });
    });
    document.addEventListener('submit', (event) => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement) || form.target || form.method !== 'get') return;
        queueMicrotask(() => { if (!event.defaultPrevented) busy(true); });
    });
})();
