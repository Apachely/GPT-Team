export async function verifyCardWithTerms(code, extra = {}) {
    const response = await fetch('/redeem/terms', { cache: 'no-store', credentials: 'same-origin' });
    if (!response.ok) throw new Error('无法加载兑换条款，请稍后重试');
    const terms = await response.json();
    if (!terms.version || terms.confirmation_mode !== 'button' || !Array.isArray(terms.notice) || !window.customerConfirm) {
        throw new Error('确认窗口尚未就绪，请刷新后重试');
    }
    const confirmed = await window.customerConfirm(terms, {
        subjectRows: [], cancelLabel: '暂不兑换',
    });
    if (confirmed !== true || document.getElementById('code')?.value.trim() !== code) return null;
    return fetch('/redeem/verify', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin', cache: 'no-store',
        body: JSON.stringify({ ...extra, code, terms_version: terms.version, terms_accepted: true }),
    });
}
