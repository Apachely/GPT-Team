/* Original interaction layer; authentication remains owned by the existing forms. */
(() => {
    function modeForFocus({ passwordFocused, textFocused, revealed }) {
        return revealed ? 'reveal' : passwordFocused ? 'password' : textFocused ? 'typing' : 'idle';
    }
    function pointerOffset(x, y, box) {
        if (!box.width || !box.height) return { x: 0, y: 0, lean: 0 };
        const clamp = value => Math.max(-1, Math.min(1, value));
        const dx = clamp((x - box.left - box.width / 2) / box.width);
        const dy = clamp((y - box.top - box.height / 2) / box.height);
        return { x: dx * 3, y: dy * 2, lean: dx * -3 };
    }
    if (typeof module !== 'undefined' && module.exports) module.exports = { modeForFocus, pointerOffset };
    if (typeof document === 'undefined') return;
    const root = document.querySelector('[data-auth-layout]');
    const stage = root?.querySelector('[data-auth-characters]');
    if (!stage) return;
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)');
    let frame = 0, pointer = null;
    function applyMode() {
        const focus = document.activeElement;
        // Only focus and input type are observed. Never read or store credentials.
        stage.dataset.mode = modeForFocus({
            passwordFocused: !!focus?.matches('[data-auth-password]'),
            textFocused: root.contains(focus) && !!focus?.matches('input:not([type="checkbox"]):not([type="hidden"]), select'),
            revealed: !!root.querySelector('[data-auth-password][type="text"]'),
        });
    }
    function drawPointer() {
        frame = 0;
        if (!pointer || reduced.matches || document.hidden) return;
        const position = pointerOffset(pointer.x, pointer.y, stage.getBoundingClientRect());
        stage.style.setProperty('--look-x', `${position.x}px`);
        stage.style.setProperty('--look-y', `${position.y}px`);
        stage.style.setProperty('--lean', `${position.lean}deg`);
    }
    function syncMotion() {
        window.cancelAnimationFrame(frame);
        frame = 0;
        stage.dataset.paused = String(document.hidden || reduced.matches);
        if (reduced.matches) {
            stage.style.setProperty('--look-x', '0px');
            stage.style.setProperty('--look-y', '0px');
            stage.style.setProperty('--lean', '0deg');
        }
        applyMode();
    }
    root.addEventListener('focusin', applyMode);
    root.addEventListener('focusout', () => queueMicrotask(applyMode));
    root.addEventListener('click', event => {
        const toggle = event.target.closest('[data-auth-toggle]');
        if (toggle) {
            const input = document.getElementById(toggle.dataset.authToggle);
            if (!input || !root.contains(input) || input.disabled) return;
            const visible = input.type === 'password';
            input.type = visible ? 'text' : 'password';
            const label = root.querySelector(`label[for="${input.id}"]`)?.textContent.replace('*', '').trim() || '密码';
            toggle.title = toggle.ariaLabel = `${visible ? '隐藏' : '显示'}${label}`;
            toggle.setAttribute('aria-pressed', String(visible));
            toggle.innerHTML = `<i data-lucide="${visible ? 'eye-off' : 'eye'}" aria-hidden="true"></i>`;
            window.lucide?.createIcons();
        }
        queueMicrotask(applyMode);
    });
    window.addEventListener('pointermove', event => {
        if (event.pointerType === 'touch' || reduced.matches || document.hidden) return;
        pointer = { x: event.clientX, y: event.clientY };
        if (!frame) frame = window.requestAnimationFrame(drawPointer);
    }, { passive: true });
    document.addEventListener('visibilitychange', syncMotion);
    reduced.addEventListener('change', syncMotion);
    window.addEventListener('pagehide', () => {
        window.cancelAnimationFrame(frame); frame = 0;
        stage.dataset.paused = 'true';
    });
    window.addEventListener('pageshow', syncMotion);
    syncMotion();
    window.lucide?.createIcons();
})();
