(function (root) {
    'use strict';
    const controllers = new WeakMap();
    const memory = new Map();
    const prefix = 'verification-resend:v1:';

    function attach(button, scope) {
        if (controllers.has(button)) return controllers.get(button);
        const key = prefix + scope;
        const original = button.innerHTML;
        let timer = null;
        let active = false;
        let deadline = 0;

        function readDeadline() {
            let value = memory.get(key) || 0;
            try { value = Math.max(value, Number(root.localStorage.getItem(key)) || 0); } catch (_) {}
            return Number.isFinite(value) && value <= Date.now() + 86400000 ? value : 0;
        }
        function remaining() {
            return Math.max(0, Math.ceil((Math.max(deadline, readDeadline()) - Date.now()) / 1000));
        }
        function refresh() {
            if (timer !== null) root.clearTimeout(timer);
            timer = null;
            const seconds = remaining();
            if (seconds > 0) {
                active = true;
                button.disabled = true;
                button.textContent = `${seconds} 秒后重发`;
                timer = root.setTimeout(refresh, 250);
            } else if (active) {
                active = false;
                button.disabled = false;
                button.innerHTML = original;
            }
        }
        function start(seconds = 60) {
            const duration = Math.min(86400, Math.max(0, Math.ceil(Number(seconds) || 0)));
            if (!duration) return;
            deadline = Math.max(deadline, readDeadline(), Date.now() + duration * 1000);
            memory.set(key, deadline);
            // Only the endpoint scope and expiry are persisted, never the email or code.
            try { root.localStorage.setItem(key, String(deadline)); } catch (_) {}
            refresh();
        }
        const controller = { start, refresh, remaining };
        controllers.set(button, controller);
        root.addEventListener('storage', event => { if (event.key === key) refresh(); });
        root.addEventListener('pageshow', refresh);
        root.addEventListener('pagehide', () => { root.clearTimeout(timer); timer = null; });
        root.document.addEventListener('visibilitychange', refresh);
        refresh();
        return controller;
    }

    root.VerificationCooldown = { attach };
    root.document.addEventListener('DOMContentLoaded', () => {
        root.document.querySelectorAll('[data-verification-scope]').forEach(button => {
            attach(button, button.dataset.verificationScope);
        });
    });
})(window);
