/* Theme bootstrap for the customer workspace. The toggle interaction lives in agent-ui.js. */
(() => {
    'use strict';
    const root = document.documentElement;
    let theme = root.classList.contains('agent-theme-dark') ? 'dark' : 'light';
    try {
        const saved = localStorage.getItem('agent.theme');
        if (saved === 'dark' || saved === 'light') theme = saved;
        else if (window.matchMedia?.('(prefers-color-scheme: dark)').matches) theme = 'dark';
    } catch (_) {}
    root.classList.toggle('agent-theme-dark', theme === 'dark');
    root.style.colorScheme = theme;
})();
