(() => {
    const container = document.querySelector('[data-auth-light-rays]');
    if (!container) return;
    let cleanup;
    const start = () => { if (!cleanup) cleanup = window.initPublicLightRays?.(container); };
    const stop = () => { cleanup?.(); cleanup = undefined; };
    window.addEventListener('pagehide', stop);
    window.addEventListener('pageshow', start);
    start();
})();
