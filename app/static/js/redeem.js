// 用户兑换页面JavaScript

// HTML转义函数 - 防止XSS攻击
function escapeHtml(unsafe) {
    if (unsafe === null || unsafe === undefined) {
        return '';
    }
    return String(unsafe)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");
}

// 全局变量
let currentEmail = '';
let currentCode = '';
let verifiedDeliveryMode = '';
let verifiedProduct = null;
let currentTopTab = 'redeem';
let isRedeeming = false;
let isCheckingWarranty = false;
let activeCountdownTimer = null;
let publicToastTimer = null;
let operationFeedbackSequence = 0;
let seatOverviewSource = null;
let redemptionStatusSource = null;
let redemptionStatusToken = '';
let lightRaysCleanup = null;
let queuedRedemption = null;
let stopQueueStream = null;
let queueGeneration = 0;
let queueActionBusy = false;
const queueStorageKey = 'redeem_pending_task_v1';
document.addEventListener('warranty:active', event => {
    verifiedDeliveryMode = 'multi_account';
    currentCode = event.detail.code;
    if (currentTopTab === 'redeem') document.getElementById('publicActionTitle').textContent = '多账号席位兑换';
});
document.addEventListener('warranty:reset', () => { verifiedDeliveryMode = ''; verifiedProduct = null; if (currentTopTab === 'redeem') document.getElementById('publicActionTitle').textContent = '激活 GPT Team'; });
document.addEventListener('warranty:completed', () => { currentCode = ''; currentEmail = ''; });

function initSeatLightRays() {
    const container = document.getElementById('seatLightRays');
    if (!container) return;
    if (lightRaysCleanup) lightRaysCleanup();
    lightRaysCleanup = window.initPublicLightRays?.(container);
}

function ensurePublicFeedbackCenter() {
    let center = document.getElementById('operationFeedbackCenter');
    if (!center) {
        center = document.createElement('div');
        center.id = 'operationFeedbackCenter';
        center.className = 'operation-feedback-center';
        center.setAttribute('aria-live', 'polite');
        document.body.appendChild(center);
    }
    return center;
}

function pushPublicFeedback(message, type = 'info', title = '状态更新') {
    const center = ensurePublicFeedbackCenter();
    const item = document.createElement('article');
    item.id = `public-feedback-${++operationFeedbackSequence}`;
    item.className = `operation-feedback-item ${type}`;
    item.setAttribute('role', type === 'error' ? 'alert' : 'status');
    item.innerHTML = `<strong>${escapeHtml(title)}</strong><span>${escapeHtml(message)}</span><button type="button" aria-label="关闭提示">×</button>`;
    center.appendChild(item);
    window.requestAnimationFrame(() => item.classList.add('show'));
    let closed = false;
    const close = () => {
        if (closed) return;
        closed = true;
        item.classList.remove('show');
        window.setTimeout(() => item.remove(), 180);
    };
    item.querySelector('button')?.addEventListener('click', close);
    return {
        update(nextMessage, nextType = type, nextTitle = title) {
            if (closed) return this;
            item.className = `operation-feedback-item ${nextType} show`;
            item.querySelector('strong').textContent = String(nextTitle || title);
            item.querySelector('span').textContent = String(nextMessage || '');
            return this;
        },
        close,
    };
}

// 全局提示：保持轻量，不引入 React 运行时依赖。
function showToast(message, type = 'info', options = {}) {
    const normalizedType = ['success', 'error', 'warning', 'info'].includes(type) ? type : 'info';
    const durationMap = { success: 4200, error: 5200, warning: 4200, info: 3000 };
    const duration = Number.isFinite(options.duration)
        ? Math.max(Number(options.duration), 1200)
        : durationMap[normalizedType];
    const iconMap = { success: 'check-circle-2', error: 'x-circle', warning: 'alert-triangle', info: 'info' };
    const titleMap = { success: '操作成功', error: '操作失败', warning: '请注意', info: '提示' };

    let container = document.getElementById('toastMessageStack');
    if (!container) {
        container = document.createElement('div');
        container.id = 'toastMessageStack';
        container.className = 'toast-message-stack';
        container.setAttribute('aria-live', 'polite');
        container.setAttribute('aria-atomic', 'false');
        document.body.appendChild(container);
    }

    const item = document.createElement('div');
    item.className = `toast-message-item ${normalizedType}`;
    item.id = `toast-message-${++operationFeedbackSequence}`;
    item.setAttribute('role', normalizedType === 'error' ? 'alert' : 'status');
    item.innerHTML = `
        <span class="toast-message-icon" aria-hidden="true"><i data-lucide="${iconMap[normalizedType]}"></i></span>
        <span class="toast-message-body">
            <strong>${escapeHtml(String(options.title || titleMap[normalizedType]))}</strong>
            <span>${escapeHtml(String(message || ''))}</span>
        </span>
        <button type="button" class="toast-message-close" aria-label="关闭提示">×</button>
    `;
    container.appendChild(item);
    if (window.lucide) lucide.createIcons({ attrs: { 'aria-hidden': 'true' } });
    requestAnimationFrame(() => item.classList.add('show'));

    let closed = false;
    const timer = window.setTimeout(close, duration);
    function close() {
        if (closed) return;
        closed = true;
        window.clearTimeout(timer);
        item.classList.remove('show');
        window.setTimeout(() => item.remove(), 180);
    }
    item.querySelector('.toast-message-close')?.addEventListener('click', close);
    return { close };
}


