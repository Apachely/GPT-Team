/* UI boundary for the existing purchase handler. This module never sends payment requests. */
(() => {
    if (window.AgentPurchaseUI) return;
    const money = (minor) => `${(Number(minor) / 100).toFixed(2)} 积分`;
    let deadline = 0;
    let timer;
    let deliveredCodes = [];

    function notice(message, type = 'success') {
        const stack = document.getElementById('agentToastStack');
        if (!stack) return;
        const toast = document.createElement('div');
        toast.className = `agent-toast show ${type}`;
        const text = document.createElement('span');
        text.textContent = message;
        toast.append(text);
        stack.append(toast);
        setTimeout(() => toast.remove(), 3500);
    }

    async function copy(text, button) {
        if (!text) return;
        const status = button.closest('dialog')?.querySelector('[data-ui-copy-status]');
        const feedback = (message, type = 'success') => {
            if (!status) return notice(message, type);
            status.textContent = message;
            status.dataset.state = type;
        };
        try {
            const copied = navigator.clipboard?.writeText
                ? await navigator.clipboard.writeText(text).then(() => true, () => false)
                : false;
            if (!copied) {
                // The legacy HTTP portal has no Clipboard API; keep this inside the active dialog.
                const field = document.createElement('textarea');
                field.className = 'agent-clipboard-buffer';
                field.value = text;
                field.readOnly = true;
                (button.closest('dialog') || document.body).append(field);
                try {
                    field.select();
                    if (!document.execCommand('copy')) throw new Error('Copy failed');
                } finally {
                    field.remove();
                    button.focus({preventScroll: true});
                }
            }
            feedback('卡密已复制');
            const title = button.title;
            button.title = '已复制';
            setTimeout(() => { button.title = title; }, 1800);
        } catch {
            feedback('复制失败，请选择卡密后手动复制', 'error');
        }
    }

    function renderPurchaseButtons() {
        const seconds = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
        document.querySelectorAll('form[data-purchase-confirm]').forEach((form) => {
            const button = form.querySelector('button[type="submit"]');
            const label = button?.querySelector('[data-ui-purchase-label]');
            if (!button || !label) return;
            const busy = form.dataset.uiPurchasing === 'true';
            const empty = button.dataset.uiStockEmpty === 'true';
            const disabled = busy || empty || seconds > 0;
            if (button.disabled !== disabled) button.disabled = disabled;
            button.setAttribute('aria-busy', String(busy));
            const text = busy ? '提交中' : empty ? '库存不足' : seconds > 0 ? `${seconds}秒后可采购` : '采购并开卡';
            if (label.textContent !== text) label.textContent = text;
        });
        if (!seconds && timer) { clearInterval(timer); timer = undefined; }
    }

    function cooldown(seconds) {
        if (!Number.isFinite(seconds) || seconds < 0) return;
        deadline = Math.max(deadline, Date.now() + seconds * 1000);
        if (timer) clearInterval(timer);
        timer = setInterval(renderPurchaseButtons, 250);
        renderPurchaseButtons();
    }

    function busy(form, state) {
        form.dataset.uiPurchasing = String(state);
        renderPurchaseButtons();
    }

    async function confirm(form) {
        if (!form.reportValidity()) return false;
        const dialog = document.getElementById('agentPurchaseReview');
        if (!dialog || dialog.open) return false;
        const quantity = form.elements.quantity.valueAsNumber;
        const unit = Number(form.dataset.uiPriceMinor);
        if (!Number.isSafeInteger(unit * quantity) || quantity < 1 || unit < 0) return false;
        dialog.querySelector('[data-ui-review-product]').textContent = form.dataset.productName;
        dialog.querySelector('[data-ui-review-quantity]').textContent = String(quantity);
        dialog.querySelector('[data-ui-review-price]').textContent = money(unit);
        dialog.querySelector('[data-ui-review-total]').textContent = money(unit * quantity);
        dialog.querySelector('[data-ui-review-rules]').textContent = form.dataset.policyRule
            ? `本次采购 ${quantity} 件，发放 ${quantity} 张卡密。${form.dataset.policyRule}`
            : [form.dataset.seatRule, form.dataset.timingRule, form.dataset.validDuration].filter(Boolean).join(' · ');
        dialog.returnValue = '';
        dialog.showModal();
        return new Promise((resolve) => dialog.addEventListener('close', () => resolve(dialog.returnValue === 'confirm'), {once: true}));
    }

    function deliver(order) {
        const dialog = document.getElementById('agentPurchaseResult');
        if (!dialog || order.payment_status !== 'paid' || !Number.isSafeInteger(order.id) || order.id < 1) return false;
        deliveredCodes = (order.delivery_items || []).map((item) => item.code).filter((code) => typeof code === 'string' && code.length > 0);
        const ready = !['pending', 'processing', 'refunded', 'voided', 'cancelled'].includes(order.delivery_status) && deliveredCodes.length > 0;
        dialog.querySelector('[data-ui-result-heading]').textContent = ready ? '付款成功，卡密已发放' : '付款成功，交付处理中';
        dialog.querySelector('[data-ui-result-order]').textContent = `订单 ${order.order_no} · ${money(order.amount_minor)}`;
        dialog.querySelector('[data-ui-result-link]').href = `/agent/orders/${order.id}`;
        dialog.querySelector('[data-ui-result-pending]').hidden = ready;
        dialog.querySelector('[data-ui-copy-result]').hidden = !ready;
        const list = dialog.querySelector('[data-ui-result-codes]');
        dialog.querySelector('[data-ui-copy-status]').textContent = '';
        list.replaceChildren();
        if (ready) deliveredCodes.forEach((value, index) => {
            const row = document.createElement('div');
            const label = document.createElement('span');
            label.textContent = `卡密 ${index + 1}`;
            const code = document.createElement('code');
            code.textContent = value;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'agent-icon-button';
            button.dataset.uiCopy = value;
            button.title = button.ariaLabel = `复制卡密 ${index + 1}`;
            const icon = document.createElement('i');
            icon.dataset.lucide = 'copy';
            icon.setAttribute('aria-hidden', 'true');
            button.append(icon);
            row.append(label, button, code);
            list.append(row);
        });
        window.lucide?.createIcons();
        if (!dialog.open) dialog.showModal();
        return true;
    }

    document.addEventListener('click', (event) => {
        if (!(event.target instanceof Element)) return;
        const close = event.target.closest('[data-ui-dialog-close]');
        if (close) close.closest('dialog').close('cancel');
        if (event.target.closest('[data-ui-review-confirm]')) document.getElementById('agentPurchaseReview').close('confirm');
        const single = event.target.closest('[data-ui-copy]');
        if (single) copy(single.dataset.uiCopy, single);
        const all = event.target.closest('[data-ui-copy-result]');
        if (all) copy(deliveredCodes.join('\n'), all);
        const delivery = event.target.closest('[data-ui-copy-delivery]');
        if (delivery) copy([...document.querySelectorAll('.agent-delivery-list .agent-sensitive-code')].map((node) => node.textContent).filter(Boolean).join('\n'), delivery);
    });

    window.AgentPurchaseUI = {confirm, deliver, cooldown, busy, notice, refresh: renderPurchaseButtons};
    document.addEventListener('agentui:navigation-complete', renderPurchaseButtons);
})();
