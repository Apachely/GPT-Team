/* Preserve public authentication pages; only the post-login destination changes. */
(function () {
    'use strict';
    window.consoleDestination = function (role, redirect) {
        if (role === 'agent') {
            const requested = new URLSearchParams(window.location.search).get('next') || '/agent-v2/';
            const requestedPath = requested.split(/[?#]/)[0];
            const unsafe = /[\\\u0000-\u0020]/.test(requested)
                || /%/.test(requestedPath)
                || requestedPath.split('/').some(part => part === '.' || part === '..');
            if (unsafe || ['/agent/login', '/agent-v2/login'].includes(requestedPath.replace(/\/+$/, ''))) return '/agent-v2/';
            // Existing links may still carry the retired /agent prefix. Keep the
            // destination inside the new Vue workspace after authentication.
            if (requested === '/agent' || requested === '/agent/') return '/agent-v2/';
            if (requested.startsWith('/agent/')) return '/agent-v2/' + requested.slice('/agent/'.length);
            if (!requested.startsWith('/agent-v2/')) return '/agent-v2/';
            return requested;
        }
        const base = role === 'agent' ? '/agent-v2/' : '/admin-v2/';
        if (role !== 'agent' && redirect === '/admin/settings#settings-password') {
            return base + 'settings?tab=password';
        }
        const next = new URLSearchParams(window.location.search).get('next') || base;
        const path = next.split(/[?#]/)[0];
        if (!next.startsWith(base) || /[\\\u0000-\u0020]/.test(next) || /%/.test(path)
            || path.split('/').some(part => part === '.' || part === '..')
            || path.replace(/\/+$/, '') === base + 'login') return base;
        return next;
    };
}());