function escapeForHtml(text) {
    return String(text || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function renderMarkdownSafe(markdownText) {
    const escaped = escapeForHtml(markdownText || '');
    const lines = escaped.split(/\r?\n/);
    let html = '';
    let inList = false;

    const applyInline = (line) => line
        .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
        .replace(/\*(.+?)\*/g, '<em>$1</em>')
        .replace(/`([^`]+)`/g, '<code>$1</code>')
        // URL 白名单刻意排除 &、引号和尖括号，避免 HTML 实体在 href 中
        // 二次解码为引号造成属性注入；复杂查询参数可使用百分号编码。
        .replace(/\[(.+?)\]\((https?:\/\/[A-Za-z0-9._~:/?#\[\]@!$()*+,;=%-]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');

    for (const rawLine of lines) {
        const line = rawLine.trim();

        if (!line) {
            if (inList) {
                html += '</ul>';
                inList = false;
            }
            continue;
        }

        const heading = line.match(/^(#{1,3})\s+(.*)$/);
        if (heading) {
            if (inList) {
                html += '</ul>';
                inList = false;
            }
            const level = heading[1].length;
            html += `<h${level}>${applyInline(heading[2])}</h${level}>`;
            continue;
        }

        const bullet = line.match(/^[-*]\s+(.*)$/);
        if (bullet) {
            if (!inList) {
                html += '<ul>';
                inList = true;
            }
            html += `<li>${applyInline(bullet[1])}</li>`;
            continue;
        }

        if (inList) {
            html += '</ul>';
            inList = false;
        }
        html += `<p>${applyInline(line)}</p>`;
    }

    if (inList) html += '</ul>';
    return html || '<p>暂无公告内容</p>';
}

function extractErrorText(payload) {
    if (payload === null || payload === undefined) return '';
    if (typeof payload === 'string') return payload;

    if (Array.isArray(payload)) {
        return payload
            .map(item => {
                if (!item) return '';
                if (typeof item === 'string') return item;
                if (item.msg) return String(item.msg);
                if (item.detail !== undefined) return extractErrorText(item.detail);
                try {
                    return JSON.stringify(item);
                } catch (_) {
                    return String(item);
                }
            })
            .filter(Boolean)
            .join('；');
    }

    if (typeof payload === 'object') {
        if (payload.detail !== undefined) return extractErrorText(payload.detail);
        if (payload.error !== undefined) return extractErrorText(payload.error);
        if (payload.message !== undefined) return extractErrorText(payload.message);
        if (payload.msg !== undefined) return extractErrorText(payload.msg);
        if (payload.reason !== undefined) return extractErrorText(payload.reason);
        try {
            return JSON.stringify(payload);
        } catch (_) {
            return String(payload);
        }
    }

    return String(payload);
}

function normalizeRawErrorMessage(rawMessage) {
    let message = extractErrorText(rawMessage).trim();
    if (!message) return '';

    for (let i = 0; i < 2; i++) {
        const trimmed = message.trim();
        if (!trimmed || (trimmed[0] !== '{' && trimmed[0] !== '[')) break;

        try {
            const parsed = JSON.parse(trimmed);
            const extracted = extractErrorText(parsed).trim();
            if (!extracted || extracted === trimmed) break;
            message = extracted;
        } catch (_) {
            break;
        }
    }

    return message.replace(/\s+/g, ' ').trim();
}

function isTechnicalLogMessage(message) {
    const normalized = String(message || '').trim();
    if (!normalized) return false;

    const lower = normalized.toLowerCase();
    if (normalized.length > 220) return true;

    const technicalKeywords = [
        'traceback',
        'exception',
        'stack',
        'sqlalchemy',
        'asyncsession',
        'httpx',
        'aiohttp',
        'error_code',
        'status_code',
        'file "',
        'line ',
        'detail:',
        'db_session',
        'invite_res',
        'redeem_flow'
    ];

    return technicalKeywords.some(keyword => lower.includes(keyword));
}

function getFriendlyRedeemErrorMessage(rawMessage, statusCode = 0) {
    const message = normalizeRawErrorMessage(rawMessage);
    const lower = message.toLowerCase();
    const includesAny = (...keywords) => keywords.some(keyword => lower.includes(String(keyword).toLowerCase()));

    if (includesAny('兑换失败次数过多')) {
        const marker = '最后报错:';
        const index = message.lastIndexOf(marker);
        if (index !== -1) {
            const lastError = message.slice(index + marker.length).trim();
            if (lastError && lastError !== message) {
                return getFriendlyRedeemErrorMessage(lastError, statusCode);
            }
        }
        return '请求重试次数过多，请稍后再试';
    }

    if (includesAny('上游接口限流', 'rate limit', 'rate_limit', 'too many requests', '429')) {
        return '上游接口 HTTP 429 限流，本次兑换未消耗卡密/未扣成功次数，请稍后重新兑换';
    }

    if (includesAny('该邮箱已有历史使用记录', '该邮箱已有正在处理的兑换')) {
        return message;
    }

    if (
        includesAny('value is not a valid email', 'invalid email', '邮箱格式', 'email address is not valid') ||
        (includesAny('field required', 'missing') && includesAny('email'))
    ) {
        return '邮箱格式不正确，请检查后重试';
    }

    if (includesAny('field required', 'missing') && includesAny('code', '兑换码')) {
        return '兑换码不能为空，请重新输入';
    }

    if (includesAny('兑换码不存在', 'invalid code', 'code not found', 'invalid redemption code')) {
        return '兑换码不存在或输入有误，请检查后重试';
    }
    if(includesAny('没有可交付的 JSON','绑定的 JSON 资产已不可用')) return '当前卡密没有有效的成品文件，请联系发卡方核对库存';
    if(includesAny('重新阅读并确认','分配账号已变化')) return '账号或提示内容已变化，请返回重新核对并确认';

    if (includesAny('兑换码已被使用', '兑换码已使用', 'already used')) {
        return '该兑换码已使用，不能重复兑换';
    }

    if (includesAny('质保已过期')) {
        return '该兑换码质保已过期，无法再次兑换';
    }

    if (includesAny('订阅欠费', 'delinquent subscription', 'subscription is delinquent')) {
        return '卡密有效，但预留母号订阅欠费，暂时无法发送邀请；卡密不会被消耗，请联系管理员处理账单';
    }

    if (
        includesAny('team', 'workspace', '工作区', '母号') &&
        includesAny('登录状态已失效', '登录凭证已过期', '状态已更新为 expired')
    ) {
        return '目标 Team 登录状态已失效，请联系管理员刷新母号后重试';
    }

    if (
        includesAny('token', 'access token', 'session token') &&
        includesAny('过期', '失效', 'invalid', 'expired', 'invalidated')
    ) {
        return 'Team 登录状态已失效，请联系管理员刷新 Token 后重试';
    }

    if (
        includesAny('兑换码已过期', '超过首次兑换截止时间') ||
        (includesAny('expired') && includesAny('redemption code', 'redeem code', 'card code', '兑换码', '卡密'))
    ) {
        return '兑换码已过期，请联系管理员更换新码';
    }

    if (includesAny('次数已用完', 'limit reached', 'no remaining')) {
        return '该兑换码可用次数已用完，请联系管理员';
    }

    if (includesAny('兑换码已失效')) {
        return '该兑换码已失效，请使用最新兑换码';
    }

    if (includesAny('已在 team', 'already in workspace', 'already in team', 'already a member')) {
        return '该邮箱已在所选 Team 中，当前兑换码不会被消耗，请改选其他 Team';
    }

    if (includesAny('已加入所有可用 team', '没有新的可用 team')) {
        return '您已加入当前所有可用 Team，当前兑换码不会被消耗';
    }

    if (includesAny('没有可用的 team')) {
        return '当前没有可用 Team 席位，请稍后重试';
    }

    if (includesAny('席位已满', 'maximum number of seats', 'no seats', 'team 已满', 'team已满', '请选择其他 team', ' full')) {
        return '所选 Team 席位已满，请选择其他 Team 重试';
    }

    if (includesAny('账号受限', '风控', '账单', 'billing', 'restricted', 'blocked')) {
        return '目标 Team 当前状态异常（可能账单或风控限制），请联系管理员处理';
    }

    if (includesAny('获取 team 访问权限失败')) {
        return '无法获取 Team 访问权限，请稍后重试或联系管理员';
    }

    if (statusCode >= 400 && statusCode < 500 && includesAny(
        '不能下载 json', '没有有效的 json 交付记录', '原交付账号', '订单关联异常',
        '下载入口无效', '文件已更新', '交付账号已变化'
    )) {
        return message;
    }

    if (includesAny('服务器响应格式错误', 'cannot parse', 'unexpected token', 'json.parse')) {
        return '服务器返回异常，请稍后重试';
    }

    if (includesAny('proxy', 'connection', 'timeout', 'timed out', 'network', '连接', 'dns', 'ssl', 'socket')) {
        return '网络连接异常，请稍后重试';
    }

    if (statusCode === 409) {
        return 'Team 状态发生变化（如席位已满），请重试或选择其他 Team';
    }

    if (statusCode >= 500) {
        return '服务器繁忙，请稍后重试';
    }

    if (!message) {
        return statusCode >= 500 ? '服务器繁忙，请稍后重试' : '兑换失败，请稍后重试';
    }

    if (isTechnicalLogMessage(message)) {
        return statusCode >= 500 ? '服务器繁忙，请稍后重试' : '请求处理失败，请稍后重试或联系管理员';
    }

    return message;
}

function getFriendlyWarrantyErrorMessage(rawMessage, statusCode = 0) {
    const message = normalizeRawErrorMessage(rawMessage);
    const lower = message.toLowerCase();
    const includesAny = (...keywords) => keywords.some(keyword => lower.includes(String(keyword).toLowerCase()));

    if (includesAny('必须提供邮箱或兑换码')) {
        return '请输入兑换码或邮箱后再查询';
    }

    if (includesAny('查询太频繁')) {
        const waitMatch = message.match(/(\d+)\s*秒/);
        if (waitMatch) {
            return `查询过于频繁，请 ${waitMatch[1]} 秒后再试`;
        }
        return '查询过于频繁，请稍后再试';
    }

    if (includesAny('未登录', 'api key 无效', 'unauthorized', 'forbidden')) {
        return '登录状态已失效，请刷新页面后重试';
    }

    if (includesAny('兑换码不存在')) {
        return '未找到该兑换码，请检查输入是否正确';
    }

    if (includesAny('未找到兑换记录', '未找到相关记录')) {
        return '未找到相关记录，请确认邮箱或兑换码是否正确';
    }

    if (includesAny('质保已过期')) {
        return '该兑换码质保已过期';
    }

    if (includesAny('服务器响应格式错误', 'cannot parse', 'json')) {
        return '服务器返回异常，请稍后重试';
    }

    if (includesAny('proxy', 'connection', 'timeout', 'timed out', 'network', '连接', 'dns', 'ssl', 'socket')) {
        return '网络连接异常，请稍后重试';
    }

    if (statusCode === 429) {
        return '上游接口 HTTP 429 限流，本次操作未消耗卡密/未扣成功次数，请稍后重新兑换';
    }

    if (statusCode === 401 || statusCode === 403) {
        return '登录状态已失效，请刷新页面后重试';
    }

    if (statusCode >= 500) {
        return '系统繁忙，请稍后重试';
    }

    if (!message) {
        return '查询失败，请稍后重试';
    }

    if (isTechnicalLogMessage(message)) {
        return statusCode >= 500 ? '系统繁忙，请稍后重试' : '查询失败，请稍后重试';
    }

    return message;
}

function getFriendlyDeviceAuthErrorMessage(rawMessage, statusCode = 0) {
    const message = normalizeRawErrorMessage(rawMessage);
    const lower = message.toLowerCase();
    const includesAny = (...keywords) => keywords.some(keyword => lower.includes(String(keyword).toLowerCase()));

    if (includesAny('开启设备身份验证失败:')) {
        const marker = '开启设备身份验证失败:';
        const index = message.lastIndexOf(marker);
        if (index !== -1) {
            const innerMessage = message.slice(index + marker.length).trim();
            if (innerMessage && innerMessage !== message) {
                return getFriendlyDeviceAuthErrorMessage(innerMessage, statusCode);
            }
        }
    }

    if (includesAny('未登录', 'api key 无效', 'unauthorized', 'forbidden')) {
        return '登录状态已失效，请先登录管理员后重试';
    }

    if (includesAny('team id', 'team 不存在', '目标 team', 'not found')) {
        return '目标 Team 不存在或已失效，请刷新后重试';
    }

    if (
        includesAny('token', 'access token', 'session token') &&
        includesAny('过期', '失效', 'invalid', 'expired', 'invalidated')
    ) {
        return 'Team 登录状态已失效，请先在后台刷新 Token';
    }

    if (includesAny('服务器响应格式错误', 'cannot parse', 'json')) {
        return '服务器返回异常，请稍后重试';
    }

    if (includesAny('proxy', 'connection', 'timeout', 'timed out', 'network', '连接', 'dns', 'ssl', 'socket')) {
        return '网络连接异常，请稍后重试';
    }

    if (statusCode === 401 || statusCode === 403) {
        return '登录状态已失效，请先登录管理员后重试';
    }

    if (statusCode >= 500) {
        return '开启失败，请稍后重试';
    }

    if (!message) {
        return statusCode >= 500 ? '开启失败，请稍后重试' : '开启失败，请重试';
    }

    if (isTechnicalLogMessage(message)) {
        return statusCode >= 500 ? '开启失败，请稍后重试' : '开启失败，请重试';
    }

    return message;
}

function initAnnouncementCarousel() {
    const bar = document.getElementById('announcementBar');
    const track = document.getElementById('announcementBarTrack');
    const dismissBtn = document.getElementById('announcementDismissBtn');
    const source = Array.isArray(window.REDEEM_ANNOUNCEMENTS) ? window.REDEEM_ANNOUNCEMENTS : [];
    if (!bar || !track || source.length === 0) return;

    const storageKey = 'redeem_dismissed_announcements_v1';
    const loadDismissed = () => {
        try {
            const parsed = JSON.parse(localStorage.getItem(storageKey) || '{}');
            return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
        } catch (_) { return {}; }
    };
    const dismissed = loadDismissed();
    let announcements = source.filter(item => dismissed[String(item.id)] !== String(item.updated_at || ''));
    let needsLoop = false;
    const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)');

    const plainContent = item => String(item?.markdown || '')
        .replace(/```[\s\S]*?```/g, match => match.replace(/```/g, ''))
        .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
        .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
        .replace(/[#>*_`~-]+/g, ' ')
        .replace(/\s+/g, ' ')
        .trim();
    const renderContent = () => {
        const text = announcements.map(plainContent).filter(Boolean).join('　　丨　　');
        track.innerHTML = '';
        track.classList.remove('is-running', 'is-static');
        track.style.removeProperty('--announcement-loop-distance');
        if (!text) {
            bar.hidden = true;
            return;
        }
        bar.hidden = false;
        const first = document.createElement('span');
        first.className = 'announcement-bar-segment';
        first.textContent = text;
        track.appendChild(first);
        const viewport = bar.querySelector('.announcement-bar-viewport');
        const firstWidth = first.getBoundingClientRect().width;
        needsLoop = announcements.length > 1 || Boolean(viewport && firstWidth > viewport.clientWidth);
        if (needsLoop) {
            let cloneCount = 0;
            do {
                const clone = first.cloneNode(true);
                clone.classList.add('is-clone');
                clone.setAttribute('aria-hidden', 'true');
                track.appendChild(clone);
                cloneCount += 1;
            } while (viewport && cloneCount < 8 && track.scrollWidth < viewport.clientWidth + firstWidth);
            track.style.setProperty('--announcement-loop-distance', `${firstWidth}px`);
        } else {
            track.classList.add('is-static');
        }
        const length = Math.max(text.length, 24);
        track.style.setProperty('--announcement-duration', `${Math.max(24, Math.min(90, 18 + length * 0.22))}s`);
        track.classList.toggle('is-running', !reduceMotion.matches && needsLoop);
    };
    const dismiss = () => {
        const item = announcements[0];
        if (!item) return;
        try {
            dismissed[String(item.id)] = String(item.updated_at || '');
            localStorage.setItem(storageKey, JSON.stringify(dismissed));
        } catch (_) {}
        announcements = announcements.slice(1);
        renderContent();
    };
    dismissBtn?.addEventListener('click', dismiss);
    const motionChange = () => track.classList.toggle('is-running', !reduceMotion.matches && announcements.length > 0 && needsLoop);
    if (typeof reduceMotion.addEventListener === 'function') reduceMotion.addEventListener('change', motionChange);
    else if (typeof reduceMotion.addListener === 'function') reduceMotion.addListener(motionChange);
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) track.classList.remove('is-running');
        else motionChange();
    });
    let resizeFrame = null;
    window.addEventListener('resize', () => {
        if (resizeFrame) cancelAnimationFrame(resizeFrame);
        resizeFrame = requestAnimationFrame(() => {
            resizeFrame = null;
            renderContent();
        });
    });
    renderContent();
}

function turnstileEnabled() {
    const config = window.REDEEM_TURNSTILE || {};
    return Boolean(config.enabled && config.siteKey);
}

function onRedeemTurnstileSuccess(token) {
    const container = document.getElementById('redeemTurnstile');
    const widgetId = container?.dataset.widgetId;
    captureTurnstileWidgetId('redeemTurnstile', widgetId);
    return token;
}
function onWarrantyTurnstileSuccess(token) {
    const container = document.getElementById('warrantyTurnstile');
    const widgetId = container?.dataset.widgetId;
    captureTurnstileWidgetId('warrantyTurnstile', widgetId);
    return token;
}
window.onRedeemTurnstileSuccess = onRedeemTurnstileSuccess;
window.onWarrantyTurnstileSuccess = onWarrantyTurnstileSuccess;

function getTurnstileToken(containerId, notify = true) {
    if (!turnstileEnabled()) return '';
    const container = document.getElementById(containerId);
    const form = container?.closest('form');
    const tokenInput = container?.querySelector('input[name="cf-turnstile-response"]')
        || form?.querySelector('input[name="cf-turnstile-response"]');
    const token = tokenInput?.value || '';
    if (!token && notify) showToast('请完成人机验证后再提交', 'error');
    return token;
}

const turnstileWidgetIds = new Map();

function resetTurnstile(containerId) {
    if (!turnstileEnabled() || !window.turnstile) return;
    const container = document.getElementById(containerId);
    if (!container) return;
    try {
        const widgetId = turnstileWidgetIds.get(containerId);
        if (widgetId !== undefined && typeof window.turnstile.reset === 'function') {
            window.turnstile.reset(widgetId);
        } else if (typeof window.turnstile.reset === 'function') {
            // 兼容 implicit widget；Cloudflare 会根据容器定位对应组件。
            window.turnstile.reset(container);
        }
    } catch (_) {
        // Token 过期时不阻断用户重试；服务端仍会 fail-closed 校验。
    }
}

