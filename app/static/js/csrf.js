/* Session-bound CSRF transport for same-origin browser writes. */
(() => {
    'use strict';

    const SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);
    const COOKIE_NAME = 'csrf_token';
    const HEADER_NAME = 'X-CSRF-Token';

    function readToken() {
        const prefix = `${COOKIE_NAME}=`;
        for (const part of document.cookie.split(';')) {
            const cookie = part.trim();
            if (cookie.startsWith(prefix)) {
                return decodeURIComponent(cookie.slice(prefix.length));
            }
        }
        return '';
    }

    function isSameOrigin(input) {
        try {
            const url = input instanceof Request ? input.url : input;
            return new URL(url, window.location.href).origin === window.location.origin;
        } catch (_) {
            return false;
        }
    }

    const originalFetch = window.fetch.bind(window);
    window.fetch = function csrfFetch(input, init = {}) {
        const method = String(init.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
        if (!SAFE_METHODS.has(method) && isSameOrigin(input)) {
            const token = readToken();
            if (token) {
                const headers = new Headers(input instanceof Request ? input.headers : undefined);
                new Headers(init.headers || {}).forEach((value, key) => headers.set(key, value));
                if (!headers.has(HEADER_NAME)) headers.set(HEADER_NAME, token);
                init = { ...init, headers, credentials: init.credentials || 'same-origin' };
            }
        }
        return originalFetch(input, init);
    };

    function injectFormTokens(root = document) {
        const token = readToken();
        if (!token) return;
        root.querySelectorAll('form').forEach((form) => {
            const method = String(form.method || 'get').toUpperCase();
            if (SAFE_METHODS.has(method) || !isSameOrigin(form.action || window.location.href)) return;
            let input = form.querySelector('input[name="csrf_token"]');
            if (!input) {
                input = document.createElement('input');
                input.type = 'hidden';
                input.name = 'csrf_token';
                form.appendChild(input);
            }
            input.value = token;
        });
    }

    window.CSRF = Object.freeze({ token: readToken, injectFormTokens });
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => injectFormTokens(), { once: true });
    } else {
        injectFormTokens();
    }
})();