function captureTurnstileWidgetId(containerId, widgetId) {
    if (widgetId !== undefined && widgetId !== null) turnstileWidgetIds.set(containerId, widgetId);
}
window.captureTurnstileWidgetId = captureTurnstileWidgetId;

// 切换步骤
function showStep(stepNumber) {
    document.querySelectorAll('.step').forEach(step => {
        step.classList.remove('active');
        step.style.display = ''; // 清除内联样式，交由CSS类控制显隐
    });
    const targetStep = document.getElementById(`step${stepNumber}`);
    if (targetStep) {
        targetStep.classList.add('active');
    }
}

function updateTabIndicator(activeTab) {
    const indicator = document.getElementById('tabIndicator');
    if (!indicator || !activeTab) return;

    indicator.style.left = `${activeTab.offsetLeft}px`;
    indicator.style.width = `${activeTab.offsetWidth}px`;
}

function switchTopTab(tabName) {
    currentTopTab = tabName;
    document.body.dataset.activeTab=tabName;
    const locationUrl = new URL(window.location.href);
    locationUrl.searchParams.set('tab', tabName);
    window.history.replaceState(null, '', locationUrl);
    document.dispatchEvent(new Event('public:tab-change'));
    const heading=document.getElementById('publicActionTitle'),subtitle=document.getElementById('publicActionSubtitle');
    if(heading) heading.textContent=({redeem:verifiedDeliveryMode === 'multi_account' ? '多账号席位兑换' : '激活 GPT Team',warranty:'质保查询',refresh:'账号修复'})[tabName] || 'GPT Team';
    if(subtitle) {
        subtitle.textContent=({redeem:'输入卡密后，系统会自动识别交付方式并展示下一步。',warranty:'输入原兑换码，核对账号的质保状态与有效期。',refresh:'输入原订单卡密，核对账号并确认后刷新、提取 JSON。'})[tabName] || '';
        subtitle.hidden=false;
    }

    const redeemPanel = document.getElementById('redeemPanel');
    const warrantyPanel = document.getElementById('warrantyPanel');
    const refreshPanel = document.getElementById('refreshPanel');
    const tabRedeem = document.getElementById('tabRedeem');
    const tabWarranty = document.getElementById('tabWarranty');
    const tabRefresh = document.getElementById('tabRefresh');

    if (redeemPanel) redeemPanel.classList.toggle('active', tabName === 'redeem');
    if (warrantyPanel) warrantyPanel.classList.toggle('active', tabName === 'warranty');
    if (tabRedeem) {
        tabRedeem.classList.toggle('active', tabName === 'redeem');
        tabRedeem.setAttribute('aria-selected', tabName === 'redeem' ? 'true' : 'false');
        tabRedeem.setAttribute('tabindex', tabName === 'redeem' ? '0' : '-1');
    }
    if (tabWarranty) {
        tabWarranty.classList.toggle('active', tabName === 'warranty');
        tabWarranty.setAttribute('aria-selected', tabName === 'warranty' ? 'true' : 'false');
        tabWarranty.setAttribute('tabindex', tabName === 'warranty' ? '0' : '-1');
    }
    if (refreshPanel) refreshPanel.classList.toggle('active', tabName === 'refresh');
    if (tabRefresh) {
        tabRefresh.classList.toggle('active', tabName === 'refresh');
        tabRefresh.setAttribute('aria-selected', tabName === 'refresh' ? 'true' : 'false');
        tabRefresh.setAttribute('tabindex', tabName === 'refresh' ? '0' : '-1');
    }
    let activeTabEl = tabRedeem;
    if (tabName === 'warranty') activeTabEl = tabWarranty;
    if (tabName === 'refresh') activeTabEl = tabRefresh;
    updateTabIndicator(activeTabEl);
}

function resetRedeemResult() {
    stopRedemptionStatusPolling();
    if (activeCountdownTimer) {
        window.clearInterval(activeCountdownTimer);
        activeCountdownTimer = null;
    }
    const resultContent = document.getElementById('resultContent');
    if (resultContent) {
        resultContent.innerHTML = '';
    }
}

// 返回步骤1
function backToStep1(targetTab = 'redeem') {
    showStep(1);
    switchTopTab(targetTab);
}

function restartRedeemFlow() {
    if (window.warrantyRedemption?.pending) { window.warrantyRedemption.open(); return; }
    if (window.warrantyRedemption?.active) window.warrantyRedemption.reset();
    if (hasPendingQueueTask()) { showQueueProgress(queuedRedemption); return; }
    forgetQueueTask();
    currentEmail = '';
    currentCode = '';
    verifiedDeliveryMode = '';
    verifiedProduct = null;
    resetRedeemResult();
    backToStep1('redeem');
    const verifyForm = document.getElementById('verifyForm');
    if (verifyForm) verifyForm.reset();
    document.querySelector('.redeem-verified-card')?.remove();
    const emailGroup = document.getElementById('inviteEmailGroup');
    if (emailGroup) {
        emailGroup.hidden = true;
        emailGroup.style.display = 'none';
    }
    const emailInput = document.getElementById('email');
    if (emailInput) emailInput.disabled = true;
    document.getElementById('code')?.focus();
}

function setWarrantyResultVisible(visible) {
    const warrantyResultContainer = document.getElementById('warrantyResultContainer');
    if (warrantyResultContainer) {
        warrantyResultContainer.hidden = !visible;
    }
}

function focusElementLater(element) {
    if (!element || typeof element.focus !== 'function') return;
    requestAnimationFrame(() => element.focus());
}

function encodeActionValue(value) {
    return encodeURIComponent(String(value ?? ''));
}

function decodeActionValue(value) {
    try {
        return decodeURIComponent(String(value ?? ''));
    } catch (_) {
        return String(value ?? '');
    }
}

async function parseJsonResponse(response) {
    const text = await response.text();
    if (!text) {
        return { text: '', data: null };
    }

    try {
        return { text, data: JSON.parse(text) };
    } catch (_) {
        return { text, data: null };
    }
}

function renderStepResult(html) {
    const resultContent = document.getElementById('resultContent');
    if (!resultContent) return;

    resultContent.innerHTML = html;
    if (window.lucide) lucide.createIcons();
    showStep(3);
    focusElementLater(resultContent);
    startResultCountdowns();
}

function renderWarrantyPanel(html) {
    const warrantyContent = document.getElementById('warrantyContent');
    if (!warrantyContent) return;

    warrantyContent.innerHTML = html;
    if (window.lucide) lucide.createIcons();

    showStep(1);
    switchTopTab('warranty');
    setWarrantyResultVisible(true);
    focusElementLater(warrantyContent);
}

function renderResultDetails(items) {
    const rows = items
        .filter(item => item && item.value)
        .map(item => `
            <div class="result-detail-item">
                <span class="result-detail-label">${escapeHtml(item.label)}</span>
                <span class="result-detail-value">${escapeHtml(item.value)}</span>
            </div>
        `)
        .join('');

    if (!rows) return '';
    return `<div class="result-details">${rows}</div>`;
}

function formatCountdownDuration(seconds) {
    if (!Number.isFinite(seconds) || seconds <= 0) return '00:00:00';
    let remaining = Math.floor(seconds);
    const days = Math.floor(remaining / 86400);
    remaining %= 86400;
    const hours = Math.floor(remaining / 3600);
    remaining %= 3600;
    const minutes = Math.floor(remaining / 60);
    const secs = remaining % 60;
    const clock = [hours, minutes, secs].map(value => String(value).padStart(2, '0')).join(':');
    return days > 0 ? `${days}天 ${clock}` : clock;
}

function getCountdownStatus(seconds) {
    if (!Number.isFinite(seconds) || seconds <= 0) {
        return { className: 'countdown-expired', label: '已到期' };
    }
    if (seconds < 3600) {
        return { className: 'countdown-urgent', label: '不足1小时' };
    }
    if (seconds <= 86400) {
        return { className: 'countdown-warning', label: '即将到期' };
    }
    return { className: 'countdown-normal', label: '正常' };
}

function formatDateTime(dateString, timezone) {
    if (!dateString) return '';
    const date = new Date(dateString);
    if (!Number.isFinite(date.getTime())) return String(dateString);
    try {
        return new Intl.DateTimeFormat('zh-CN', {
            timeZone: timezone || undefined,
            year: 'numeric',
            month: '2-digit',
            day: '2-digit',
            hour: '2-digit',
            minute: '2-digit',
            second: '2-digit',
            hour12: false,
        }).format(date).replace(/\//g, '-');
    } catch (_) {
        return date.toLocaleString('zh-CN', { hour12: false });
    }
}

function renderTimeCards(items, timezone) {
    const cards = (items || [])
        .filter(Boolean)
        .map(item => {
            const value = item.value || '';
            const permanentLabel = item.permanentLabel || '永久有效';
            const valueHtml = value
                ? `<time class="result-time-value" datetime="${escapeHtml(value)}">${escapeHtml(formatDateTime(value, timezone))}</time>
                   <span class="countdown-status" data-countdown-at="${escapeHtml(value)}">
                       <span class="countdown-dot" aria-hidden="true"></span>
                       <span class="countdown-label">计算中...</span>
                   </span>`
                : `<span class="result-time-value result-time-permanent">${escapeHtml(permanentLabel)}</span>
                   <span class="countdown-status countdown-permanent">
                       <span class="countdown-dot" aria-hidden="true"></span>
                       <span class="countdown-label">永久有效</span>
                   </span>`;
            return `
                <div class="result-time-card">
                    <div class="result-time-label">${escapeHtml(item.label)}</div>
                    ${valueHtml}
                </div>
            `;
        })
        .join('');
    return cards ? `<div class="result-time-grid">${cards}</div>` : '';
}

function stopRedemptionStatusPolling() {
    if (redemptionStatusSource) redemptionStatusSource.close();
    redemptionStatusSource = null;
    redemptionStatusToken = '';
}

function markWorkspaceInactive(message, state = '') {
    if (activeCountdownTimer) window.clearInterval(activeCountdownTimer);
    activeCountdownTimer = null;
    document.querySelectorAll('[data-countdown-at]').forEach(node => {
        node.removeAttribute('data-countdown-at');
        node.classList.remove('countdown-normal', 'countdown-warning', 'countdown-urgent');
        node.classList.add('countdown-expired');
        const label = node.querySelector('.countdown-label');
        if (label) label.textContent = state === 'left_workspace' || state === 'destroyed' ? '兑换码已标记过期' : (message || '已离开工作区');
    });
    pushPublicFeedback(message || '已离开工作区，倒计时已停止', 'warning', '状态已更新');
    stopRedemptionStatusPolling();
    void refreshSeatOverview();
}

async function pollRedemptionStatus() {
    if (!redemptionStatusToken || document.visibilityState === 'hidden') return;
    try {
        const response = await fetch(`/redeem/status?token=${encodeURIComponent(redemptionStatusToken)}`, {
            cache: 'no-store', headers: { 'Accept': 'application/json' }
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '状态检查失败');
        if (!data.active) markWorkspaceInactive(data.email ? `${data.message}（${data.email}）` : data.message, data.state);
    } catch (error) {
        console.warn('兑换状态检查失败', error);
    }
}

function startRedemptionStatusPolling(token) {
    stopRedemptionStatusPolling();
    if (!token || !window.EventSource) return;
    redemptionStatusToken = token;
    redemptionStatusSource = new EventSource(`/redeem/status/events?token=${encodeURIComponent(token)}`);
    redemptionStatusSource.addEventListener('redemption-status', event => {
        try {
            const data = JSON.parse(event.data);
            if (!data.active) markWorkspaceInactive(data.email ? `${data.message}（${data.email}）` : data.message, data.state);
        } catch (error) {
            console.warn('兑换状态事件解析失败', error);
        }
    });
}

function startResultCountdowns() {
    if (activeCountdownTimer) {
        window.clearInterval(activeCountdownTimer);
        activeCountdownTimer = null;
    }
    const update = () => {
        const now = Date.now();
        const stateClasses = ['countdown-normal', 'countdown-warning', 'countdown-urgent', 'countdown-expired'];
        document.querySelectorAll('[data-countdown-at]').forEach(node => {
            const expiry = Date.parse(node.dataset.countdownAt);
            const remaining = Number.isFinite(expiry) ? (expiry - now) / 1000 : NaN;
            const state = getCountdownStatus(remaining);
            node.classList.remove(...stateClasses);
            node.classList.add(state.className);
            const labelNode = node.querySelector('.countdown-label');
            if (labelNode) {
                labelNode.textContent = Number.isFinite(remaining)
                    ? `${state.label} · ${formatCountdownDuration(remaining)}`
                    : '-';
            }
        });
    };
    update();
    if (document.querySelector('[data-countdown-at]')) {
        activeCountdownTimer = window.setInterval(update, 1000);
    }
}

async function handleDynamicActionClick(event) {
    const actionButton = event.target.closest('[data-action]');
    if (!actionButton) return;

    const action = actionButton.dataset.action;
    if (!action) return;

    switch (action) {
        case 'download-json':
            event.preventDefault();
            await downloadJsonHere(actionButton);
            break;
        case 'cancel-redemption':
            await cancelQueueTask();
            break;
        case 'reconnect-redemption':
            if (queuedRedemption?.task_token) connectQueueTask(queuedRedemption.task_token);
            else restoreQueueTask();
            break;
        case 'restart-redeem':
            restartRedeemFlow();
            break;
        case 'back-redeem':
            backToStep1('redeem');
            focusElementLater(document.getElementById('email'));
            break;
        case 'go-warranty':
            await goToWarrantyFromSuccess();
            break;
        case 'copy-warranty-code':
            await copyWarrantyCode(decodeActionValue(actionButton.dataset.code));
            break;
        case 'one-click-replace':
            await oneClickReplace(
                decodeActionValue(actionButton.dataset.code),
                decodeActionValue(actionButton.dataset.email),
                actionButton
            );
            break;
        case 'enable-device-auth':
            await enableUserDeviceAuth(
                Number(actionButton.dataset.teamId),
                decodeActionValue(actionButton.dataset.code),
                decodeActionValue(actionButton.dataset.email),
                actionButton
            );
            break;
        default:
            break;
    }
}

function seatStatusLabel(status) {
    if (status === 'available') return '有空位';
    if (status === 'full') return '已满';
    return '暂不可用';
}

function renderSeatGroupCard(group, includeReleaseData = true) {
    const status = escapeHtml(group.status || 'unavailable');
    const release = group.next_release_at
        ? `<div class="seat-group-release"${includeReleaseData ? ` data-release-at="${escapeHtml(group.next_release_at || '')}" data-release-count="${Number(group.scheduled_releases || 0)}"` : ''}>${Number(group.scheduled_releases || 0)} 席已排期 · 最近释放：${escapeHtml(formatDateTime(group.next_release_at))}</div>`
        : '';
    const reserved = Number(group.unredeemed || 0) > 0
        ? `<div class="seat-group-reserved">另有 ${Number(group.unredeemed)} 席已被其他卡预留</div>`
        : '';
    return `
        <article class="seat-group-card seat-group-${status}">
            <div class="seat-group-title"><strong>${escapeHtml(group.label || '车位组')}</strong><span>${group.seat_type === 'warranty' ? '质保车位' : '普通车位'}</span></div>
            <div class="seat-group-count"><strong>${Number(group.available || 0)}</strong><span>可新兑换 / 共 ${Number(group.capacity || 0)}</span></div>
            ${reserved}
            <div class="seat-group-state">${seatStatusLabel(group.status)}</div>
            ${release}
        </article>
    `;
}

function renderSeatTrack(groups) {
    if (!groups.length) return '<div class="seat-overview-empty">暂无正在运营的车位组</div>';
    const cards = groups.map(group => renderSeatGroupCard(group, true)).join('');
    const cloneCards = groups.length > 2
        ? groups.map(group => renderSeatGroupCard(group, false)).join('')
        : '';
    const loopingClass = groups.length > 2 ? ' is-looping' : '';
    return `<div class="seat-group-track${loopingClass}">${cards}${cloneCards}</div>`;
}

function formatPublicClaimTime(value) {
    // Public timestamps without an offset are Beijing time, regardless of the browser's timezone.
    const timestamp = typeof value === 'string' && /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(value)
        ? `${value.replace(' ', 'T')}+08:00` : value;
    const date = new Date(timestamp);
    if (!value || Number.isNaN(date.getTime())) return { short: '时间待更新', full: '' };
    const parts = new Intl.DateTimeFormat('en-GB', {
        timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    }).formatToParts(date);
    const fields = Object.fromEntries(parts.map(part => [part.type, part.value]));
    const short = `${fields.month}-${fields.day} ${fields.hour}:${fields.minute}`;
    return { short, full: `${fields.year}-${short}:${fields.second}（北京时间）`, timestamp: date.getTime() };
}

function showVerifiedCardInfo(data) {
    const form = document.getElementById('verifyForm');
    if (!form) return;
    form.querySelector('.redeem-verified-card')?.remove();
    const product = data.product || {};
    const details = [
        ['商品', product.name || 'Team 商品'],
        ['交付方式', data.delivery_mode === 'json' ? '成品 JSON 下载' : '邮箱邀请'],
        ...(data.asset_preview?.email ? [['绑定账号', data.asset_preview.email]] : []),
        ...(product.fixed_expires_at ? [['统一到期', formatDateTime(product.fixed_expires_at)]] : product.valid_hours_after_redeem ? [['有效时长', `${product.valid_hours_after_redeem} 小时`]] : []),
        ...(product.has_warranty ? [['质保', product.warranty_hours ? `${product.warranty_hours} 小时` : '有质保']] : []),
    ];
    const card = document.createElement('section');
    card.className = 'redeem-verified-card';
    card.setAttribute('aria-live', 'polite');
    card.innerHTML = `<div class="redeem-verified-card-title"><i data-lucide="badge-check"></i><strong>卡密信息已核对</strong></div><div class="redeem-verified-card-grid">${details.map(([label, value]) => `<div><span>${escapeHtml(label)}</span><b>${escapeHtml(value)}</b></div>`).join('')}</div>`;
    form.insertBefore(card, form.querySelector('#verifyBtn'));
    window.lucide?.createIcons();
}

function publicClaimSignature(activity) {
    return JSON.stringify(activity.map(item => [item.kind, item.seat_type, item.masked_code, item.occurred_at]));
}

function initPublicClaimScroller(track = document.getElementById('publicClaimFeedTrack')) {
    if (!track || track.claimScroller) return track?.claimScroller;
    const viewport = track.closest('.le-code-feed-viewport');
    const source = track.querySelector('.public-claim-feed-source');
    if (!viewport || !source) return null;
    if (!track.dataset.signature && track.dataset.initialActivity) {
        try { track.dataset.signature = publicClaimSignature(JSON.parse(track.dataset.initialActivity)); }
        catch (_) { /* A later overview event supplies a validated activity list. */ }
        delete track.dataset.initialActivity;
    }
    source.querySelectorAll('time').forEach(node => {
        const time = formatPublicClaimTime(node.dateTime);
        node.textContent = time.short;
        node.title = time.full;
    });
    const motion = window.matchMedia('(prefers-reduced-motion: reduce)');
    const pauses = new Set();
    const pixelsPerSecond = 22;
    let frame = 0, lastTime = null, position = 0, cycleHeight = 0, touchTimer = 0;
    let rowCount = 0;
    const stop = () => {
        cancelAnimationFrame(frame);
        frame = 0;
        lastTime = null;
    };
    const step = now => {
        if (lastTime !== null) position = (position + Math.min(now - lastTime, 100) * pixelsPerSecond / 1000) % cycleHeight;
        viewport.scrollTop = position;
        lastTime = now;
        frame = requestAnimationFrame(step);
    };
    const resume = () => {
        stop();
        const canScroll = rowCount > 0 && cycleHeight > 0 && !motion.matches;
        viewport.classList.toggle('is-looping', canScroll);
        viewport.classList.toggle('is-paused', pauses.size > 0);
        if (!canScroll || pauses.size || document.hidden) return;
        position = viewport.scrollTop % cycleHeight;
        frame = requestAnimationFrame(step);
    };
    const pause = (reason, active) => {
        if (active) pauses.add(reason);
        else pauses.delete(reason);
        resume();
    };
    const rebuild = (reset = false) => {
        stop();
        const previousHeight = cycleHeight;
        const previousPosition = viewport.scrollTop;
        rowCount = source.querySelectorAll('.le-code-feed-row').length;
        cycleHeight = rowCount ? source.getBoundingClientRect().height : 0;
        const copies = !motion.matches && cycleHeight > 0
            ? Math.ceil(viewport.clientHeight / cycleHeight) + 1 : 0;
        const clones = Array.from(track.querySelectorAll('.public-claim-feed-copy'));
        clones.slice(copies).forEach(node => node.remove());
        for (let i = clones.length; i < copies; i++) {
            const clone = source.cloneNode(true);
            clone.className = 'public-claim-feed-copy';
            clone.removeAttribute('aria-live');
            clone.setAttribute('aria-hidden', 'true');
            clone.inert = true;
            track.appendChild(clone);
        }
        // Preserve the same row and fractional position when the responsive row height changes.
        position = reset ? 0 : previousHeight ? previousPosition / previousHeight * cycleHeight : previousPosition;
        viewport.scrollTop = cycleHeight ? position % cycleHeight : 0;
        resume();
    };
    viewport.addEventListener('pointerenter', event => { if (event.pointerType !== 'touch') pause('hover', true); });
    viewport.addEventListener('pointerleave', () => pause('hover', false));
    viewport.addEventListener('focusin', () => pause('focus', true));
    viewport.addEventListener('focusout', event => {
        if (!viewport.contains(event.relatedTarget)) pause('focus', false);
    });
    viewport.addEventListener('pointerdown', event => {
        if (event.pointerType !== 'touch') return;
        clearTimeout(touchTimer);
        pause('touch', true);
    }, { passive: true });
    const finishTouch = event => {
        if (event.pointerType !== 'touch') return;
        clearTimeout(touchTimer);
        touchTimer = window.setTimeout(() => pause('touch', false), 4000);
    };
    viewport.addEventListener('pointerup', finishTouch, { passive: true });
    viewport.addEventListener('pointercancel', finishTouch, { passive: true });
    document.addEventListener('visibilitychange', resume);
    document.addEventListener('public:tab-change', resume);
    motion.addEventListener('change', () => rebuild());
    if (window.ResizeObserver) {
        const observer = new ResizeObserver(() => rebuild());
        observer.observe(viewport);
        observer.observe(source);
    } else window.addEventListener('resize', () => rebuild());
    track.claimScroller = {
        replace(html) {
            stop();
            track.querySelectorAll('.public-claim-feed-copy').forEach(node => node.remove());
            source.innerHTML = html;
            rebuild(true);
        },
    };
    rebuild();
    return track.claimScroller;
}

function renderPublicClaimFeed(items) {
    const track = document.getElementById('publicClaimFeedTrack');
    if (!track) return;
    const activity = Array.isArray(items) ? items.filter(item => item && ['json', 'seat'].includes(item.kind)).slice(0, 20) : [];
    const signature = publicClaimSignature(activity);
    if (track.dataset.signature === signature) return;
    track.dataset.signature = signature;
    const scroller = initPublicClaimScroller(track);
    if (!activity.length) {
        scroller?.replace('<div class="le-code-feed-empty">暂无领取记录</div>');
        return;
    }
    // The original business records stay unique. Only aria-hidden presentation copies repeat.
    scroller?.replace(activity.map(item => {
        const isJson = item.kind === 'json';
        const kind = `${isJson ? 'JSON' : '席位'} · ${item.seat_type === 'premium' ? '高级' : '标准'}`;
        const status = isJson ? 'downloaded' : 'redeemed';
        const time = formatPublicClaimTime(item.occurred_at);
        return `<div class="le-code-feed-row"><span class="public-claim-type${isJson ? ' is-json' : ''}">${kind}</span><code title="${escapeHtml(item.masked_code || '****')}">${escapeHtml(item.masked_code || '****')}</code><span class="le-code-status le-code-status-${status}">${isJson ? '已下载' : '已兑换'}</span><time datetime="${escapeHtml(item.occurred_at || '')}" title="${escapeHtml(time.full)}">${escapeHtml(time.short)}</time></div>`;
    }).join(''));
}

function renderPublicJsonInventory(inventory) {
    ['standard', 'premium'].forEach(kind => {
        const value = inventory?.[`${kind}_available`];
        const ready = inventory?.status === 'ready' && typeof value === 'number' && Number.isFinite(value) && value >= 0;
        document.querySelectorAll(`[data-json-${kind}-available]`).forEach(node => {
            node.textContent = ready ? String(Math.floor(value)) : '—';
            if (ready) node.removeAttribute('aria-label');
            else node.setAttribute('aria-label', '库存更新中');
            const metric = node.closest('.public-inventory-metric');
            metric?.classList.toggle('is-unavailable', !ready);
            metric?.classList.toggle('is-empty', ready && value === 0);
            const unit = metric?.querySelector('[data-json-unit]');
            if (unit) unit.hidden = !ready;
        });
    });
}

function renderSeatOverview(data) {
    if (!data || typeof data !== 'object') return;
    renderSeatSyncStatus(data.sync);
    renderPublicJsonInventory(data.json_inventory);
    const available = Number(data.available_seats || 0);
    [
        ['[data-seat-standard-available]', data.standard_available_seats],
        ['[data-seat-premium-available]', data.premium_available_seats],
    ].forEach(([selector, value]) => {
        const node = document.querySelector(selector);
        if (!node) return;
        const ready = typeof value === 'number' && Number.isFinite(value) && value >= 0;
        const count = ready ? Math.floor(value) : null;
        node.textContent = ready ? String(count) : '—';
        if (ready) node.removeAttribute('aria-label');
        else node.setAttribute('aria-label', '席位更新中');
        const item = node.closest('.public-inventory-metric');
        item?.classList.toggle('is-empty', ready && count === 0);
        item?.classList.toggle('is-unavailable', !ready);
        const unit = item?.querySelector('[data-seat-unit]');
        if (unit) unit.hidden = !ready;
    });
    const summary = document.querySelector('[data-seat-summary]');
    if (summary) summary.textContent = available > 0 ? `当前有 ${available} 个可新兑换席位` : (data.next_release_at ? '当前无可新兑换席位' : '当前无可新兑换席位');
    document.querySelectorAll('[data-seat-release-type]').forEach(node => {
        node.dataset.releaseAt = data[`${node.dataset.seatReleaseType}_next_release_at`] || '';
        renderPublicRelease(node);
    });
    renderPublicClaimFeed(data.claim_activity);
    const grid = document.getElementById('seatGroupGrid');
    if (!grid) return;
    const groups = Array.isArray(data.groups) ? data.groups : [];
    grid.dataset.groupCount = String(groups.length);
    grid.className = `seat-group-grid seat-group-count-${groups.length}`;
    grid.classList.add('is-refreshing');
    grid.innerHTML = renderSeatTrack(groups);
    const updatedAt = document.getElementById('seatOverviewUpdatedAt');
    if (updatedAt) updatedAt.textContent = data.sync?.last_success_at ? `官方核验 ${formatDateTime(data.sync.last_success_at)}` : '等待官方核验';
    requestAnimationFrame(() => grid.classList.remove('is-refreshing'));
}

function renderSeatSyncStatus(sync, disconnected = false) {
    const state = disconnected ? 'disconnected' : sync?.status || 'unverified';
    const labels = {synced:'席位已核验',failed:'同步异常',stale:'同步延迟',unverified:'等待核验',disconnected:'连接恢复中'};
    const last = sync?.last_success_at;
    document.querySelectorAll('[data-seat-sync-status]').forEach(node => {
        node.dataset.syncState = state;
        node.textContent = labels[state] || labels.unverified;
        node.title = last ? `最近核验：${formatDateTime(last)}` : labels[state] || labels.unverified;
    });
}

async function refreshSeatOverview() {
    if (!document.querySelector('.seat-overview')) return;
    if (document.visibilityState === 'hidden') return;
    try {
        const response = await fetch('/seat-overview', { cache: 'no-store', headers: { 'Accept': 'application/json' } });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '车位概览更新失败');
        renderSeatOverview(data);
    } catch (error) {
        renderSeatSyncStatus(null, true);
        renderPublicJsonInventory(null);
        console.warn('车位概览更新失败', error);
    }
}

function startSeatOverviewPolling() {
    if (seatOverviewSource) seatOverviewSource.close();
    if (!window.EventSource) return;
    seatOverviewSource = new EventSource('/seat-overview/events');
    seatOverviewSource.addEventListener('error', () => {
        renderSeatSyncStatus(null, true);
        renderPublicJsonInventory(null);
        // SSE 断线时退回低频单次刷新；不使用高频轮询。
        window.setTimeout(() => { if (document.visibilityState === 'visible') void refreshSeatOverview(); }, 15000);
    });
    seatOverviewSource.addEventListener('seat-overview', event => {
        try { renderSeatOverview(JSON.parse(event.data)); }
        catch (error) { console.warn('车位事件解析失败', error); }
    });
}

function formatSeatReleaseNodes() {
    document.querySelectorAll('[data-release-at]').forEach(node => {
        if (node.hasAttribute('data-seat-release-type') || node.id === 'seatOverviewNextRelease' || node.id === 'focusReleaseTime') {
            renderPublicRelease(node);
            return;
        }
        const value = String(node.dataset.releaseAt || '').trim();
        if (!value) return;
        const formatted = formatDateTime(value);
        if (node.id === 'seatOverviewNextRelease') {
            node.textContent = formatted;
        } else {
            const count = Number(node.dataset.releaseCount || 0);
            node.textContent = count > 0 ? `${count} 席已排期 · 最近释放：${formatted}` : `最近释放：${formatted}`;
        }
    });
}

function handleTopTabKeydown(event) {
    const tabs = [
        document.getElementById('tabRedeem'),
        document.getElementById('tabWarranty')
    ].filter(Boolean);

    const currentIndex = tabs.indexOf(event.currentTarget);
    if (currentIndex === -1) return;

    let nextIndex = null;
    if (event.key === 'ArrowRight') nextIndex = (currentIndex + 1) % tabs.length;
    if (event.key === 'ArrowLeft') nextIndex = (currentIndex - 1 + tabs.length) % tabs.length;
    if (event.key === 'Home') nextIndex = 0;
    if (event.key === 'End') nextIndex = tabs.length - 1;

    if (nextIndex === null) return;

    event.preventDefault();
    const nextTab = tabs[nextIndex];
    switchTopTab(nextTab.dataset.tab);
    nextTab.focus();
}

document.addEventListener('DOMContentLoaded', () => {
    const tabRedeem = document.getElementById('tabRedeem');
    const tabWarranty = document.getElementById('tabWarranty');
    const warrantyForm = document.getElementById('warrantyForm');
    const resetCodeVerification = event => {
        if (event.type === 'change' && verifiedDeliveryMode && currentCode === event.target.value.trim()) return;
        if (window.warrantyRedemption?.reset() === false) return;
        verifiedDeliveryMode = '';
        verifiedProduct = null;
        const group = document.getElementById('inviteEmailGroup');
        if (group) { group.hidden = true; group.style.display = 'none'; }
        const email = document.getElementById('email');
        if (email) email.disabled = true;
        const button = document.getElementById('verifyBtn');
        if (button) button.innerHTML = '<i data-lucide="shield-check"></i> 验证卡密';
        window.lucide?.createIcons();
    };
    document.getElementById('code')?.addEventListener('input', resetCodeVerification);
    document.getElementById('code')?.addEventListener('change', resetCodeVerification);

    if (tabRedeem) {
        tabRedeem.addEventListener('click', () => switchTopTab('redeem'));
        tabRedeem.addEventListener('keydown', handleTopTabKeydown);
    }
    if (tabWarranty) {
        tabWarranty.addEventListener('click', () => switchTopTab('warranty'));
        const tabRefresh = document.getElementById('tabRefresh');
        if (tabRefresh) tabRefresh.addEventListener('click', () => switchTopTab('refresh'));
        tabWarranty.addEventListener('keydown', handleTopTabKeydown);
    }
    if (warrantyForm) {
        warrantyForm.addEventListener('submit', async (event) => {
            event.preventDefault();
            await checkWarranty();
        });
    }

    document.addEventListener('click', (event) => {
        void handleDynamicActionClick(event);
    });

    const requestedTab = new URLSearchParams(window.location.search).get('tab');
    switchTopTab(['redeem', 'warranty', 'refresh'].includes(requestedTab) ? requestedTab : 'redeem');
    setWarrantyResultVisible(false);
    initAnnouncementCarousel();
    if (document.querySelector('.seat-overview')) {
        initSeatLightRays();
        initPublicClaimScroller();
        formatSeatReleaseNodes();
        startSeatOverviewPolling();
    }
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
            if (document.querySelector('.seat-overview')) void refreshSeatOverview();
            void pollRedemptionStatus();
        }
    });
    window.addEventListener('resize', () => {
        const activeTab = document.querySelector('.top-tab.active');
        updateTabIndicator(activeTab);
    });
    if (!showLinkedDownload()) restoreQueueTask();
});

// 统一兑换入口：先验证卡密，再按卡密快照进入邮箱邀请或 JSON 领取流程。
document.getElementById('verifyForm').addEventListener('submit', async (e) => {
    e.preventDefault();

    const emailField = document.getElementById('email');
    const email = emailField.disabled ? '' : emailField.value.trim();
    const code = document.getElementById('code').value.trim();
    const verifyBtn = document.getElementById('verifyBtn');

    if (verifiedDeliveryMode === 'multi_account' && window.warrantyRedemption?.active) {
        if (window.warrantyRedemption.matchesCode(code)) {
            await window.warrantyRedemption.submit();
            return;
        }
        if (!window.warrantyRedemption.reset()) return;
    }

    if (!code) {
        showToast('请输入兑换码', 'error');
        return;
    }
    if (verifiedDeliveryMode === 'invite' && !email) {
        showToast('请输入接收邮箱', 'error');
        return;
    }
    if (turnstileEnabled() && !getTurnstileToken('redeemTurnstile')) return;

    currentCode = code;
    currentEmail = email;

    verifyBtn.disabled = true;
    verifyBtn.innerHTML = '<i data-lucide="loader-circle" class="spinning"></i> 正在处理...';
    if (window.lucide) lucide.createIcons();

    try {
        if (!verifiedDeliveryMode) {
            const { verifyCardWithTerms } = await import(`/static/js/redemption-terms.mjs?v=${encodeURIComponent(window.__ASSET_VERSION__ || '')}`);
            const response = await verifyCardWithTerms(code, { turnstile_token: getTurnstileToken('redeemTurnstile') || null });
            if (!response) return;
            const { text, data } = await parseJsonResponse(response);
            if (!data) throw new Error('服务器响应格式错误');
            if (!response.ok || !data.success || !data.valid) {
                showErrorResult(getFriendlyRedeemErrorMessage(data.detail ?? data.error ?? data.reason ?? text, response.status));
                return;
            }
            if (document.getElementById('code').value.trim() !== code) return;
            if (data.warranty?.redemption_policy === 'multi_account') {
                if (!window.warrantyRedemption || !data.warranty_session_token) throw new Error('质保兑换页面尚未就绪，请刷新后重新验证。');
                window.warrantyRedemption.adopt(data, code);
                return;
            }
            verifiedDeliveryMode = data.delivery_mode || 'invite';
            verifiedProduct = data.product || null;
            showVerifiedCardInfo(data);
            if (verifiedDeliveryMode === 'json') {
                if (data.redownload === true) {
                    showJsonSuccessResult(data);
                    return;
                }
                // Verification only identifies the product and its bound
                // account. Keep the user on the verification step so the
                // JSON product details can be reviewed before the separate
                // confirmation and delivery request is submitted.
                showToast('卡密验证通过，请核对卡密信息后点击“领取成品 JSON”', 'success');
                return;
            }
            const emailGroup = document.getElementById('inviteEmailGroup');
            if (emailGroup) {
                emailGroup.hidden = false;
                emailGroup.style.display = '';
            }
            document.getElementById('email').disabled = false;
            verifyBtn.innerHTML = '<i data-lucide="send"></i> 确认邮箱并兑换';
            if (window.lucide) lucide.createIcons();
            document.getElementById('email')?.focus();
            showToast('卡密有效，请填写接收邮箱', 'success');
            return;
        }
        await confirmRedeem(null);
    } catch (error) {
        showErrorResult(getFriendlyRedeemErrorMessage(error?.message || '网络错误，请稍后重试'));
    } finally {
        verifyBtn.disabled = false;
        if (verifiedDeliveryMode === 'multi_account') {
            window.warrantyRedemption?.render();
        } else if (verifiedDeliveryMode === 'invite') {
            verifyBtn.innerHTML = '<i data-lucide="send"></i> 确认邮箱并兑换';
        } else if (verifiedDeliveryMode === 'json') {
            verifyBtn.innerHTML = '<i data-lucide="download"></i> 领取成品 JSON';
        } else {
            verifyBtn.innerHTML = '<i data-lucide="shield-check"></i> 验证卡密';
        }
        if (window.lucide) lucide.createIcons();
        resetTurnstile('redeemTurnstile');
    }
});

// 确认兑换
async function confirmRedeem(teamId) {
    if (isRedeeming) return;
    if (hasPendingQueueTask()) { await restoreQueueTask(); return; }
    const turnstileToken = getTurnstileToken('redeemTurnstile');
    if (turnstileEnabled() && !turnstileToken) return;
    isRedeeming = true;

    try {
        if (verifiedDeliveryMode !== 'json') {
            const { inviteEmailError } = await import('/static/js/email-validation.mjs?v=3.7.1');
            const emailError = inviteEmailError(currentEmail);
            if (emailError) {
                showToast(emailError, 'error');
                document.getElementById('email')?.focus();
                return;
            }
        }
        const subject={email:currentEmail || null,code:currentCode,team_id:teamId};
        const previewResponse=await fetch('/redeem/confirmation',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(subject)});
        const confirmation=await previewResponse.json();
        if(!previewResponse.ok) throw new Error(getFriendlyRedeemErrorMessage(confirmation.detail || '无法核对兑换信息', previewResponse.status));
        if(!window.customerConfirm) throw new Error('确认窗口尚未加载，请刷新后重试');
        if(!(await window.customerConfirm(confirmation))) return;
        queuedRedemption={status:'submitting',confirmation_token:confirmation.confirmation_token};
        try { sessionStorage.setItem(queueStorageKey, JSON.stringify({confirmation_token:confirmation.confirmation_token})); } catch (_) {}
        showQueueProgress({status:'submitting', message:'正在提交已确认的兑换请求'});
        const response = await fetch('/redeem/confirm', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                ...subject,
                confirmation_token:confirmation.confirmation_token,
                accepted:true,
                turnstile_token: turnstileToken || null
            })
        });

        const { text, data } = await parseJsonResponse(response);
        if (!response.ok && response.status >= 400 && response.status < 500) {
            forgetQueueTask();
            showErrorResult(getFriendlyRedeemErrorMessage(data?.detail || data?.error || text, response.status));
            return;
        }
        if (!data || response.status >= 500) throw new Error('服务器响应尚未确认，正在核对任务');

        if (response.ok && (data.task_token || data.success)) {
            if (data.task_token) {
                applyQueueState(data);
                connectQueueTask(data.task_token);
                return;
            }
            forgetQueueTask();
            if (data.delivery_mode === 'json') showJsonSuccessResult(data);
            else showSuccessResult(data);
            void refreshSeatOverview();
            return;
        }

        forgetQueueTask();
        const rawError = (data.detail ?? data.error ?? data.message ?? data.reason) || text;
        const errorMessage = getFriendlyRedeemErrorMessage(rawError, response.status);
        showErrorResult(errorMessage);
    } catch (error) {
        let submitted = queuedRedemption;
        try { submitted = submitted || JSON.parse(sessionStorage.getItem(queueStorageKey) || 'null'); } catch (_) {}
        if (submitted?.confirmation_token && !submitted.task_token) {
            showQueueProgress({status:'disconnected',message:'连接中断，正在核对已提交的请求。请勿重复兑换。'});
            await restoreQueueTask();
            return;
        }
        const errorMessage = getFriendlyRedeemErrorMessage(error?.message || '');
        showErrorResult(errorMessage || '网络错误，请稍后重试');
    } finally {
        isRedeeming = false;
        resetTurnstile('redeemTurnstile');
    }
}

function hasPendingQueueTask() {
    return queuedRedemption && ['submitting','queued','processing','disconnected','needs_review'].includes(queuedRedemption.status);
}

function queueIsFinal(state) { return ['completed','failed','cancelled'].includes(state); }

function stopQueueConnection() {
    stopQueueStream?.(); stopQueueStream=null; queueGeneration++;
}

function forgetQueueTask() {
    stopQueueStream?.(); stopQueueStream=null; queueGeneration++;
    queuedRedemption=null;
    try { sessionStorage.removeItem(queueStorageKey); } catch (_) {}
}

function saveQueueTask(data) {
    queuedRedemption={...(queuedRedemption?.task_token===data.task_token ? queuedRedemption : {}),...data};
    try { sessionStorage.setItem(queueStorageKey,JSON.stringify({task_token:data.task_token})); } catch (_) {}
}

function showQueueProgress(data) {
    if (!document.getElementById('redemptionQueueCard')) {
        renderStepResult(`<div class="result-card redemption-queue-card" id="redemptionQueueCard">
            <div class="queue-heading"><div class="queue-symbol" aria-hidden="true"><i data-lucide="clock-3"></i></div><div><span class="queue-kicker">兑换进度</span><h3 id="redemptionQueueTitle">兑换处理中</h3></div></div>
            <p id="redemptionQueueMessage" role="status"></p>
            <div class="redemption-queue-progress"><progress id="redemptionQueueProgress" max="1" aria-label="兑换执行进度"></progress></div>
            <ol class="redemption-queue-steps" aria-label="兑换步骤"><li class="is-done">已确认</li><li id="queueStepWaiting">排队等候</li><li id="queueStepRunning">处理兑换</li><li>查看结果</li></ol>
            <p class="redemption-queue-meta" id="redemptionQueueMeta"></p>
            <p class="redemption-queue-note">请求已受理后，即使刷新页面也会继续处理。</p>
            <div class="result-card-actions"><button type="button" class="btn btn-secondary" data-action="cancel-redemption" id="cancelRedemptionButton" hidden>取消排队</button><button type="button" class="btn btn-secondary" data-action="reconnect-redemption" id="reconnectRedemptionButton" hidden>重新连接</button><button type="button" class="btn btn-secondary" id="queueReturnForm" hidden>返回核对</button></div>
        </div>`);
    }
    const state=data.status || 'queued';
    document.getElementById('redemptionQueueTitle').textContent=({submitting:'正在提交兑换',queued:'正在排队',processing:'正在处理兑换',needs_review:'兑换结果待核对',disconnected:'正在核对任务状态'})[state] || '正在处理兑换';
    document.getElementById('redemptionQueueMessage').textContent=state==='queued'
        ? `您正在排队中，前面还有 ${Number(data.ahead_count)||0} 个兑换任务（含正在处理的任务）。系统按顺序逐一处理，请稍候。`
        : data.message || '正在确认兑换结果，请稍候。';
    const meta=[];
    if (data.queue_number) meta.push(`任务 #${data.queue_number}`);
    if (state==='queued') meta.push(`排队第 ${Number(data.position)||Number(data.ahead_count)+1||1} 位`,`同时处理 ${Number(data.max_running)||1} 个兑换`);
    document.getElementById('redemptionQueueMeta').textContent=meta.join(' · ');
    const bar=document.getElementById('redemptionQueueProgress');
    if (state==='processing' || state==='submitting') bar.removeAttribute('value'); else bar.value=0;
    document.getElementById('queueStepWaiting').className=state==='queued'?'is-current':state==='processing'?'is-done':'';
    document.getElementById('queueStepRunning').className=state==='processing'?'is-current':'';
    const cancel=document.getElementById('cancelRedemptionButton');cancel.hidden=!(data.can_cancel || state==='queued');cancel.disabled=queueActionBusy;
    document.getElementById('reconnectRedemptionButton').hidden=!['disconnected','needs_review'].includes(state);
    const back=document.getElementById('queueReturnForm');
    back.hidden=!['disconnected','needs_review'].includes(state);
    back.onclick=()=>{backToStep1('redeem');focusElementLater(document.getElementById('code'));};
}

function applyQueueState(data) {
    const token=data.task_token || queuedRedemption?.task_token;
    if (!token) return;
    const previous=queuedRedemption?.task_token===token ? queuedRedemption : null;
    // HTTP cancellation/status responses and SSE can arrive in either order.
    // Final results never return to a waiting view, and processing cannot rewind.
    if (previous && (queueIsFinal(previous.status) || previous.status==='processing' && data.status==='queued'
        || previous.status==='needs_review' && ['queued','processing'].includes(data.status))) return;
    data={...previous,...data,task_token:token};
    saveQueueTask(data);
    if (queueIsFinal(data.status) || data.status==='needs_review') stopQueueConnection();
    if (data.status==='completed') {
        const result=data.result || {};
        if (result.delivery_mode==='json') showJsonSuccessResult(result); else showSuccessResult(result);
        void refreshSeatOverview();
    } else if (data.status==='failed') {
        showErrorResult(getFriendlyRedeemErrorMessage(
            data.message || data.result?.error || '兑换未完成，请核对任务结果。',
            data.upstream_status_code || (data.error_code ? 409 : 0)
        ));
    } else if (data.status==='cancelled') {
        renderStepResult('<div class="result-card"><h3>已取消排队</h3><p>此任务尚未执行兑换，卡密没有因此被消耗。</p><div class="result-card-actions"><button type="button" class="btn btn-primary" data-action="restart-redeem">返回兑换</button></div></div>');
    } else showQueueProgress(data);
}

async function connectQueueTask(token) {
    if (queuedRedemption?.task_token===token && queueIsFinal(queuedRedemption.status)) return;
    stopQueueConnection();const own=queueGeneration;
    const current=()=>own===queueGeneration && queuedRedemption?.task_token===token && !queueIsFinal(queuedRedemption.status);
    try {
        const {watchTaskStream}=await import('/static/js/task-stream.js');
        if (!current()) return;
        stopQueueStream=watchTaskStream(`/redeem/tasks/${encodeURIComponent(token)}/events`,{
            onSnapshot(data){if(current())applyQueueState({...data,task_token:token});},
            onConnection(state){if(current()&&state==='reconnecting')showQueueProgress({...queuedRedemption,status:'disconnected',message:'连接中断，正在重新连接；已受理的任务会继续执行。'});},
            onError(error){if(current())showQueueProgress({...queuedRedemption,status:'disconnected',message:error.message || '暂时无法读取任务状态，请重新连接。'});}
        });
    } catch(error) {if(current())showQueueProgress({...queuedRedemption,status:'disconnected',message:'暂时无法连接任务，请重新连接。'});}
}

async function restoreQueueTask() {
    let saved=queuedRedemption;
    try {saved=saved || JSON.parse(sessionStorage.getItem(queueStorageKey)||'null');} catch (_) {}
    if (!saved) return;
    if(saved.task_token && /^[a-f0-9]{64}$/.test(saved.task_token)) {
        // BFCache retains the rendered final result. A cold reload has only its
        // proof token and fetches the authoritative result again.
        if(queueIsFinal(saved.status))return;
        queuedRedemption={...saved,status:saved.status || 'disconnected'};
        showQueueProgress({...queuedRedemption,status:'disconnected',message:'正在恢复本次兑换进度'});
        connectQueueTask(saved.task_token);return;
    }
    if(!saved.confirmation_token) return;
    stopQueueConnection();const own=queueGeneration;
    queuedRedemption={...saved,status:'disconnected'};
    showQueueProgress({...queuedRedemption,message:'正在核对刚才提交的兑换请求'});
    try {
        const response=await fetch('/redeem/tasks/lookup',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({confirmation_token:saved.confirmation_token}),cache:'no-store',signal:AbortSignal.timeout(30000)});
        const data=await response.json().catch(()=>({}));
        if(own!==queueGeneration)return;
        if(response.status===404){
            forgetQueueTask();
            showErrorResult('尚未查到已受理的兑换任务，请返回核对卡密后重试。系统没有自动重复提交兑换。');
            return;
        }
        if(!response.ok)throw new Error(data.detail || '暂时无法核对任务，可稍后重新连接或返回核对。');
        if(!/^[a-f0-9]{64}$/.test(data.task_token || ''))throw new Error('任务查询凭证不完整，请重新连接核对。');
        applyQueueState(data);connectQueueTask(data.task_token);
    } catch(error) {
        if(own===queueGeneration)showQueueProgress({...queuedRedemption,status:'disconnected',message:error.message || '暂时无法核对任务，请重新连接。'});
    }
}

async function cancelQueueTask() {
    if(queueActionBusy || !queuedRedemption?.task_token || queuedRedemption.status!=='queued')return;
    const token=queuedRedemption.task_token;
    queueActionBusy=true;showQueueProgress(queuedRedemption);
    try{
        const response=await fetch(`/redeem/tasks/${encodeURIComponent(token)}/cancel`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}',signal:AbortSignal.timeout(30000)});
        const data=await response.json();
        if(queuedRedemption?.task_token!==token || queueIsFinal(queuedRedemption.status))return;
        if(!response.ok)throw new Error(data.detail || '任务可能已经开始，请重新连接核对');
        applyQueueState({...data,task_token:token});
    }catch(error){if(queuedRedemption?.task_token===token && !queueIsFinal(queuedRedemption.status))showToast(error.message,'warning');}
    finally{queueActionBusy=false;if(queuedRedemption?.task_token===token && queuedRedemption.status==='queued')showQueueProgress(queuedRedemption);}
}

async function downloadJsonHere(button) {
    if(button.disabled)return;
    const original=button.innerHTML, status=button.closest('.result-card')?.querySelector('.download-inline-status');
    const repeatable = /^\/redeem\/delivery\/[A-Za-z0-9_.-]+$/.test(button.dataset.downloadUrl || '');
    button.disabled=true;
    try{
        if(!window.downloadJsonInPlace)throw new Error('下载组件尚未加载，请稍后再试');
        const sent=await window.downloadJsonInPlace(button.dataset.downloadUrl,{trigger:button,onState(state){if(status)status.textContent=({preparing:'正在核对下载文件',confirming:'请在确认窗口核对账号',downloading:'正在下载文件',completed:'文件已发送，请查看浏览器下载记录',cancelled:'已取消下载'})[state]||'';}});
        if(sent){
            button.innerHTML=repeatable?'<i data-lucide="download"></i> 再次下载 JSON':'<i data-lucide="check"></i> 已下载 JSON';
            button.dataset.downloaded='true';
            if(status && repeatable)status.textContent='文件已发送，可继续下载此卡密绑定的同一账号。每次下载都会记录。';
        }
    }catch(error){if(status)status.textContent=error.message||'下载未完成，请核对浏览器下载记录';}
    finally{
        if(repeatable || !button.dataset.downloaded)button.disabled=false;
        if(!button.dataset.downloaded)button.innerHTML=original;
        if(!button.disabled && button.isConnected)button.focus({preventScroll:true});
        window.lucide?.createIcons();
    }
}

function showLinkedDownload() {
    const url=new URLSearchParams(location.hash.slice(1)).get('download');
    if(!url || !/^\/(redeem\/delivery|refresh\/download)\/[A-Za-z0-9_.-]+$/.test(url))return false;
    renderStepResult(`<div class="result-card result-success json-result-card"><div class="result-card-header"><span class="result-icon success" aria-hidden="true"><i data-lucide="file-json"></i></span><div class="result-card-heading"><span class="queue-kicker">账号文件</span><div class="result-title">下载账号 JSON</div><div class="result-message">点击下载后，先核对账号与文件信息。</div></div></div><div class="result-card-actions"><button type="button" class="btn btn-primary" data-action="download-json" data-download-url="${escapeHtml(url)}"><i data-lucide="download"></i> 下载 JSON</button><button type="button" class="btn btn-secondary" data-action="restart-redeem">返回兑换</button></div><p class="download-inline-status" role="status"></p></div>`);
    history.replaceState(null,'',location.pathname+location.search);
    return true;
}

window.addEventListener('pagehide',stopQueueConnection);
window.addEventListener('pageshow',event=>{if(event.persisted)void restoreQueueTask();});

function showJsonSuccessResult(data) {
    const productName = data.product?.name || verifiedProduct?.name || 'JSON 账号';
    const expiry = data.code_valid_until || '';
    const existing = data.redownload === true;
    renderStepResult(`
        <div class="result-card result-success json-result-card">
            <div class="result-card-header">
                <span class="result-icon success"><i data-lucide="download"></i></span>
                <div class="result-card-heading"><span class="queue-kicker">${existing ? '原卡密账号' : '领取完成'}</span>
                <div class="result-title">${existing ? '重新下载账号 JSON' : 'JSON 账号领取成功'}</div>
                <div class="result-message">${escapeHtml(data.message || (existing ? '已找到这张卡密原来领取的账号。' : `${productName} 已准备好`))}</div>
                </div>
            </div>
            ${renderResultDetails([
                { label: '商品', value: productName },
                ...(data.asset_preview?.email ? [{ label: '绑定账号', value: data.asset_preview.email }] : []),
                { label: '交付方式', value: 'JSON 账号' },
                { label: '有效期', value: expiry ? formatDateTime(expiry) : '按商品规则' }
            ])}
            <div class="result-inline-note"><strong>此入口仅对应已绑定账号。</strong> 下载入口过期后，需要订单所属账号重新登录取回，或联系购卡渠道。每次下载都会记录。</div>
            <div class="result-card-actions">
                <button class="btn btn-primary" type="button" data-action="download-json" data-download-url="${escapeHtml(data.download_url || '')}"><i data-lucide="download"></i> 下载 JSON</button>
                <button type="button" class="btn btn-secondary" data-action="restart-redeem"><i data-lucide="refresh-cw"></i> 再次兑换</button>
            </div>
            <p class="download-inline-status" role="status"></p>
        </div>
    `);
}

// 显示邮箱邀请成功结果
function showSuccessResult(data) {
    const teamInfo = data.team_info || {};
    startRedemptionStatusPolling(data.status_token || '');
    const timezone = data.timezone || teamInfo.timezone || '';
    const codeValidUntil = data.code_valid_until || teamInfo.code_valid_until || '';
    const redeemedEmail = teamInfo.redeemed_email || currentEmail || '-';
    const seatTypeLabel = teamInfo.seat_type_label
        || (teamInfo.seat_type === 'premium' ? '高级席位' : '标准席位');
    const permanentLabel = '永久有效';
    const detailsHtml = renderResultDetails([
        { label: 'Team 名称', value: teamInfo.team_name || '-' },
        { label: '兑换邮箱', value: redeemedEmail },
        { label: '席位类型', value: seatTypeLabel },
        { label: '时区', value: timezone }
    ]);
    const timeCardsHtml = renderTimeCards([
        { label: '卡密到期时间', value: codeValidUntil, permanentLabel }
    ], timezone);

    renderStepResult(`
        <div class="result-card result-success">
            <div class="result-card-header">
                <span class="result-icon success"><i data-lucide="check-circle"></i></span>
                <div class="result-title">兑换成功</div>
                <div class="result-message">${escapeHtml(data.message || '您已成功加入 Team')}</div>
            </div>
            ${detailsHtml}
            ${timeCardsHtml}
            <div class="result-inline-note">
                <strong>邀请邮件已发送。</strong> 请前往邮箱查收，并按邮件指引接受邀请。如果 1-5 分钟后仍未收到，也可以前往质保查询进行自助修复。
            </div>
            <div class="result-card-actions">
                <button type="button" class="btn btn-secondary" data-action="go-warranty">
                    <i data-lucide="shield"></i> 前往质保查询 / 自助修复
                </button>
                <button type="button" class="btn btn-primary" data-action="restart-redeem">
                    <i data-lucide="refresh-cw"></i> 再次兑换
                </button>
            </div>
        </div>
    `);
}

// 显示错误结果
function showErrorResult(errorMessage) {
    renderStepResult(`
        <div class="result-card result-error">
            <div class="result-card-header">
                <span class="result-icon error"><i data-lucide="x-circle"></i></span>
                <div class="result-card-heading">
                    <div class="result-title">兑换失败</div>
                    <div class="result-message">${escapeHtml(errorMessage)}</div>
                </div>
            </div>
            <div class="result-card-actions">
                <button type="button" class="btn btn-secondary" data-action="back-redeem">
                    <i data-lucide="arrow-left"></i> 返回重试
                </button>
                <button type="button" class="btn btn-primary" data-action="restart-redeem">
                    <i data-lucide="rotate-ccw"></i> 重新开始
                </button>
            </div>
        </div>
    `);
}

// ========== 质保查询功能 ==========

// 查询质保状态
async function checkWarranty() {
    if (isCheckingWarranty) return;

    const warrantyInput = document.getElementById('warrantyInput');
    const input = warrantyInput ? warrantyInput.value.trim() : '';

    if (!input) {
        showToast('请输入原兑换码', 'error');
        if (warrantyInput) warrantyInput.focus();
        return;
    }
    const turnstileToken = getTurnstileToken('warrantyTurnstile');
    if (turnstileEnabled() && !turnstileToken) return;

    if (input.includes('@')) {
        showToast('请使用原兑换码查询；卡密遗失请联系购卡渠道', 'error');
        return;
    }

    const checkBtn = document.getElementById('checkWarrantyBtn');
    isCheckingWarranty = true;
    setWarrantyResultVisible(false);

    if (checkBtn) {
        checkBtn.disabled = true;
        checkBtn.innerHTML = '<i data-lucide="loader" class="spinning"></i> 查询中...';
        if (window.lucide) lucide.createIcons();
    }

    try {
        const response = await fetch('/warranty/check', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                code: input,
                turnstile_token: turnstileToken || null
            })
        });

        const { text, data } = await parseJsonResponse(response);
        if (!data) {
            throw new Error('服务器响应格式错误');
        }

        if (response.ok && data.success) {
            showWarrantyResult(data);
            return;
        }

        const rawError = (data.error ?? data.detail ?? data.message ?? data.reason) || text;
        const errorMessage = getFriendlyWarrantyErrorMessage(rawError, response.status);
        showToast(errorMessage, 'error');
    } catch (error) {
        const errorMessage = getFriendlyWarrantyErrorMessage(error?.message || '');
        showToast(errorMessage || '网络错误，请稍后重试', 'error');
    } finally {
        isCheckingWarranty = false;
        resetTurnstile('warrantyTurnstile');
        if (checkBtn) {
            checkBtn.disabled = false;
            checkBtn.innerHTML = '<i data-lucide="search-check"></i> 查询质保状态';
            if (window.lucide) lucide.createIcons();
        }
    }
}

// 显示质保查询结果
function showWarrantyResult(data) {
    if ((!data.records || data.records.length === 0) && data.can_reuse) {
        renderWarrantyPanel(`
            <div class="result-card result-info">
                <div class="result-card-header">
                    <span class="result-icon success"><i data-lucide="check-circle"></i></span>
                    <div class="result-title">修复成功</div>
                    <div class="result-message">${escapeHtml(data.message || '系统检测到异常并已自动修复')}</div>
                </div>
                <div class="result-inline-note">
                    <strong>请复制兑换码返回主页重试。</strong>
                    系统已恢复您的可用状态，重新提交一次即可继续兑换。
                </div>
                <div class="inline-code-box">
                    <input type="text" class="inline-code-input" value="${escapeHtml(data.original_code || '')}" readonly>
                    <button type="button" class="btn btn-secondary" data-action="copy-warranty-code" data-code="${encodeActionValue(data.original_code || '')}">
                        <i data-lucide="copy"></i> 复制
                    </button>
                </div>
                <div class="result-card-actions">
                    <button type="button" class="btn btn-primary" data-action="back-redeem">
                        <i data-lucide="arrow-left"></i> 立即返回重兑
                    </button>
                </div>
            </div>
        `);
        return;
    }

    if (!data.records || data.records.length === 0) {
        renderWarrantyPanel(`
            <div class="empty-result">
                <span class="result-icon info"><i data-lucide="info"></i></span>
                <div class="result-title">未找到兑换记录</div>
                <div class="result-message">${escapeHtml(data.message || '未找到相关记录')}</div>
            </div>
        `);
        return;
    }

    const recordsHtml = data.records.map((record) => {
        const canReplace = data.can_reuse === true && !data.manual_review_required && record.has_warranty && record.warranty_valid && record.record_status === 'active';
        const expiryText = record.expires_at || record.warranty_expires_at
            ? formatDateTime(record.expires_at || record.warranty_expires_at)
            : '永久有效';

        return `
            <article class="record-card">
                <div class="record-card-header">
                    <div class="record-code">${escapeHtml(record.code || '-')}</div>
                </div>
                <div class="record-meta-grid">
                    <div class="record-meta-item">
                        <div class="record-meta-label">兑换邮箱</div>
                        <div class="record-meta-value">${escapeHtml(record.email || '尚未兑换')}</div>
                    </div>
                    <div class="record-meta-item">
                        <div class="record-meta-label">席位类型</div>
                        <div class="record-meta-value">${escapeHtml(record.seat_type_label || (record.seat_type === 'premium' ? '高级席位' : '标准席位'))}</div>
                    </div>
                    <div class="record-meta-item">
                        <div class="record-meta-label">兑换时间</div>
                        <div class="record-meta-value">${escapeHtml(formatDateTime(record.used_at))}</div>
                    </div>
                    <div class="record-meta-item">
                        <div class="record-meta-label">到期时间</div>
                        <div class="record-meta-value">${escapeHtml(expiryText)}</div>
                    </div>
                </div>
                ${canReplace ? `
                <div class="record-footer-actions">
                    <button
                        type="button"
                        class="btn btn-primary"
                        data-action="one-click-replace"
                        data-code="${encodeActionValue(record.code || '')}"
                        data-email="${encodeActionValue(record.email || currentEmail || '')}"
                    >
                        <i data-lucide="rotate-cw"></i> 一键换车
                    </button>
                </div>
                ` : ''}
            </article>
        `;
    }).join('');

    const canReuseHtml = data.can_reuse ? `
        <div class="result-inline-note">
            <strong>发现失效 Team，质保可触发。</strong>
            您当前可复制原兑换码重新提交，系统会为您自动匹配新的可用 Team。
            <div class="inline-code-box">
                <input type="text" class="inline-code-input" value="${escapeHtml(data.original_code || '')}" readonly>
                <button type="button" class="btn btn-secondary" data-action="copy-warranty-code" data-code="${encodeActionValue(data.original_code || '')}">
                    <i data-lucide="copy"></i> 复制
                </button>
            </div>
        </div>
    ` : '';

    renderWarrantyPanel(`
        <div class="warranty-view">
            ${data.manual_review_required ? `<div class="result-inline-note">${escapeHtml(data.message || '原记录已保留，请联系管理员核对原订单。')}</div>` : ''}
            <section class="records-section">
                <h3 class="records-section-title">我的兑换记录</h3>
                <div class="records-list">${recordsHtml}</div>
            </section>
            ${canReuseHtml}
            <div class="result-card-actions">
                <button type="button" class="btn btn-secondary" data-action="back-redeem">
                    <i data-lucide="arrow-left"></i> 返回兑换
                </button>
            </div>
        </div>
    `);
}

// 复制质保兑换码
async function copyWarrantyCode(code) {
    try {
        if (navigator.clipboard && window.isSecureContext) {
            await navigator.clipboard.writeText(code);
        } else {
            const textArea = document.createElement('textarea');
            textArea.value = code;
            textArea.style.position = 'fixed';
            textArea.style.opacity = '0';
            document.body.appendChild(textArea);
            textArea.focus();
            textArea.select();
            const copied = document.execCommand('copy');
            document.body.removeChild(textArea);
            if (!copied) throw new Error('copy failed');
        }
        showToast('兑换码已复制到剪贴板', 'success');
    } catch (_) {
        showToast('复制失败，请手动复制', 'error');
    }
}

// 一键换车
async function oneClickReplace(code, email, btn) {
    if (!code || !email) {
        showToast('无法获取完整信息，请手动重试', 'error');
        return;
    }

    if (window.warrantyRedemption?.active && !window.warrantyRedemption.reset()) return;
    verifiedDeliveryMode = '';
    verifiedProduct = null;
    currentEmail = email;
    currentCode = code;

    const emailInput = document.getElementById('email');
    const codeInput = document.getElementById('code');
    if (emailInput) emailInput.value = email;
    if (codeInput) codeInput.value = code;
    if (turnstileEnabled() && !getTurnstileToken('redeemTurnstile', false)) {
        showStep(1);
        switchTopTab('redeem');
        showToast('请先完成兑换区的人机验证，再点击提交', 'info');
        document.getElementById('redeemTurnstile')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
        return;
    }

    const originalContent = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i data-lucide="loader" class="spinning"></i> 处理中...';
        if (window.lucide) lucide.createIcons();
    }

    try {
        showToast('正在为您尝试自动兑换...', 'info');
        await confirmRedeem(null);
    } finally {
        if (btn && document.body.contains(btn)) {
            btn.disabled = false;
            btn.innerHTML = originalContent;
            if (window.lucide) lucide.createIcons();
        }
    }
}

// 页面内部确认框，避免浏览器原生 confirm。
function confirmAction(message, options = {}) {
    return new Promise((resolve) => {
        let overlay = document.getElementById('redeemConfirmOverlay');
        if (!overlay) {
            overlay = document.createElement('div');
            overlay.id = 'redeemConfirmOverlay';
            overlay.className = 'redeem-confirm-overlay';
            overlay.innerHTML = `
                <div class="redeem-confirm-dialog" role="dialog" aria-modal="true" aria-labelledby="redeemConfirmTitle">
                    <h3 id="redeemConfirmTitle">确认操作</h3>
                    <p id="redeemConfirmMessage"></p>
                    <div class="redeem-confirm-actions">
                        <button type="button" id="redeemConfirmCancel">取消</button>
                        <button type="button" id="redeemConfirmOk">确认</button>
                    </div>
                </div>
            `;
            document.body.appendChild(overlay);
        }
        overlay.querySelector('#redeemConfirmMessage').textContent = String(message || '确定执行该操作吗？');
        overlay.querySelector('#redeemConfirmOk').textContent = String(options.okText || '确认');
        overlay.querySelector('#redeemConfirmCancel').textContent = String(options.cancelText || '取消');
        let settled = false;
        const finish = (result) => {
            if (settled) return;
            settled = true;
            overlay.classList.remove('show');
            resolve(result);
        };
        overlay.querySelector('#redeemConfirmOk').onclick = () => finish(true);
        overlay.querySelector('#redeemConfirmCancel').onclick = () => finish(false);
        overlay.onclick = (event) => { if (event.target === overlay) finish(false); };
        overlay.classList.add('show');
        overlay.querySelector('#redeemConfirmOk').focus();
    });
}

// 用户一键开启设备身份验证
async function enableUserDeviceAuth(teamId, code, email, btn) {
    if (!(await confirmAction('确定要在该 Team 中开启设备代码身份验证吗？'))) {
        return;
    }

    const originalContent = btn ? btn.innerHTML : '';
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<i data-lucide="loader" class="spinning"></i> 开启中...';
        if (window.lucide) lucide.createIcons();
    }

    try {
        const response = await fetch('/warranty/enable-device-auth', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                team_id: teamId,
                code,
                email
            })
        });

        const { text, data } = await parseJsonResponse(response);
        if (!data) {
            throw new Error('服务器响应格式错误');
        }

        if (response.ok && data.success) {
            showToast(data.message || '开启成功', 'success');
            await checkWarranty();
            return;
        }

        const rawError = (data.error ?? data.detail ?? data.message ?? data.reason) || text;
        const errorMessage = getFriendlyDeviceAuthErrorMessage(rawError, response.status);
        showToast(errorMessage, 'error');
    } catch (error) {
        const errorMessage = getFriendlyDeviceAuthErrorMessage(error?.message || '');
        showToast(errorMessage || '网络错误，请稍后重试', 'error');
    } finally {
        if (btn && document.body.contains(btn)) {
            btn.disabled = false;
            btn.innerHTML = originalContent;
            if (window.lucide) lucide.createIcons();
        }
    }
}

// 从成功页面跳转到质保查询
async function goToWarrantyFromSuccess() {
    const warrantyInput = document.getElementById('warrantyInput');
    if (warrantyInput) {
        warrantyInput.value = currentCode || '';
    }

    showStep(1);
    switchTopTab('warranty');
    await checkWarranty();
}


// ===== 聚焦模板：直接显示当前席位数量 =====
function leBuildDigits(digitsEl, num) {
    digitsEl.innerHTML = "";
    const count = String(num).length;
    digitsEl.dataset.count = String(count);
    digitsEl.classList.toggle("le-digits-many", count > 2);
    for (let i = 0; i < count; i++) {
        const col = document.createElement("div");
        col.className = "le-digit-col";
        const strip = document.createElement("div");
        strip.className = "le-digit-strip";
        const cell = document.createElement("div");
        cell.className = "le-digit-cell";
        cell.textContent = String(num)[i];
        strip.appendChild(cell);
        col.appendChild(strip);
        digitsEl.appendChild(col);
    }
}

function leSetNumber(digitsEl, num) {
    const ready = num !== null && num !== undefined && num !== '' && Number.isFinite(Number(num)) && Number(num) >= 0;
    const value = ready ? Math.floor(Number(num)) : null;
    const chars = ready ? String(value) : '—';
    digitsEl.dataset.value = chars;
    digitsEl.setAttribute('role', 'img');
    digitsEl.setAttribute('aria-label', ready ? `剩余可兑换席位 ${chars} 个` : '可兑换席位更新中');
    digitsEl.classList.toggle("le-zero", value === 0);
    digitsEl.classList.toggle('le-unavailable', !ready);
    if (!digitsEl.children.length || String(digitsEl.dataset.count || "") !== String(chars.length)) {
        leBuildDigits(digitsEl, chars);
    }
    chars.split("").forEach((ch, i) => {
        const strip = digitsEl.children[i] && digitsEl.children[i].querySelector(".le-digit-strip");
        if (!strip) return;
        strip.querySelector('.le-digit-cell').textContent = ch;
        strip.style.transform = 'none';
    });
}

function renderPublicRelease(node) {
    if (!node) return;
    const time = formatPublicClaimTime(String(node.dataset.releaseAt || '').trim());
    node.classList.toggle('le-empty', !time.full);
    if (!time.full) {
        node.textContent = '暂无释放排期';
        node.removeAttribute('title');
        return;
    }
    node.title = `预计释放：${time.full}`;
    node.textContent = time.timestamp <= Date.now() ? '等待核验释放状态'
        : `${node.id === 'focusReleaseTime' ? '下次预计释放：' : ''}${time.short}`;
}

function leUpdateRelease() {
    document.querySelectorAll('[data-seat-release-type]').forEach(renderPublicRelease);
    renderPublicRelease(document.getElementById('focusReleaseTime'));
    renderPublicRelease(document.getElementById('seatOverviewNextRelease'));
}
if (document.querySelector('.seat-overview')) setInterval(leUpdateRelease, 30000);

function renderFocusSeat(data) {
    if (!data || typeof data !== 'object') return;
    const digitsEl = document.getElementById("leDigits");
    if (!digitsEl) return;
    leSetNumber(digitsEl, data.available_seats);
    const rel = document.getElementById("focusReleaseTime");
    if (rel) {
        rel.dataset.releaseAt = data.next_release_at || "";
        leUpdateRelease();
    }
}

const _baseRenderSeatOverview = renderSeatOverview;
renderSeatOverview = function (data) {
    _baseRenderSeatOverview(data);
    renderFocusSeat(data);
};

(function initFocusSeat() {
    const digitsEl = document.getElementById("leDigits");
    if (!digitsEl) return;
    const ether = document.getElementById("leEther");
    if (ether && typeof window.initLiquidEther === "function") {
        let started = null;
        const visibility = () => {
            if (document.hidden) { started?.stop(); return; }
            if (!started) started = window.initLiquidEther(ether);
            if (!started) { ether.classList.add('le-fallback'); return; }
            started.resize();
            if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) started.start();
            else started.render();
        };
        document.addEventListener('public:tab-change', visibility);
        document.addEventListener('visibilitychange', visibility);
        visibility();
    }
    leSetNumber(digitsEl, digitsEl.dataset.value);
    leUpdateRelease();
    window.addEventListener("resize", () => {
        leSetNumber(digitsEl, digitsEl.dataset.value);
    });
})();
