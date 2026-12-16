/**
 * 运营平台 - 通用 JavaScript
 */

let jsonImportInFlight = false;

function escapeHtml(value) {
    if (value === null || value === undefined) return '';
    return String(value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function extractErrorText(payload) {
    if (payload === null || payload === undefined) return '';
    if (typeof payload === 'string') return payload;

    if (Array.isArray(payload)) {
        return payload
            .map(item => {
                if (!item) return '';
                if (typeof item === 'string') return item;
                if (item.msg !== undefined) return String(item.msg);
                if (item.detail !== undefined) return extractErrorText(item.detail);
                if (item.error !== undefined) return extractErrorText(item.error);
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
        'token refresh failed',
        'validate',
        'jsondecodeerror'
    ];

    return technicalKeywords.some(keyword => lower.includes(keyword));
}

function getFriendlyAdminErrorMessage(rawMessage, statusCode = 0, scene = 'common') {
    const message = normalizeRawErrorMessage(rawMessage);
    const lower = message.toLowerCase();
    const includesAny = (...keywords) => keywords.some(keyword => lower.includes(String(keyword).toLowerCase()));

    if (scene === 'oauth') {
        if (includesAny('state') && includesAny('mismatch', '不匹配', 'invalid')) {
            return '授权回调校验失败，请重新生成授权链接后再试';
        }
        if (includesAny('code_verifier', 'code verifier', 'pkce')) {
            return '授权参数校验失败，请重新生成授权链接后再试';
        }
    }

    if (scene === 'import') {
        if (includesAny('均已在系统中', '已在系统中', 'team_already_exists', 'already exists', 'duplicate team')) {
            return '该 Team 已存在，无需重复导入';
        }
        if (
            includesAny('token_invalidated', 'authentication token has been invalidated') ||
            (
                includesAny('token', 'access token', 'access_token') &&
                includesAny('invalid', 'invalidated', 'expired', '失效', '过期', '已注销')
            )
        ) {
            return 'AT 已失效，请重新登录 ChatGPT 获取新的 AT 后再导入';
        }
        if (includesAny('json') && includesAny('invalid', '格式', '解析')) {
            return '导入文件格式不正确，请检查后重试';
        }
        if (
            includesAny('access_token', 'access token', 'refresh_token', 'refresh token', 'id_token', 'id token', 'session_token', 'session token') &&
            includesAny('invalid', '失效', '过期', '不能为空', 'missing')
        ) {
            return '导入的 Token 信息无效，请检查后重试';
        }
        if (includesAny('邮箱不匹配', 'email mismatch', 'token 邮箱不匹配')) {
            return 'Token 与填写邮箱不一致，请核对后重试';
        }
        if (includesAny('没有关联任何 team', '未发现可导入的 team')) {
            return '该 AT 未关联可导入的 Team 账号';
        }
        if (includesAny('获取账户信息失败') && includesAny('401', 'unauthorized', 'authentication')) {
            return 'AT 无效或已失效，请重新登录 ChatGPT 获取新的 AT 后再导入';
        }
    }

    if (scene === 'member') {
        if (includesAny('owner', '所有者') && includesAny('不可删除', 'cannot', 'forbidden')) {
            return '所有者账号不支持删除';
        }
    }

    if (includesAny('未登录', 'api key 无效', 'unauthorized', 'authentication', 'login required')) {
        return '登录状态已失效，请重新登录后重试';
    }

    // OpenAI 地区封锁: 403 unsupported_country_region_territory / "Country, region, or territory not supported"
    // 错误体里同时含 "type":"request_forbidden"，必须在下面通用 forbidden 判断之前拦截，
    // 否则会被误翻成"没有操作权限"。
    if (includesAny('unsupported_country_region_territory', 'country, region, or territory not supported')) {
        return '当前网络所在地区不被 OpenAI 支持，请配置海外代理后重试';
    }

    if (includesAny('forbidden', 'permission denied', '权限不足', '无权限')) {
        return '您没有该操作权限，请联系管理员';
    }

    if (includesAny('查询太频繁', 'too many requests', 'rate limit') || statusCode === 429) {
        const waitMatch = message.match(/(\d+)\s*秒/);
        if (waitMatch) {
            return `操作过于频繁，请 ${waitMatch[1]} 秒后再试`;
        }
        return '操作过于频繁，请稍后再试';
    }

    if (
        includesAny('token', 'access token', 'refresh token', 'id token', 'session token') &&
        includesAny('invalid', 'expired', 'invalidated', '失效', '过期')
    ) {
        return scene === 'oauth' ? 'Token 无效或已过期，请重新授权后再试' : 'Token 无效或已过期，请刷新后重试';
    }

    if (
        includesAny('value is not a valid email', 'invalid email', 'email address is not valid', '邮箱格式') ||
        (includesAny('field required', 'missing') && includesAny('email'))
    ) {
        return '邮箱格式不正确，请检查后重试';
    }

    if (includesAny('team id', 'team 不存在', '目标 team', 'team not found')) {
        return '目标 Team 不存在或已失效，请刷新后重试';
    }

    if (includesAny('member not found', '成员不存在', '用户不存在')) {
        return '成员不存在或已被移除，请刷新后重试';
    }

    if (includesAny('json') && includesAny('parse', '解析', '格式')) {
        return '数据格式异常，请检查后重试';
    }

    if (includesAny('proxy', 'connection', 'timeout', 'timed out', 'network', '连接', 'dns', 'ssl', 'socket')) {
        return '网络连接异常，请稍后重试';
    }

    if (statusCode === 401 || statusCode === 403) {
        return '登录状态已失效，请重新登录后重试';
    }

    if (statusCode >= 500) {
        return '系统繁忙，请稍后重试';
    }

    if (!message) {
        return statusCode >= 500 ? '系统繁忙，请稍后重试' : '操作失败，请稍后重试';
    }

    if (isTechnicalLogMessage(message)) {
        return statusCode >= 500 ? '系统繁忙，请稍后重试' : '操作失败，请稍后重试';
    }

    return message;
}

// ============================================================
// 管理员个人资料：navbar 头像下拉 + 资料弹窗（昵称 + 头像）
// ============================================================
const ADMIN_PROFILE_API = '/admin/settings/profile';
const ADMIN_AVATAR_MAX_BYTES = 1_400_000;

const adminProfileState = {
    nickname: '',
    avatar: '',
    pendingAvatar: null,
};

function adminProfileInitial(nickname) {
    const trimmed = (nickname || '').trim();
    if (!trimmed) return '管';
    const ch = Array.from(trimmed)[0] || '管';
    // 中文不需要 toUpperCase，避免英文字母 lower 也被吞
    return /[a-zA-Z]/.test(ch) ? ch.toUpperCase() : ch;
}

function applyAdminProfileToUI(profile) {
    adminProfileState.nickname = profile.nickname || '';
    adminProfileState.avatar = profile.avatar || '';

    const navImg = document.getElementById('navbarAvatarImg');
    const navFallback = document.getElementById('navbarAvatarFallback');
    if (navImg && navFallback) {
        if (adminProfileState.avatar) {
            navImg.src = adminProfileState.avatar;
            navImg.hidden = false;
            navFallback.hidden = true;
        } else {
            navImg.hidden = true;
            navImg.removeAttribute('src');
            navFallback.hidden = false;
            navFallback.textContent = adminProfileInitial(adminProfileState.nickname);
        }
    }
    const navName = document.getElementById('navbarAvatarName');
    if (navName) navName.textContent = adminProfileState.nickname || '管理员';
}

function setupNavbarAvatarMenu() {
    const wrap = document.getElementById('navbarAvatarWrap');
    const btn = document.getElementById('navbarAvatarBtn');
    const menu = document.getElementById('navbarAvatarMenu');
    if (!wrap || !btn || !menu) return;

    const closeMenu = () => {
        menu.hidden = true;
        btn.setAttribute('aria-expanded', 'false');
    };
    const openMenu = () => {
        menu.hidden = false;
        btn.setAttribute('aria-expanded', 'true');
    };
    const toggleMenu = (e) => {
        e.stopPropagation();
        if (menu.hidden) openMenu(); else closeMenu();
    };

    btn.addEventListener('click', toggleMenu);

    document.addEventListener('click', (e) => {
        if (menu.hidden) return;
        if (wrap.contains(e.target)) return;
        closeMenu();
    });
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && !menu.hidden) closeMenu();
    });

    // 菜单项点击后自动关菜单
    menu.querySelectorAll('.navbar-avatar-menu-item').forEach((item) => {
        item.addEventListener('click', () => closeMenu());
    });
}

async function fetchAdminProfile() {
    try {
        const resp = await fetch(ADMIN_PROFILE_API, { credentials: 'same-origin' });
        const data = await resp.json();
        if (resp.ok && data.success) {
            applyAdminProfileToUI({ nickname: data.nickname || '', avatar: data.avatar || '' });
        }
    } catch (error) {
        console.warn('加载个人资料失败', error);
    }
}

function setProfileModalPreview(dataUrl, nickname) {
    const img = document.getElementById('profileAvatarPreview');
    const fallback = document.getElementById('profileAvatarFallback');
    if (!img || !fallback) return;
    if (dataUrl) {
        img.src = dataUrl;
        img.hidden = false;
        fallback.hidden = true;
    } else {
        img.hidden = true;
        img.removeAttribute('src');
        fallback.hidden = false;
        fallback.textContent = adminProfileInitial(nickname);
    }
}

function openProfileModal() {
    if (typeof showModal !== 'function') return;
    const nicknameInput = document.getElementById('profileNickname');
    if (nicknameInput) nicknameInput.value = adminProfileState.nickname || '';
    adminProfileState.pendingAvatar = null;
    setProfileModalPreview(adminProfileState.avatar, adminProfileState.nickname);
    showModal('profileModal');
}

async function resizeImageToAvatarDataUrl(file, size = 256, quality = 0.86) {
    const url = URL.createObjectURL(file);
    try {
        const img = await new Promise((resolve, reject) => {
            const i = new Image();
            i.onload = () => resolve(i);
            i.onerror = reject;
            i.src = url;
        });
        const canvas = document.createElement('canvas');
        canvas.width = size;
        canvas.height = size;
        const ctx = canvas.getContext('2d');
        // 从中心做正方形裁切
        const min = Math.min(img.naturalWidth, img.naturalHeight);
        const sx = (img.naturalWidth - min) / 2;
        const sy = (img.naturalHeight - min) / 2;
        ctx.fillStyle = '#ffffff';
        ctx.fillRect(0, 0, size, size);
        ctx.drawImage(img, sx, sy, min, min, 0, 0, size, size);
        // 优先尝试 jpeg 压缩，超阈值时降级
        let dataUrl = canvas.toDataURL('image/jpeg', quality);
        if (dataUrl.length > ADMIN_AVATAR_MAX_BYTES) {
            dataUrl = canvas.toDataURL('image/jpeg', 0.7);
        }
        if (dataUrl.length > ADMIN_AVATAR_MAX_BYTES) {
            // 降到 192x192
            canvas.width = 192;
            canvas.height = 192;
            const ctx2 = canvas.getContext('2d');
            ctx2.fillStyle = '#ffffff';
            ctx2.fillRect(0, 0, 192, 192);
            ctx2.drawImage(img, sx, sy, min, min, 0, 0, 192, 192);
            dataUrl = canvas.toDataURL('image/jpeg', 0.7);
        }
        return dataUrl;
    } finally {
        URL.revokeObjectURL(url);
    }
}

function setupProfileModal() {
    const pickBtn = document.getElementById('profileAvatarPickBtn');
    const clearBtn = document.getElementById('profileAvatarClearBtn');
    const fileInput = document.getElementById('profileAvatarInput');
    const saveBtn = document.getElementById('profileSaveBtn');
    const nicknameInput = document.getElementById('profileNickname');
    if (!pickBtn || !clearBtn || !fileInput || !saveBtn || !nicknameInput) return;

    pickBtn.addEventListener('click', () => fileInput.click());

    fileInput.addEventListener('change', async (e) => {
        const file = e.target.files && e.target.files[0];
        if (!file) return;
        if (!file.type.startsWith('image/')) {
            showToast('请选择图片文件', 'warning');
            fileInput.value = '';
            return;
        }
        try {
            const dataUrl = await resizeImageToAvatarDataUrl(file);
            adminProfileState.pendingAvatar = dataUrl;
            setProfileModalPreview(dataUrl, nicknameInput.value);
        } catch (error) {
            console.error('压缩头像失败', error);
            showToast('图片处理失败，请换一张试试', 'error');
        } finally {
            fileInput.value = '';
        }
    });

    clearBtn.addEventListener('click', () => {
        adminProfileState.pendingAvatar = '';
        setProfileModalPreview('', nicknameInput.value);
    });

    nicknameInput.addEventListener('input', () => {
        // 实时刷新 fallback 字母
        const previewImg = document.getElementById('profileAvatarPreview');
        if (previewImg && previewImg.hidden) {
            const fallback = document.getElementById('profileAvatarFallback');
            if (fallback) fallback.textContent = adminProfileInitial(nicknameInput.value);
        }
    });

    saveBtn.addEventListener('click', async () => {
        const nickname = (nicknameInput.value || '').trim().slice(0, 32);
        const avatar = adminProfileState.pendingAvatar !== null
            ? adminProfileState.pendingAvatar
            : adminProfileState.avatar;
        saveBtn.disabled = true;
        try {
            const resp = await fetch(ADMIN_PROFILE_API, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                credentials: 'same-origin',
                body: JSON.stringify({ nickname, avatar }),
            });
            const data = await resp.json();
            if (!resp.ok || !data.success) {
                throw new Error(data.error || '保存失败');
            }
            applyAdminProfileToUI({ nickname: data.nickname || '', avatar: data.avatar || '' });
            showToast('个人资料已保存', 'success');
            if (typeof hideModal === 'function') hideModal('profileModal');
        } catch (error) {
            showToast(error.message || '保存失败', 'error');
        } finally {
            saveBtn.disabled = false;
        }
    });
}

function initAdminProfile() {
    const isAdmin = !!document.body?.classList.contains('admin-theme');
    if (!isAdmin) return;
    setupNavbarAvatarMenu();
    setupProfileModal();
    // 用模板已经渲染的初始值刷新一次状态（避免再发一次请求时的闪烁）
    const navName = document.getElementById('navbarAvatarName');
    const initialNickname = navName ? (navName.textContent || '').trim() : '';
    const navImg = document.getElementById('navbarAvatarImg');
    adminProfileState.nickname = initialNickname === '管理员' ? '' : initialNickname;
    adminProfileState.avatar = navImg && !navImg.hidden ? (navImg.getAttribute('src') || '') : '';
}

// 暴露给 base.html inline onclick
window.openProfileModal = openProfileModal;


// Toast 与持久操作反馈函数
let toastTimer = null;
let toastMessageSequence = 0;
const keyedToastItems = new Map();

function hasVisibleModal() {
    return !!document.querySelector('.modal-overlay.show');
}

function syncToastMountTarget() {
    const toast = document.getElementById('toast');
    if (!toast) return;

    if (toast.parentElement !== document.body) {
        document.body.appendChild(toast);
    }

    const hasModal = hasVisibleModal();
    const hasTeamDrawer = !!document.querySelector('.team-drawer.show');
    toast.classList.toggle('toast-over-modal', hasModal);
    document.body.classList.toggle('team-drawer-open', hasTeamDrawer);
}

function showToast(message, type = 'info', options = {}) {
    const typeList = ['success', 'error', 'warning', 'info'];
    const durationMap = { success: 4200, error: 5200, warning: 4200, info: 3000 };
    const iconMap = { success: 'check-circle-2', error: 'x-circle', warning: 'alert-triangle', info: 'info' };
    const titleMap = { success: '操作成功', error: '操作失败', warning: '请注意', info: '提示' };
    const key = options.key ? String(options.key) : null;

    let container = document.getElementById('toastMessageStack');
    if (!container) {
        container = document.createElement('div');
        container.id = 'toastMessageStack';
        container.className = 'toast-message-stack';
        container.setAttribute('aria-live', 'polite');
        container.setAttribute('aria-atomic', 'false');
        document.body.appendChild(container);
    }

    let record = key ? keyedToastItems.get(key) : null;
    if (!record) {
        const item = document.createElement('div');
        item.id = `toast-message-${++toastMessageSequence}`;
        item.innerHTML = `
            <span class="toast-message-icon" aria-hidden="true"><i></i></span>
            <span class="toast-message-body"><strong></strong><span></span></span>
            <button type="button" class="toast-message-close" aria-label="关闭提示">×</button>
        `;
        container.appendChild(item);
        record = { item, timer: null, closed: false, key };
        if (key) keyedToastItems.set(key, record);
        requestAnimationFrame(() => item.classList.add('show'));
    }

    const close = () => {
        if (record.closed) return;
        record.closed = true;
        if (record.timer) window.clearTimeout(record.timer);
        if (record.key && keyedToastItems.get(record.key) === record) keyedToastItems.delete(record.key);
        record.item.classList.remove('show');
        window.setTimeout(() => record.item.remove(), 180);
    };
    const render = (nextMessage, nextType = 'info', nextOptions = {}) => {
        const normalizedType = typeList.includes(nextType) ? nextType : 'info';
        const duration = Number.isFinite(nextOptions.duration)
            ? Math.max(Number(nextOptions.duration), 0)
            : durationMap[normalizedType];
        record.closed = false;
        record.item.className = `toast-message-item ${normalizedType} show`;
        record.item.setAttribute('role', normalizedType === 'error' ? 'alert' : 'status');
        record.item.querySelector('.toast-message-icon').innerHTML = `<i data-lucide="${iconMap[normalizedType]}"></i>`;
        record.item.querySelector('.toast-message-body strong').textContent = String(nextOptions.title || titleMap[normalizedType]);
        record.item.querySelector('.toast-message-body > span').textContent = String(nextMessage || '');
        record.item.querySelector('.toast-message-close').onclick = close;
        if (record.timer) window.clearTimeout(record.timer);
        record.timer = duration > 0 ? window.setTimeout(close, duration) : null;
        if (window.lucide) lucide.createIcons({ attrs: { 'aria-hidden': 'true' } });
        return handle;
    };
    const handle = {
        update(nextMessage, nextType = type, nextOptions = {}) {
            return render(nextMessage, nextType, { ...nextOptions, key });
        },
        close,
    };
    return render(message, type, options);
}

function mountGlobalOverlayNodes() {
    const nodes = document.querySelectorAll('.modal-overlay, #toast');
    nodes.forEach((node) => {
        if (node?.classList.contains('modal-overlay') && node.closest('[data-fast-nav-root]')) {
            node.dataset.agentPageModal = '1';
        }
        if (node && node.parentElement !== document.body) {
            document.body.appendChild(node);
        }
        if (node?.classList.contains('modal-overlay') && !node.hasAttribute('aria-hidden')) {
            updateModalAria(node, node.classList.contains('show'));
        }
    });

    syncToastMountTarget();
}

// 日期格式化函数
function formatDateTime(dateString) {
    if (!dateString) return '-';

    const date = new Date(dateString);
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');
    const hours = String(date.getHours()).padStart(2, '0');
    const minutes = String(date.getMinutes()).padStart(2, '0');

    return `${year}-${month}-${day} ${hours}:${minutes}`;
}

// 登出函数
let logoutInFlight = false;
async function logout(button = null) {
    if (logoutInFlight || !(await confirmAction('确定要登出吗?'))) return;
    logoutInFlight = true;
    setButtonLoading(button, true, '退出中...');

    try {
        const response = await fetch('/auth/logout', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            }
        });

        const parsed = await parseApiResponse(response);
        if (parsed.ok && parsed.data?.success) {
            window.location.href = '/login';
            return;
        }
        throw new Error(parsed.error || '登出失败');
    } catch (error) {
        showToast(error.message || '网络错误', 'error');
    } finally {
        logoutInFlight = false;
        setButtonLoading(button, false);
    }
}

// 管理员操作通用反馈：统一按钮 loading、JSON/HTML/HTTP/超时错误解析。
function setButtonLoading(button, loading, loadingText = '处理中…') {
    if (!button) return;
    if (loading) {
        if (button.dataset.loading === 'true') return;
        button.dataset.loading = 'true';
        button.dataset.originalHtml = button.innerHTML;
        button.dataset.originalMinWidth = button.style.minWidth || '';
        button.style.minWidth = `${Math.ceil(button.getBoundingClientRect().width)}px`;
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
        button.classList.add('is-loading');
        const label = button.querySelector('span:not(.btn-spinner)');
        if (label) {
            label.classList.add('button-loading-label');
            if (loadingText) label.textContent = loadingText;
        } else if (loadingText) {
            const loadingLabel = document.createElement('span');
            loadingLabel.className = 'button-loading-label';
            loadingLabel.textContent = loadingText;
            button.appendChild(loadingLabel);
        }
        const spinner = document.createElement('span');
        spinner.className = 'btn-spinner';
        spinner.setAttribute('aria-hidden', 'true');
        button.prepend(spinner);
    } else {
        button.disabled = false;
        button.removeAttribute('aria-busy');
        button.classList.remove('is-loading');
        if (button.dataset.originalHtml !== undefined) button.innerHTML = button.dataset.originalHtml;
        button.style.minWidth = button.dataset.originalMinWidth || '';
        delete button.dataset.originalHtml;
        delete button.dataset.originalMinWidth;
        delete button.dataset.loading;
        if (window.lucide) lucide.createIcons();
    }
}

async function parseApiResponse(response, errorScene = 'common') {
    const statusCode = response?.status || 0;
    const contentType = response?.headers?.get('content-type') || '';
    let rawText = '';
    try {
        rawText = await response.text();
    } catch (_) {
        rawText = '';
    }

    let data = null;
    if (rawText) {
        try {
            data = JSON.parse(rawText);
        } catch (_) {
            data = null;
        }
    }

    const rawError = data?.error ?? data?.detail ?? data?.message ?? data?.reason
        ?? (!contentType.includes('json') && rawText ? rawText.replace(/<[^>]*>/g, ' ').trim() : '')
        ?? '';
    const htmlError = !contentType.includes('json') && rawText
        ? '服务器返回了 HTML 错误页，请稍后重试'
        : '';
    return {
        ok: Boolean(response?.ok),
        status: statusCode,
        data,
        rawError,
        rawText,
        contentType,
        error: htmlError || getFriendlyAdminErrorMessage(rawError, statusCode, errorScene),
    };
}

async function runAdminAction({
    button = null,
    loadingText = '处理中...',
    request,
    successMessage = '操作成功',
    errorMessage = '操作失败',
    errorScene = 'common',
    reload = false,
    reloadDelay = 900,
    onSuccess = null,
    showError = true,
} = {}) {
    if (typeof request !== 'function') return { success: false, error: '请求未配置' };
    if (button?.disabled) return { success: false, error: '操作正在进行中' };
    setButtonLoading(button, true, loadingText);
    try {
        const result = await request();
        if (result?.success) {
            if (successMessage) showToast(successMessage, 'success');
            if (typeof onSuccess === 'function') await onSuccess(result);
            if (reload) window.setTimeout(() => window.location.reload(), reloadDelay);
        } else {
            const message = getFriendlyAdminErrorMessage(result?.error || errorMessage, result?.status || 0, errorScene);
            if (showError) showToast(message, 'error');
        }
        return result;
    } catch (error) {
        const message = getFriendlyAdminErrorMessage(error?.message || errorMessage, error?.status || 0, errorScene);
        if (showError) showToast(message, 'error');
        return { success: false, error: message };
    } finally {
        setButtonLoading(button, false);
    }
}

async function apiCall(url, options = {}) {
    const timeoutMs = Number(options.timeoutMs || 30000);
    const errorScene = options.errorScene || 'common';
    const controller = options.signal ? null : new AbortController();
    const timer = controller ? window.setTimeout(() => controller.abort(), timeoutMs) : null;
    const fetchOptions = {
        ...options,
        signal: options.signal || controller?.signal,
        headers: {
            'Content-Type': 'application/json',
            ...options.headers
        }
    };
    delete fetchOptions.timeoutMs;
    delete fetchOptions.errorScene;

    try {
        const response = await fetch(url, fetchOptions);
        const parsed = await parseApiResponse(response, errorScene);
        if (!parsed.ok || !parsed.data || typeof parsed.data !== 'object') {
            return { success: false, error: parsed.error || '服务器返回了无效响应', status: parsed.status, data: parsed.data };
        }
        return { success: parsed.data.success !== false, data: parsed.data, status: parsed.status, error: parsed.data.error };
    } catch (error) {
        const timeoutMessage = error?.name === 'AbortError' ? '请求超时，请稍后重试' : (error?.message || '网络连接异常，请稍后重试');
        return { success: false, error: timeoutMessage, status: 0 };
    } finally {
        if (timer) window.clearTimeout(timer);
    }
}

// 确认对话框：使用页面内部模态框，避免浏览器原生 confirm。
function ensureConfirmDialog() {
    let overlay = document.getElementById('globalConfirmOverlay');
    if (overlay) return overlay;
    overlay = document.createElement('div');
    overlay.id = 'globalConfirmOverlay';
    overlay.className = 'modal-overlay';
    overlay.setAttribute('aria-hidden', 'true');
    overlay.innerHTML = `
        <div class="modal" role="dialog" aria-modal="true" aria-labelledby="globalConfirmTitle" tabindex="-1">
            <div class="modal-header">
                <h3 id="globalConfirmTitle">确认操作</h3>
                <button type="button" class="modal-close" aria-label="关闭确认框">&times;</button>
            </div>
            <div class="modal-body">
                <p id="globalConfirmMessage" class="global-confirm-message"></p>
            </div>
            <div class="modal-footer">
                <button type="button" class="btn btn-secondary" id="globalConfirmCancel">取消</button>
                <button type="button" class="btn btn-primary" id="globalConfirmOk">确认</button>
            </div>
        </div>
    `;
    document.body.appendChild(overlay);
    return overlay;
}

function confirmAction(message, options = {}) {
    return new Promise((resolve) => {
        const overlay = ensureConfirmDialog();
        const messageNode = overlay.querySelector('#globalConfirmMessage');
        const okButton = overlay.querySelector('#globalConfirmOk');
        const cancelButton = overlay.querySelector('#globalConfirmCancel');
        const closeButton = overlay.querySelector('.modal-close');
        messageNode.textContent = String(message || '确定执行该操作吗？');
        okButton.textContent = String(options.okText || '确认');
        cancelButton.textContent = String(options.cancelText || '取消');

        let settled = false;
        const finish = (result) => {
            if (settled) return;
            settled = true;
            overlay.classList.remove('show');
            overlay.setAttribute('aria-hidden', 'true');
            document.body.classList.remove('modal-open');
            resolve(result);
        };
        const onKeydown = (event) => {
            if (event.key === 'Escape') finish(false);
        };
        okButton.onclick = () => finish(true);
        cancelButton.onclick = () => finish(false);
        closeButton.onclick = () => finish(false);
        overlay.onclick = (event) => {
            if (event.target === overlay) finish(false);
        };
        document.addEventListener('keydown', onKeydown, { once: true });
        overlay.classList.add('show');
        overlay.setAttribute('aria-hidden', 'false');
        document.body.classList.add('modal-open');
        okButton.focus();
    });
}


function setSingleImportMode(mode = 'quick') {
    const quickSection = document.getElementById('oauthQuickSection');
    const manualSection = document.getElementById('manualTokenSection');
    if (!quickSection || !manualSection) return;

    const isManual = mode === 'manual';
    quickSection.style.display = isManual ? 'none' : 'block';
    manualSection.style.display = isManual ? 'block' : 'none';

    // display:none 不会让带 required 的控件退出 HTML 表单校验。
    // 切换模式时禁用非当前模式的输入，避免隐藏的 AT 字段阻止提交。
    [quickSection, manualSection].forEach((section) => {
        const inactive = section !== (isManual ? manualSection : quickSection);
        section.querySelectorAll('input, textarea, select').forEach((field) => {
            field.disabled = inactive;
        });
    });

    const singleSubmit = document.getElementById('importSingleSubmitBtn');
    if (singleSubmit) singleSubmit.hidden = false;
    const batchSubmit = document.getElementById('importBatchSubmitBtn');
    if (batchSubmit) batchSubmit.hidden = true;
}

function syncResponsiveSidebarMount() {
    const sidebar = document.getElementById('adminSidebar');
    const overlay = document.getElementById('sidebarOverlay');
    const mainContainer = document.querySelector('.main-container');
    const mainContent = document.querySelector('.main-content');
    if (!sidebar || !overlay || !mainContainer || !mainContent) return;

    const isMobileLayout = window.matchMedia('(max-width: 768px)').matches;

    if (isMobileLayout) {
        if (sidebar.parentElement !== document.body) {
            overlay.insertAdjacentElement('afterend', sidebar);
        }
        return;
    }

    if (sidebar.parentElement !== mainContainer) {
        mainContainer.insertBefore(sidebar, mainContent);
    }
}

function prepareFloatingDropdown(menu) {
    if (!menu || !menu.classList.contains('dropdown-menu-floating')) return;

    const wrapper = menu._dropdownWrapper || menu.closest('.dropdown-wrapper');
    if (!wrapper) return;

    menu._dropdownWrapper = wrapper;
    if (menu.parentElement !== document.body) {
        document.body.appendChild(menu);
    }
}

function mountFloatingDropdownsToBody() {
    document.querySelectorAll('.dropdown-menu-floating').forEach((menu) => {
        prepareFloatingDropdown(menu);
    });
}

function positionFloatingDropdown(menu, triggerEl = null) {
    if (!menu || !menu.classList.contains('dropdown-menu-floating')) return;

    prepareFloatingDropdown(menu);

    if (triggerEl) {
        menu._dropdownTrigger = triggerEl;
    }

    const anchor = triggerEl
        || menu._dropdownTrigger
        || menu._dropdownWrapper?.querySelector('.dropdown-toggle')
        || menu._dropdownWrapper;
    if (!anchor) return;

    const anchorRect = anchor.getBoundingClientRect();
    const viewportPadding = 16;
    const menuWidth = Math.min(260, window.innerWidth - viewportPadding * 2);
    const menuHeight = Math.min(menu.scrollHeight || menu.clientHeight || 360, window.innerHeight - viewportPadding * 2);
    const spaceBelow = window.innerHeight - anchorRect.bottom - viewportPadding;
    const openUpward = spaceBelow < Math.min(menuHeight, 260) && anchorRect.top > menuHeight + viewportPadding;

    let left = anchorRect.left;
    if (left + menuWidth + viewportPadding > window.innerWidth) {
        left = Math.max(viewportPadding, anchorRect.right - menuWidth);
    }
    left = Math.max(viewportPadding, Math.min(left, window.innerWidth - menuWidth - viewportPadding));

    menu.style.position = 'fixed';
    menu.style.top = openUpward
        ? `${Math.max(viewportPadding, anchorRect.top - menuHeight - 8)}px`
        : `${Math.min(window.innerHeight - menuHeight - viewportPadding, anchorRect.bottom + 8)}px`;
    menu.style.left = `${left}px`;
    menu.style.right = 'auto';
    menu.style.width = `${menuWidth}px`;
    menu.style.maxHeight = `${menuHeight}px`;
    menu.style.maxWidth = 'calc(100vw - 2rem)';
    menu.dataset.placement = openUpward ? 'top' : 'bottom';
    menu.style.zIndex = '9999';
}

function closeFloatingDropdowns() {
    document.querySelectorAll('.dropdown-menu.show').forEach((menu) => {
        menu.classList.remove('show');
    });
}

// 页面加载完成后执行
document.addEventListener('DOMContentLoaded', function () {
    mountFloatingDropdownsToBody();

    // 检查认证状态
    checkAuthStatus();

    initAdminProfile();
    mountGlobalOverlayNodes();
    syncResponsiveSidebarMount();
    window.addEventListener('resize', syncResponsiveSidebarMount);

    // OAuth 一键导入按钮绑定（避免仅依赖内联 onclick）
    const btnOneClickToken = document.getElementById('btnOneClickToken');
    if (btnOneClickToken) {
        btnOneClickToken.addEventListener('click', () => {
            generateOAuthAuthorizeLink(btnOneClickToken);
        });
    }

    const btnParseOAuthCallback = document.getElementById('btnParseOAuthCallback');
    if (btnParseOAuthCallback) {
        btnParseOAuthCallback.addEventListener('click', () => {
            parseOAuthCallbackAndFill(btnParseOAuthCallback);
        });
    }

    const switchToManualFill = document.getElementById('switchToManualFill');
    if (switchToManualFill) {
        switchToManualFill.addEventListener('click', () => setSingleImportMode('manual'));
    }

    const switchToQuickToken = document.getElementById('switchToQuickToken');
    if (switchToQuickToken) {
        switchToQuickToken.addEventListener('click', () => setSingleImportMode('quick'));
    }

    const chooseJsonFileBtn = document.getElementById('chooseJsonFileBtn');
    const jsonImportFile = document.getElementById('jsonImportFile');
    if (chooseJsonFileBtn && jsonImportFile) {
        chooseJsonFileBtn.addEventListener('click', () => {
            if (jsonImportInFlight) {
                showToast('正在导入，请等待当前任务完成', 'warning');
                return;
            }
            jsonImportFile.click();
        });
        jsonImportFile.addEventListener('change', async () => {
            if (jsonImportInFlight) return;
            const fileNameNode = document.getElementById('jsonImportFileName');
            if (fileNameNode) {
                fileNameNode.textContent = jsonImportFile.files && jsonImportFile.files.length > 0
                    ? `已选择 ${jsonImportFile.files.length} 个文件：${Array.from(jsonImportFile.files).map(f => f.name).join('、')}`
                    : '可多选；支持单对象、对象数组，或 {"teams": [...]} 格式';
            }
            if (jsonImportFile.files && jsonImportFile.files.length > 0) {
                await handleJsonFileImport();
            }
        });
    }

    setSingleImportMode('quick');

    document.querySelectorAll('[data-code-product]').forEach((select) => {
        const help = select.closest('form')?.querySelector('[data-code-product-help]');
        const syncProductHelp = () => {
            const mode = select.selectedOptions?.[0]?.dataset?.deliveryMode === 'json' ? 'json' : 'invite';
            if (help) {
                help.textContent = mode === 'json'
                    ? 'JSON 商品会按生成数量锁定可售 JSON 资产；库存不足时本批不会生成可售卡密。'
                    : '邮箱邀请商品会沿用原有兑换流程；用户兑换时只需填写接收邮箱。';
            }
        };
        select.addEventListener('change', syncProductHelp);
        syncProductHelp();
    });
});

// 检查认证状态
async function checkAuthStatus() {
    // 如果在登录页面,跳过检查
    if (window.location.pathname === '/login') {
        return;
    }

    try {
        const checkedAt = Number(sessionStorage.getItem('adminAuthStatusCheckedAt') || 0);
        if (checkedAt && Date.now() - checkedAt < 60 * 1000) return;
    } catch (_) {
        // 隐私模式或禁用 storage 时继续执行一次检查。
    }

    try {
        const response = await fetch('/auth/status');
        const data = await response.json();

        if (data.authenticated) {
            try { sessionStorage.setItem('adminAuthStatusCheckedAt', String(Date.now())); } catch (_) { /* ignore */ }
        }

        if (!data.authenticated && window.location.pathname.startsWith('/admin')) {
            // 未登录且在管理员页面,跳转到登录页
            window.location.href = '/login';
        }
    } catch (error) {
        console.error('检查认证状态失败:', error);
    }
}

// === 模态框控制逻辑 ===

function getModalDialog(modal) {
    return modal?.querySelector('[role="dialog"], .modal') || null;
}

function rememberModalTrigger(modal) {
    if (!modal) return;
    const active = document.activeElement;
    if (active && active !== document.body && !modal.contains(active)) {
        modal._returnFocus = active;
    }
}

function restoreModalFocus(modal) {
    const trigger = modal?._returnFocus;
    if (trigger && document.contains(trigger) && typeof trigger.focus === 'function') {
        trigger.focus({ preventScroll: true });
    }
    if (modal) modal._returnFocus = null;
}

function resetModalBodyScroll(modal) {
    const body = modal?.querySelector('.modal-body');
    if (body) body.scrollTop = 0;
}

function updateModalAria(modal, isOpen) {
    if (!modal) return;
    modal.setAttribute('aria-hidden', isOpen ? 'false' : 'true');
    const dialog = getModalDialog(modal);
    if (dialog) dialog.setAttribute('aria-hidden', isOpen ? 'false' : 'true');
}

function showModal(modalId) {
    const modal = document.getElementById(modalId);
    if (!modal) return;

    rememberModalTrigger(modal);
    closeFloatingDropdowns();
    document.querySelectorAll('.modal-overlay.show').forEach((openModal) => {
        if (openModal === modal) return;
        // 操作日志抽屉由其专用控制器维护状态，优先触发它已有的关闭按钮。
        const operationLogClose = openModal.classList.contains('operation-log-drawer-overlay')
            ? openModal.querySelector('[data-operation-log-close]')
            : null;
        if (operationLogClose) {
            operationLogClose.click();
            return;
        }
        openModal.classList.remove('show');
        updateModalAria(openModal, false);
        restoreModalFocus(openModal);
    });

    modal.classList.add('show');
    updateModalAria(modal, true);
    resetModalBodyScroll(modal);
    document.body.style.overflow = 'hidden'; // 防止背景滚动
    document.body.classList.add('modal-open');

    const sidebar = document.getElementById('adminSidebar');
    const overlay = document.getElementById('sidebarOverlay');
    if (sidebar) sidebar.classList.remove('open');
    if (overlay) overlay.classList.remove('show');

    if (modalId === 'importTeamModal') {
        setSingleImportMode('quick');
        switchModalTab('importTeamModal', 'singleImport');
    }

    window.requestAnimationFrame(() => {
        const dialog = getModalDialog(modal);
        if (dialog && typeof dialog.focus === 'function') dialog.focus({ preventScroll: true });
    });
    syncToastMountTarget();
}

function resetBatchImportForm() {
    const form = document.getElementById('batchImportForm');
    if (!form) return;

    form.reset();

    const fileInput = document.getElementById('jsonImportFile');
    if (fileInput) {
        fileInput.value = '';
    }

    const fileNameNode = document.getElementById('jsonImportFileName');
    if (fileNameNode) {
        fileNameNode.textContent = '可多选；支持单对象、对象数组，或 {"teams": [...]} 格式';
    }
    const progressContainer = document.getElementById('batchProgressContainer');
    const resultsContainer = document.getElementById('batchResultsContainer');
    const progressBar = document.getElementById('batchProgressBar');
    const progressPercent = document.getElementById('batchProgressPercent');
    const progressStage = document.getElementById('batchProgressStage');
    const successCount = document.getElementById('batchSuccessCount');
    const duplicateCount = document.getElementById('batchDuplicateCount');
    const failedCount = document.getElementById('batchFailedCount');
    const finalSummary = document.getElementById('batchFinalSummary');
    const results = document.getElementById('batchResults');
    if (progressContainer) progressContainer.style.display = 'none';
    if (resultsContainer) resultsContainer.style.display = 'none';
    if (progressBar) progressBar.style.width = '0%';
    if (progressPercent) progressPercent.textContent = '0%';
    if (progressStage) progressStage.textContent = '正在准备...';
    if (successCount) successCount.textContent = '0';
    if (duplicateCount) duplicateCount.textContent = '0';
    if (failedCount) failedCount.textContent = '0';
    if (finalSummary) finalSummary.textContent = '';
    if (results) results.innerHTML = '';
}

function hideModal(modalId) {
    const modal = document.getElementById(modalId);
    if (!modal) return;

    modal.classList.remove('show');
    updateModalAria(modal, false);
    resetModalBodyScroll(modal);
    closeFloatingDropdowns();

    const openModal = document.querySelector('.modal-overlay.show');
    if (!openModal) {
        document.body.style.overflow = '';
        document.body.classList.remove('modal-open');
    }

    if (modalId === 'importTeamModal') {
        resetBatchImportForm();
    }

    restoreModalFocus(modal);
    syncToastMountTarget();
}

function switchModalTab(modalId, tabId) {
    const modal = document.getElementById(modalId);
    if (!modal) return;

    // 切换按钮状态。data-tab 是主依据，兼容旧版 inline onclick。
    const tabs = modal.querySelectorAll('.modal-tab-btn');
    tabs.forEach(tab => {
        const tabTarget = tab.dataset.tab || tab.getAttribute('data-target') || '';
        const inlineTarget = tab.getAttribute('onclick') || '';
        const isActive = tabTarget === tabId || inlineTarget.includes(`'${tabId}'`);
        tab.classList.toggle('active', isActive);
        tab.setAttribute('aria-selected', isActive ? 'true' : 'false');
    });

    // 切换面板显示
    const panels = modal.querySelectorAll('.import-panel, .card-body');
    panels.forEach(panel => {
        panel.style.display = panel.id === tabId ? 'block' : 'none';
    });

    resetModalBodyScroll(modal);
    const singleSubmit = document.getElementById('importSingleSubmitBtn');
    const batchSubmit = document.getElementById('importBatchSubmitBtn');
    if (modalId === 'importTeamModal') {
        if (singleSubmit) singleSubmit.hidden = tabId !== 'singleImport';
        if (batchSubmit) batchSubmit.hidden = tabId !== 'batchImport';
    }
}

function getOpenModal() {
    return document.querySelector('.modal-overlay.show:not(.operation-log-drawer-overlay)');
}

function closeOpenModalFromEscape() {
    const openModal = getOpenModal();
    if (openModal) {
        hideModal(openModal.id);
        return true;
    }
    return false;
}

document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && closeOpenModalFromEscape()) {
        event.preventDefault();
        event.stopPropagation();
    }
});

document.addEventListener('click', (event) => {
    const overlay = event.target.closest('.modal-overlay.show:not(.operation-log-drawer-overlay)');
    if (overlay && event.target === overlay) {
        hideModal(overlay.id);
    }
});

/**
 * 切换质保时长输入框的显示
 */
function toggleWarrantyDays(checkbox, targetId) {
    const target = document.getElementById(targetId);
    if (target) {
        target.style.display = checkbox.checked ? 'block' : 'none';
    }
}

// === Team 导入逻辑 ===



async function copyTextSilently(text) {
    if (!text) return false;
    try {
        if (navigator.clipboard && window.isSecureContext) {
            await navigator.clipboard.writeText(text);
            return true;
        }
    } catch (err) {
        console.error('silent copy failed:', err);
    }

    try {
        const textArea = document.createElement('textarea');
        textArea.value = text;
        textArea.style.position = 'fixed';
        textArea.style.left = '-9999px';
        textArea.style.top = '0';
        document.body.appendChild(textArea);
        textArea.focus();
        textArea.select();
        const ok = document.execCommand('copy');
        document.body.removeChild(textArea);
        return ok;
    } catch (err) {
        console.error('silent fallback copy failed:', err);
        return false;
    }
}

function unwrapApiPayload(result) {
    if (!result || !result.success) return null;
    const body = result.data || {};
    if (body && typeof body === 'object' && body.data && typeof body.data === 'object') {
        return body.data;
    }
    return body;
}

let oauthDraft = {
    codeVerifier: '',
    state: '',
    clientId: ''
};

let oauthParsedCache = null;
let oauthParsedCacheKey = '';

async function generateOAuthAuthorizeLink(button = null) {
    const form = document.getElementById('singleImportForm');
    if (!form || button?.disabled) return;
    setButtonLoading(button, true, '生成中...');

    const formClientId = form.clientId ? form.clientId.value.trim() : '';
    const defaultClientId = 'app_EMoamEEZ73f0CkXaXp7hrann';
    const clientId = formClientId || defaultClientId;

    showToast('正在生成并复制授权链接...', 'info');

    try {
        const result = await apiCall('/admin/oauth/openai/authorize', {
            method: 'POST',
            body: JSON.stringify({
                client_id: clientId,
                redirect_uri: 'http://localhost:1455/auth/callback'
            })
        });

        if (!result.success) {
            showToast(getFriendlyAdminErrorMessage(result.error || '生成授权链接失败', 0, 'oauth'), 'error');
            return;
        }

        const data = unwrapApiPayload(result) || {};
        oauthDraft.codeVerifier = data.code_verifier || '';
        oauthDraft.state = data.state || '';
        oauthDraft.clientId = data.client_id || clientId;
        oauthParsedCache = null;
        oauthParsedCacheKey = '';

        document.getElementById('oauthAuthorizeUrlOutput').value = data.authorize_url || '';
        if (form.clientId) form.clientId.value = oauthDraft.clientId;

        const authUrl = (data.authorize_url || '').trim();
        if (!authUrl) {
            showToast('授权链接生成失败，请重试', 'error');
            return;
        }

        const copied = await copyTextSilently(authUrl);
        if (copied) {
            showToast('链接已复制，去浏览器登录后粘贴回调', 'success');
        } else {
            showToast('授权链接已生成，请手动复制', 'warning');
        }
    } catch (error) {
        showToast(getFriendlyAdminErrorMessage(error.message || '生成授权链接失败', 0, 'oauth'), 'error');
    } finally {
        setButtonLoading(button, false);
    }
}

async function parseOAuthCallbackData(forceRefresh = false) {
    const callbackText = document.getElementById('oauthCallbackInput').value.trim();
    const form = document.getElementById('singleImportForm');

    if (!callbackText) {
        throw new Error('请先粘贴回调 URL');
    }

    if (!forceRefresh && oauthParsedCache && oauthParsedCacheKey === callbackText) {
        return oauthParsedCache;
    }

    const result = await apiCall('/admin/oauth/openai/parse-callback', {
        method: 'POST',
        body: JSON.stringify({
            callback_text: callbackText,
            code_verifier: oauthDraft.codeVerifier || null,
            expected_state: oauthDraft.state || null,
            client_id: ((form.clientId ? form.clientId.value.trim() : '') || oauthDraft.clientId || 'app_EMoamEEZ73f0CkXaXp7hrann'),
            redirect_uri: 'http://localhost:1455/auth/callback'
        })
    });

    if (!result.success) {
        throw new Error(getFriendlyAdminErrorMessage(result.error || '解析回调失败', 0, 'oauth'));
    }

    const parsed = unwrapApiPayload(result) || {};
    oauthParsedCache = parsed;
    oauthParsedCacheKey = callbackText;
    return parsed;
}

function decodeJwtPayload(token) {
    if (!token || typeof token !== 'string') return null;
    const parts = token.split('.');
    if (parts.length < 2) return null;

    try {
        const base64Url = parts[1];
        const base64 = base64Url.replace(/-/g, '+').replace(/_/g, '/');
        const padded = base64.padEnd(base64.length + (4 - base64.length % 4) % 4, '=');
        const jsonText = decodeURIComponent(escape(window.atob(padded)));
        return JSON.parse(jsonText);
    } catch (error) {
        return null;
    }
}

function toIsoStringWithOffset8(dateObj) {
    if (!(dateObj instanceof Date) || Number.isNaN(dateObj.getTime())) return '';
    const shifted = new Date(dateObj.getTime() + 8 * 60 * 60 * 1000);
    const iso = shifted.toISOString().replace('Z', '+08:00');
    return iso.slice(0, 19) + '+08:00';
}

function normalizeOAuthAccountId(value) {
    const normalized = String(value || '').trim();
    if (!normalized) return '';

    const placeholders = new Set(['default', 'personal', 'none', 'null', 'me', 'self']);
    if (placeholders.has(normalized.toLowerCase())) {
        return '';
    }

    return normalized;
}

function buildOAuthJsonTemplate(parsedData) {
    const accessToken = parsedData.access_token || '';
    const refreshToken = parsedData.refresh_token || '';
    const raw = parsedData.raw || {};
    const idToken = raw.id_token || parsedData.id_token || '';
    const clientId = raw.client_id || parsedData.client_id || '';

    const accessPayload = decodeJwtPayload(accessToken) || {};
    const idPayload = decodeJwtPayload(idToken) || {};
    const accessAuth = accessPayload['https://api.openai.com/auth'] || {};
    const accessProfile = accessPayload['https://api.openai.com/profile'] || {};
    const idAuth = idPayload['https://api.openai.com/auth'] || {};

    const accountId = normalizeOAuthAccountId(
        raw.account_id || parsedData.account_id || accessAuth.chatgpt_account_id || idAuth.chatgpt_account_id || ''
    );
    const email = raw.email || parsedData.email || accessProfile.email || idPayload.email || '';
    const exp = accessPayload.exp ? new Date(accessPayload.exp * 1000) : null;
    const expired = raw.expired || parsedData.expired || (exp ? toIsoStringWithOffset8(exp) : '');

    return {
        access_token: accessToken,
        account_id: accountId,
        client_id: clientId,
        email,
        expired,
        id_token: idToken,
        last_refresh: raw.last_refresh || parsedData.last_refresh || toIsoStringWithOffset8(new Date()),
        refresh_token: refreshToken,
        type: raw.type || parsedData.type || 'codex'
    };
}

async function parseOAuthCallbackAndFill(button = null) {
    const form = document.getElementById('singleImportForm');
    if (button?.disabled) return;
    setButtonLoading(button, true, '解析中...');

    try {
        const data = await parseOAuthCallbackData(true);
        const normalized = buildOAuthJsonTemplate(data);
        if (form.accessToken) form.accessToken.value = normalized.access_token || '';
        if (form.idToken) form.idToken.value = normalized.id_token || '';
        if (form.refreshToken) form.refreshToken.value = normalized.refresh_token || '';
        if (form.clientId) form.clientId.value = data.client_id || normalized.client_id || '';
        if (form.email) form.email.value = normalized.email || '';
        if (form.accountId) form.accountId.value = normalized.account_id || '';

        showToast('已自动填充 Token 信息，请确认后导入', 'success');
    } catch (error) {
        showToast(getFriendlyAdminErrorMessage(error.message || '解析回调失败', 0, 'oauth'), 'error');
    } finally {
        setButtonLoading(button, false);
    }
}


async function handleSingleImport(event) {
    event.preventDefault();
    const form = event.target;
    const accessToken = form.accessToken.value.trim();
    const idToken = form.idToken ? form.idToken.value.trim() : null;
    const refreshToken = form.refreshToken ? form.refreshToken.value.trim() : null;
    const sessionToken = form.sessionToken ? form.sessionToken.value.trim() : null;
    const clientId = form.clientId ? form.clientId.value.trim() : null;
    const email = form.email.value.trim();
    const accountId = form.accountId.value.trim();
    const activeSection = document.getElementById('manualTokenSection')?.style.display !== 'none'
        ? document.getElementById('manualTokenSection')
        : document.getElementById('oauthQuickSection');
    const submitButton = document.getElementById('importSingleSubmitBtn')
        || activeSection?.querySelector('button[type="submit"]')
        || form.querySelector('button[type="submit"]');

    if (!accessToken && !refreshToken && !sessionToken) {
        showToast('Access Token、Refresh Token、Session Token 至少填写一项', 'warning');
        return;
    }

    await runAdminAction({
        button: submitButton,
        loadingText: '导入中...',
        successMessage: '',
        errorMessage: '导入失败',
        errorScene: 'import',
        request: () => apiCall('/admin/teams/import', {
            method: 'POST',
            errorScene: 'import',
            body: JSON.stringify({
                import_type: 'single',
                access_token: accessToken,
                id_token: idToken || null,
                refresh_token: refreshToken || null,
                session_token: sessionToken || null,
                client_id: clientId || null,
                email: email || null,
                account_id: accountId || null
            })
        }),
        onSuccess: async (result) => {
            showToast(result?.data?.message || 'Team 导入成功！', 'success', { duration: 6000 });
            form.reset();
            window.setTimeout(() => window.location.reload(), 1500);
        },
    });
}

async function handleBatchImport(event) {
    event.preventDefault();
    const form = event.target;
    const batchContent = (form.batchContent && form.batchContent.value ? form.batchContent.value.trim() : "");
    const submitButton = document.getElementById('importBatchSubmitBtn')
        || form.querySelector('button[type="submit"]');

    if (!batchContent) {
        showToast('请输入批量导入内容', 'error');
        return;
    }

    // UI 元素
    const progressContainer = document.getElementById('batchProgressContainer');
    const progressBar = document.getElementById('batchProgressBar');
    const progressStage = document.getElementById('batchProgressStage');
    const progressPercent = document.getElementById('batchProgressPercent');
    const successCountEl = document.getElementById('batchSuccessCount');
    const importedCountEl = document.getElementById('batchImportedCount');
    const overwrittenCountEl = document.getElementById('batchOverwrittenCount');
    const duplicateCountEl = document.getElementById('batchDuplicateCount');
    const failedCountEl = document.getElementById('batchFailedCount');
    const resultsContainer = document.getElementById('batchResultsContainer');
    const resultsDiv = document.getElementById('batchResults');
    const finalSummaryEl = document.getElementById('batchFinalSummary');

    // 重置 UI
    progressContainer.style.display = 'block';
    resultsContainer.style.display = 'none';
    progressBar.style.width = '0%';
    progressStage.textContent = '准备导入...';
    progressPercent.textContent = '0%';
    successCountEl.textContent = '0';
    if (importedCountEl) importedCountEl.textContent = '0';
    if (overwrittenCountEl) overwrittenCountEl.textContent = '0';
    if (duplicateCountEl) duplicateCountEl.textContent = '0';
    failedCountEl.textContent = '0';
    resultsDiv.innerHTML = '<table class="data-table"><thead><tr><th>邮箱</th><th>状态</th><th>消息</th></tr></thead><tbody id="batchResultsBody"></tbody></table>';
    const resultsBody = document.getElementById('batchResultsBody');

    submitButton.disabled = true;
    submitButton.textContent = '导入中...';
    let shouldResetBatchForm = false;

    try {
        const response = await fetch('/admin/teams/import', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                import_type: 'batch',
                content: batchContent
            })
        });

        if (!response.ok) {
            const rawBody = await response.text();
            let rawError = '请求失败';
            if (rawBody) {
                try {
                    const errData = JSON.parse(rawBody);
                    rawError = errData?.error ?? errData?.detail ?? errData?.message ?? errData?.reason ?? rawBody;
                } catch (_) {
                    rawError = rawBody;
                }
            }
            throw new Error(getFriendlyAdminErrorMessage(rawError, response.status, 'import'));
        }

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        const processStreamLine = (line) => {
            if (!line || !line.trim()) return;
            try {
                const trimmed = line.trim();
                if (!trimmed.startsWith('{')) return;
                const data = JSON.parse(trimmed);

                if (data.type === 'start') {
                    progressStage.textContent = `读取 ${data.input_total || data.total} 条，去重后导入 ${data.total} 条...`;
                    if (duplicateCountEl) duplicateCountEl.textContent = data.duplicate_count || 0;
                    // 给用户即时反馈，避免看起来一直卡在 0%
                    progressBar.style.width = '5%';
                    progressPercent.textContent = '5%';
                    if (importedCountEl) importedCountEl.textContent = data.imported_count || 0;
                    if (overwrittenCountEl) overwrittenCountEl.textContent = data.overwritten_count || 0;
                } else if (data.type === 'progress') {
                    const percent = Math.round((data.current / data.total) * 100);
                    progressBar.style.width = `${percent}%`;
                    progressPercent.textContent = `${percent}%`;
                    progressStage.textContent = `正在导入 ${data.current}/${data.total}...`;
                    successCountEl.textContent = data.success_count;
                    if (importedCountEl) importedCountEl.textContent = data.imported_count || 0;
                    if (overwrittenCountEl) overwrittenCountEl.textContent = data.overwritten_count || 0;
                    if (duplicateCountEl) duplicateCountEl.textContent = data.duplicate_count || 0;
                    failedCountEl.textContent = data.failed_count;

                    if (data.last_result) {
                        resultsContainer.style.display = 'block';
                        const res = data.last_result;
                        const statusClass = res.success ? 'text-success' : (res.duplicate ? 'text-warning' : 'text-danger');
                        const statusText = res.success ? '成功' : (res.duplicate ? '重复跳过' : '失败');
                        const resultMessage = res.success
                            ? (res.message || '导入成功')
                            : getFriendlyAdminErrorMessage(res.error || '导入失败', 0, 'import');
                        const row = document.createElement('tr');
                        row.innerHTML = `
                            <td>${escapeHtml(res.email)}</td>
                            <td class="${statusClass}">${escapeHtml(statusText)}</td>
                            <td>${escapeHtml(resultMessage)}</td>
                        `;
                        resultsBody.insertBefore(row, resultsBody.firstChild);
                    }
                } else if (data.type === 'finish') {
                    progressStage.textContent = '导入完成';
                    progressBar.style.width = '100%';
                    progressPercent.textContent = '100%';
                    finalSummaryEl.textContent = `读取: ${data.input_total || data.total} | 成功: ${data.success_count} | 重复跳过: ${data.duplicate_count || 0} | 失败: ${data.failed_count}`;
                    if (duplicateCountEl) duplicateCountEl.textContent = data.duplicate_count || 0;

                    if (data.failed_count === 0) {
                        shouldResetBatchForm = true;
                        showToast(data.duplicate_count ? `导入完成，重复跳过 ${data.duplicate_count} 条` : '全部导入成功！', data.duplicate_count ? 'warning' : 'success');
                    } else {
                        showToast(`导入完成，成功 ${data.success_count} 条，重复跳过 ${data.duplicate_count || 0} 条，失败 ${data.failed_count} 条`, 'warning');
                    }

                    if (data.success_count > 0) {
                        setTimeout(() => location.reload(), 3000);
                    }
                } else if (data.type === 'error') {
                    showToast(getFriendlyAdminErrorMessage(data.error || '导入失败', 0, 'import'), 'error');
                }
            } catch (e) {
                console.error('解析流数据失败:', e, line);
            }
        };

        while (true) {
            const { value, done } = await reader.read();
            if (done) {
                // 处理最后一段可能没有 \n 结尾的残余数据
                if (buffer && buffer.trim()) {
                    processStreamLine(buffer);
                }
                break;
            }

            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop() || '';

            for (const line of lines) {
                processStreamLine(line);
            }
        }
    } catch (error) {
        showToast(getFriendlyAdminErrorMessage(error.message || '网络错误', 0, 'import'), 'error');
    } finally {
        if (shouldResetBatchForm) {
            resetBatchImportForm();
        }
        submitButton.disabled = false;
        submitButton.textContent = '批量导入';
    }
}

async function handleJsonFileImport() {
    if (jsonImportInFlight) {
        showToast('正在导入，请等待当前任务完成', 'warning');
        return;
    }
    const fileInput = document.getElementById('jsonImportFile');
    const chooseButton = document.getElementById('chooseJsonFileBtn');
    const form = document.getElementById('batchImportForm');
    const submitButton = document.getElementById('importBatchSubmitBtn')
        || (form ? form.querySelector('button[type="submit"]') : null);

    if (!fileInput || !fileInput.files || fileInput.files.length === 0) {
        showToast('请先选择 JSON 文件', 'error');
        return;
    }

    const files = Array.from(fileInput.files || []);
    let content = '';
    try {
        const merged = [];
        for (const file of files) {
            const parsed = JSON.parse(await file.text());
            if (Array.isArray(parsed)) {
                merged.push(...parsed);
            } else if (parsed && typeof parsed === 'object' && Array.isArray(parsed.teams)) {
                merged.push(...parsed.teams);
            } else if (parsed && typeof parsed === 'object') {
                merged.push(parsed);
            } else {
                throw new Error('unsupported json structure');
            }
        }
        if (merged.length === 0) {
            showToast('所选 JSON 文件中没有可导入的数据', 'error');
            return;
        }
        const seen = new Set();
        const unique = [];
        const valueOf = (item, ...keys) => {
            const sources = [item, item?.metadata, item?.token].filter(Boolean);
            for (const key of keys) for (const source of sources) {
                const value = source?.[key];
                if (value !== undefined && value !== null && String(value).trim()) return String(value).trim();
            }
            return '';
        };
        for (const item of merged) {
            const accountId = valueOf(item, 'account_id', 'chatgpt_account_id').toLowerCase();
            const token = valueOf(item, 'access_token', 'accessToken', 'token', 'refresh_token', 'session_token');
            const identity = accountId ? `account:${accountId}` : `token:${token}`;
            if (seen.has(identity)) continue;
            seen.add(identity);
            unique.push(item);
        }
        if (unique.length < merged.length) showToast(`文件中有 ${merged.length - unique.length} 条重复数据，已自动跳过`, 'info');
        content = JSON.stringify(unique);
    } catch (error) {
        showToast('JSON 文件格式无效', 'error');
        return;
    }

    jsonImportInFlight = true;
    if (chooseButton) chooseButton.disabled = true;
    if (submitButton) {
        submitButton.disabled = true;
        submitButton.textContent = 'JSON 导入中...';
    }

    // UI 元素
    const progressContainer = document.getElementById('batchProgressContainer');
    const progressBar = document.getElementById('batchProgressBar');
    const progressStage = document.getElementById('batchProgressStage');
    const progressPercent = document.getElementById('batchProgressPercent');
    const successCountEl = document.getElementById('batchSuccessCount');
    const importedCountEl = document.getElementById('batchImportedCount');
    const overwrittenCountEl = document.getElementById('batchOverwrittenCount');
    const duplicateCountEl = document.getElementById('batchDuplicateCount');
    const failedCountEl = document.getElementById('batchFailedCount');
    const resultsContainer = document.getElementById('batchResultsContainer');
    const resultsDiv = document.getElementById('batchResults');
    const finalSummaryEl = document.getElementById('batchFinalSummary');

    // 重置 UI
    progressContainer.style.display = 'block';
    resultsContainer.style.display = 'none';
    progressBar.style.width = '0%';
    progressStage.textContent = '准备 JSON 导入...';
    progressPercent.textContent = '0%';
    successCountEl.textContent = '0';
    if (importedCountEl) importedCountEl.textContent = '0';
    if (overwrittenCountEl) overwrittenCountEl.textContent = '0';
    if (duplicateCountEl) duplicateCountEl.textContent = '0';
    failedCountEl.textContent = '0';
    resultsDiv.innerHTML = '<table class="data-table"><thead><tr><th>邮箱</th><th>状态</th><th>消息</th></tr></thead><tbody id="batchResultsBody"></tbody></table>';
    const resultsBody = document.getElementById('batchResultsBody');

    try {
        const response = await fetch('/admin/teams/import', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify({
                import_type: 'json',
                content
            })
        });

        if (!response.ok) {
            const rawBody = await response.text();
            let rawError = '请求失败';
            if (rawBody) {
                try {
                    const errData = JSON.parse(rawBody);
                    rawError = errData?.error ?? errData?.detail ?? errData?.message ?? errData?.reason ?? rawBody;
                } catch (_) {
                    rawError = rawBody;
                }
            }
            throw new Error(getFriendlyAdminErrorMessage(rawError, response.status, 'import'));
        }

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        const processStreamLine = (line) => {
            if (!line || !line.trim()) return;
            try {
                const trimmed = line.trim();
                if (!trimmed.startsWith('{')) return;
                const data = JSON.parse(trimmed);

                if (data.type === 'start') {
                    progressStage.textContent = `读取 ${data.input_total || data.total} 条，去重后导入 ${data.total} 条...`;
                    if (duplicateCountEl) duplicateCountEl.textContent = data.duplicate_count || 0;
                    // 让用户看到实时变化，避免看起来一直 0%
                    progressBar.style.width = '5%';
                    progressPercent.textContent = '5%';
                    if (importedCountEl) importedCountEl.textContent = data.imported_count || 0;
                    if (overwrittenCountEl) overwrittenCountEl.textContent = data.overwritten_count || 0;
                } else if (data.type === 'progress') {
                    const percent = Math.round((data.current / data.total) * 100);
                    progressBar.style.width = `${percent}%`;
                    progressPercent.textContent = `${percent}%`;
                    progressStage.textContent = `正在导入 ${data.current}/${data.total}...`;
                    successCountEl.textContent = data.success_count;
                    if (importedCountEl) importedCountEl.textContent = data.imported_count || 0;
                    if (overwrittenCountEl) overwrittenCountEl.textContent = data.overwritten_count || 0;
                    if (duplicateCountEl) duplicateCountEl.textContent = data.duplicate_count || 0;
                    failedCountEl.textContent = data.failed_count;

                    if (data.last_result) {
                        resultsContainer.style.display = 'block';
                        const res = data.last_result;
                        const statusClass = res.overwritten ? 'text-info' : (res.success ? 'text-success' : (res.duplicate ? 'text-warning' : 'text-danger'));
                        const statusText = res.overwritten ? '覆盖更新' : (res.success ? '新增成功' : (res.duplicate ? '重复跳过' : '失败'));
                        const resultMessage = res.success
                            ? (res.message || '导入成功')
                            : getFriendlyAdminErrorMessage(res.error || '导入失败', 0, 'import');
                        const row = document.createElement('tr');
                        row.innerHTML = `
                            <td>${escapeHtml(res.email)}</td>
                            <td class="${statusClass}">${escapeHtml(statusText)}</td>
                            <td>${escapeHtml(resultMessage)}</td>
                        `;
                        resultsBody.insertBefore(row, resultsBody.firstChild);
                    }
                } else if (data.type === 'finish') {
                    progressStage.textContent = '导入完成';
                    progressBar.style.width = '100%';
                    progressPercent.textContent = '100%';
                    finalSummaryEl.textContent = `读取: ${data.input_total || data.total} | 新增: ${data.imported_count || 0} | 覆盖更新: ${data.overwritten_count || 0} | 重复跳过: ${data.duplicate_count || 0} | 失败: ${data.failed_count}`;
                    if (duplicateCountEl) duplicateCountEl.textContent = data.duplicate_count || 0;
                    if (importedCountEl) importedCountEl.textContent = data.imported_count || 0;
                    if (overwrittenCountEl) overwrittenCountEl.textContent = data.overwritten_count || 0;

                    if (data.failed_count === 0) {
                        showToast(`导入完成：新增 ${data.imported_count || 0} 条，覆盖更新 ${data.overwritten_count || 0} 条，重复跳过 ${data.duplicate_count || 0} 条`, 'success');
                    } else {
                        showToast(`导入完成：新增 ${data.imported_count || 0} 条，覆盖更新 ${data.overwritten_count || 0} 条，重复跳过 ${data.duplicate_count || 0} 条，失败 ${data.failed_count} 条`, 'warning');
                    }

                    setTimeout(() => location.reload(), 1800);
                } else if (data.type === 'error') {
                    showToast(getFriendlyAdminErrorMessage(data.error || '导入失败', 0, 'import'), 'error');
                }
            } catch (e) {
                console.error('解析流数据失败:', e, line);
            }
        };

        while (true) {
            const { value, done } = await reader.read();
            if (done) {
                if (buffer && buffer.trim()) {
                    processStreamLine(buffer);
                }
                break;
            }

            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop() || '';

            for (const line of lines) {
                processStreamLine(line);
            }
        }
    } catch (error) {
        showToast(getFriendlyAdminErrorMessage(error.message || '网络错误', 0, 'import'), 'error');
    } finally {
        jsonImportInFlight = false;
        if (chooseButton) chooseButton.disabled = false;
        if (fileInput) fileInput.value = '';
        if (submitButton) {
            submitButton.disabled = false;
            submitButton.textContent = '批量导入';
        }
    }
}

// === 兑换码生成逻辑 ===

function ensureGenerateCodeResultNodes() {
    const singleGenerateEl = document.getElementById('singleGenerate');
    let singleResultEl = document.getElementById('singleResult');
    let generatedCodeEl = document.getElementById('generatedCode');

    if (singleGenerateEl && !singleResultEl) {
        singleResultEl = document.createElement('div');
        singleResultEl.id = 'singleResult';
        singleResultEl.className = 'result-box';
        singleResultEl.style.display = 'none';
        singleResultEl.innerHTML = `
            <h4>生成成功</h4>
            <div class="code-display">
                <code id="generatedCode"></code>
                <button onclick="copyCode()" class="btn btn-sm btn-secondary">复制</button>
            </div>
        `;
        singleGenerateEl.appendChild(singleResultEl);
        generatedCodeEl = singleResultEl.querySelector('#generatedCode');
    } else if (singleResultEl && !generatedCodeEl) {
        generatedCodeEl = document.createElement('code');
        generatedCodeEl.id = 'generatedCode';

        let codeDisplayEl = singleResultEl.querySelector('.code-display');
        if (!codeDisplayEl) {
            codeDisplayEl = document.createElement('div');
            codeDisplayEl.className = 'code-display';
            singleResultEl.appendChild(codeDisplayEl);
        }
        codeDisplayEl.prepend(generatedCodeEl);
    }

    const batchGenerateEl = document.getElementById('batchGenerate');
    let batchResultEl = document.getElementById('batchResult');
    let batchTotalEl = document.getElementById('batchTotal');
    let batchCodesEl = document.getElementById('batchCodes');

    if (batchGenerateEl && !batchResultEl) {
        batchResultEl = document.createElement('div');
        batchResultEl.id = 'batchResult';
        batchResultEl.className = 'result-box';
        batchResultEl.style.display = 'none';
        batchResultEl.innerHTML = `
            <h4>批量生成成功</h4>
            <p>成功生成 <strong id="batchTotal">0</strong> 个兑换码</p>
            <textarea id="batchCodes" readonly rows="5" class="form-control" style="margin: 10px 0;"></textarea>
            <button onclick="copyBatchCodes()" class="btn btn-sm btn-secondary">复制全部</button>
            <button onclick="downloadCodes()" class="btn btn-sm btn-secondary">下载</button>
        `;
        batchGenerateEl.appendChild(batchResultEl);
        batchTotalEl = batchResultEl.querySelector('#batchTotal');
        batchCodesEl = batchResultEl.querySelector('#batchCodes');
    } else if (batchResultEl) {
        if (!batchTotalEl) {
            batchTotalEl = document.createElement('strong');
            batchTotalEl.id = 'batchTotal';
            batchTotalEl.textContent = '0';
            batchResultEl.prepend(batchTotalEl);
        }
        if (!batchCodesEl) {
            batchCodesEl = document.createElement('textarea');
            batchCodesEl.id = 'batchCodes';
            batchCodesEl.readOnly = true;
            batchCodesEl.rows = 5;
            batchCodesEl.className = 'form-control';
            batchCodesEl.style.margin = '10px 0';
            batchResultEl.appendChild(batchCodesEl);
        }
    }

    return {
        generatedCodeEl,
        singleResultEl,
        batchTotalEl,
        batchCodesEl,
        batchResultEl,
    };
}

let codeGenerationInFlight = false;

function toggleCodeTimingBuffer(form) {
    if (!form) return;
    const mode = form.validityStartMode?.value === 'generation' ? 'generation' : 'redeem';
    const group = form.querySelector('.code-timing-buffer');
    if (group) group.hidden = mode !== 'generation';
}

function readCodeValidityOptions(form) {
    const rawDuration = form.validDuration ? form.validDuration.value.trim() : '';
    const unit = form.validDurationUnit?.value === 'days' ? 'days' : 'hours';
    const mode = form.validityStartMode?.value === 'generation' ? 'generation' : 'redeem';
    const bufferMinutes = Number.parseInt(form.timingBufferMinutes?.value || '0', 10);
    let hours = null;

    if (rawDuration) {
        const duration = Number.parseInt(rawDuration, 10);
        hours = unit === 'days' ? duration * 24 : duration;
        if (!Number.isInteger(duration) || duration < 1 || hours > 8760) {
            showToast('卡密有效时长必须在 1 小时到 365 天之间', 'error');
            return null;
        }
    }

    if (mode === 'generation' && !hours) {
        showToast('选择创建后计时后，必须填写卡密有效时长', 'error');
        form.validDuration?.focus();
        return null;
    }

    if (!Number.isInteger(bufferMinutes) || bufferMinutes < 0 || bufferMinutes > 10080) {
        showToast('计时缓冲必须在 0 到 10080 分钟之间', 'error');
        form.timingBufferMinutes?.focus();
        return null;
    }

    return { mode, hours, bufferMinutes: mode === 'generation' ? bufferMinutes : 0 };
}

function readCodeProductOption(form) {
    const select = form?.querySelector('[data-code-product]');
    const option = select?.selectedOptions?.[0];
    const productId = Number.parseInt(select?.value || '', 10);
    if (!Number.isInteger(productId) || productId < 1) {
        return { productId: null, deliveryMode: 'invite' };
    }
    return {
        productId,
        deliveryMode: option?.dataset?.deliveryMode === 'json' ? 'json' : 'invite',
    };
}

async function generateSingle(event) {
    event.preventDefault();
    if (codeGenerationInFlight) return;

    const form = event.target;
    const submitButton = event.submitter || form.querySelector('button[type="submit"]');
    const customCode = form.customCode.value.trim();
    const expiresDays = form.expiresDays.value;
    const hasWarranty = form.hasWarranty.checked;
    const warrantyDuration = parseInt(form.warrantyDuration?.value || '30');
    const warrantyUnit = form.warrantyUnit?.value === 'hours' ? 'hours' : 'days';
    const validity = readCodeValidityOptions(form);
    if (!validity) return;
    const product = readCodeProductOption(form);
    const data = {
        type: 'single',
        seat_type: form.seatType?.value === 'premium' ? 'premium' : 'standard',
        has_warranty: hasWarranty,
        warranty_days: warrantyUnit === 'days' ? warrantyDuration : Math.ceil(warrantyDuration / 24),
        validity_start_mode: validity.mode,
        timing_buffer_minutes: validity.bufferMinutes,
        product_id: product.productId,
        delivery_mode: product.deliveryMode,
    };
    if (hasWarranty && warrantyUnit === 'hours') data.warranty_hours = warrantyDuration;
    if (validity.hours) data.valid_hours_after_use = validity.hours;
    if (customCode) data.code = customCode;
    if (expiresDays) data.expires_days = parseInt(expiresDays);

    codeGenerationInFlight = true;
    try {
        const result = await runAdminAction({
            button: submitButton,
            loadingText: '生成中...',
            successMessage: '',
            errorMessage: '生成失败',
            request: () => apiCall('/admin/codes/generate', {
                method: 'POST',
                body: JSON.stringify(data)
            })
        });
        if (!result.success) return;

        const { generatedCodeEl, singleResultEl } = ensureGenerateCodeResultNodes();
        const generatedCode = result.data?.code || '';
        if (generatedCodeEl && singleResultEl) {
            generatedCodeEl.textContent = generatedCode;
            singleResultEl.style.display = 'block';
            singleResultEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        } else {
            console.warn('生成兑换码结果区域缺失，已回退为 toast 展示', {
                hasGeneratedCode: !!generatedCodeEl,
                hasSingleResult: !!singleResultEl,
            });
            hideModal('generateCodeModal');
        }
        form.reset();
        toggleCodeTimingBuffer(form);
        showToast(generatedCode ? `兑换码生成成功：${generatedCode}` : '兑换码生成成功', 'success');
        // 保留生成结果，避免短暂显示后自动刷新把兑换码冲掉；用户可手动关闭弹窗或刷新列表。
    } finally {
        codeGenerationInFlight = false;
    }
}

async function generateBatch(event) {
    event.preventDefault();
    if (codeGenerationInFlight) return;

    const form = event.target;
    const submitButton = event.submitter || form.querySelector('button[type="submit"]');
    const count = parseInt(form.count.value);
    const expiresDays = form.expiresDays.value;
    const hasWarranty = form.hasWarranty.checked;
    const warrantyDuration = parseInt(form.warrantyDuration?.value || '30');
    const warrantyUnit = form.warrantyUnit?.value === 'hours' ? 'hours' : 'days';
    const validity = readCodeValidityOptions(form);
    if (!validity) return;
    const product = readCodeProductOption(form);

    if (count < 1 || count > 1000) {
        showToast('生成数量必须在1-1000之间', 'error');
        return;
    }

    const data = {
        type: 'batch',
        count,
        seat_type: form.seatType?.value === 'premium' ? 'premium' : 'standard',
        has_warranty: hasWarranty,
        warranty_days: warrantyUnit === 'days' ? warrantyDuration : Math.ceil(warrantyDuration / 24),
        validity_start_mode: validity.mode,
        timing_buffer_minutes: validity.bufferMinutes,
        product_id: product.productId,
        delivery_mode: product.deliveryMode,
    };
    if (hasWarranty && warrantyUnit === 'hours') data.warranty_hours = warrantyDuration;
    if (validity.hours) data.valid_hours_after_use = validity.hours;
    if (expiresDays) data.expires_days = parseInt(expiresDays);

    codeGenerationInFlight = true;
    try {
        const result = await runAdminAction({
            button: submitButton,
            loadingText: '批量生成中...',
            successMessage: '',
            errorMessage: '生成失败',
            request: () => apiCall('/admin/codes/generate', {
                method: 'POST',
                body: JSON.stringify(data)
            })
        });
        if (!result.success) return;

        const { batchTotalEl, batchCodesEl, batchResultEl } = ensureGenerateCodeResultNodes();
        const total = result.data?.total || 0;
        const codes = Array.isArray(result.data?.codes) ? result.data.codes : [];
        if (batchTotalEl && batchCodesEl && batchResultEl) {
            batchTotalEl.textContent = total;
            batchCodesEl.value = codes.join('\n');
            batchResultEl.style.display = 'block';
        } else {
            console.warn('批量生成结果区域缺失，已回退为 toast 展示', {
                hasBatchTotal: !!batchTotalEl,
                hasBatchCodes: !!batchCodesEl,
                hasBatchResult: !!batchResultEl,
            });
            hideModal('generateCodeModal');
        }
        form.reset();
        toggleCodeTimingBuffer(form);
        showToast(`成功生成 ${total} 个兑换码`, 'success');
        // 批量结果保留在弹窗中，避免自动刷新导致用户看不到刚生成的兑换码。
    } finally {
        codeGenerationInFlight = false;
    }
}

// 统一复制到剪贴板函数
async function copyToClipboard(text) {
    if (!text) return;

    try {
        // 尝试使用 Modern Clipboard API
        if (navigator.clipboard && window.isSecureContext) {
            await navigator.clipboard.writeText(text);
            showToast('已复制到剪贴板', 'success');
            return true;
        }
    } catch (err) {
        console.error('Modern copy failed:', err);
    }

    // Fallback: 使用 textarea 方式
    try {
        const textArea = document.createElement("textarea");
        textArea.value = text;

        // 确保 textarea 不可见且不影响布局
        textArea.style.position = "fixed";
        textArea.style.left = "-9999px";
        textArea.style.top = "0";
        textArea.style.opacity = "0";
        document.body.appendChild(textArea);

        textArea.focus();
        textArea.select();

        const successful = document.execCommand('copy');
        document.body.removeChild(textArea);

        if (successful) {
            showToast('已复制到剪贴板', 'success');
            return true;
        }
    } catch (err) {
        console.error('Fallback copy failed:', err);
    }

    showToast('复制失败', 'error');
    return false;
}

// === 辅助函数 ===

function copyCode(code) {
    // 如果没有传入 code，尝试从生成结果中获取
    if (!code) {
        const generatedCodeEl = document.getElementById('generatedCode');
        code = generatedCodeEl ? generatedCodeEl.textContent : '';
    }

    if (code) {
        copyToClipboard(code);
    } else {
        showToast('无内容可复制', 'error');
    }
}

function copyBatchCodes() {
    const codes = document.getElementById('batchCodes').value;
    copyToClipboard(codes);
}

function downloadCodes() {
    const codes = document.getElementById('batchCodes').value;
    const blob = new Blob([codes], { type: 'text/plain' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `redemption_codes_${new Date().getTime()}.txt`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    showToast('下载成功', 'success');
}
// === 成员管理逻辑 ===

async function viewMembers(teamId, teamEmail = '', teamName = '') {
    window.currentTeamId = teamId;
    const modal = document.getElementById('manageMembersModal');
    if (!modal) return;

    // 设置基本信息：标题必须展示 Team 名称，邮箱作为辅助信息。
    const title = document.getElementById('modalTeamName');
    const email = document.getElementById('modalTeamEmail');
    const displayName = String(teamName || '').trim() || `Team ${teamId}`;
    if (title) title.textContent = `${displayName} · 成员管理`;
    if (email) {
        email.textContent = teamEmail || '';
        email.title = teamEmail || '';
    }

    // 打开模态框
    showModal('manageMembersModal');

    // 加载成员列表
    await loadModalMemberList(teamId);
}

async function loadModalMemberList(teamId) {
    const joinedTableBody = document.getElementById('modalJoinedMembersTableBody');
    const invitedTableBody = document.getElementById('modalInvitedMembersTableBody');

    if (joinedTableBody) joinedTableBody.innerHTML = '<tr><td colspan="4" style="text-align: center; padding: 2rem;">加载中...</td></tr>';
    if (invitedTableBody) invitedTableBody.innerHTML = '<tr><td colspan="4" style="text-align: center; padding: 2rem;">加载中...</td></tr>';

    try {
        const result = await apiCall(`/admin/teams/${teamId}/members/list`);
        if (result.success) {
            const allMembers = result.data.members || [];
            const joinedMembers = allMembers.filter(m => m.status === 'joined');
            const invitedMembers = allMembers.filter(m => m.status === 'invited');

            // 渲染已加入成员
            if (joinedTableBody) {
                if (joinedMembers.length === 0) {
                    joinedTableBody.innerHTML = '<tr><td colspan="4" style="text-align: center; padding: 1.5rem; color: var(--text-muted);">暂无已加入成员</td></tr>';
                } else {
                    joinedTableBody.innerHTML = joinedMembers.map(m => {
                        const isPremium = m.seat_type === 'premium' || m.provider_seat_type === 'prolite';
                        const targetSeatType = isPremium ? 'standard' : 'premium';
                        const targetSeatLabel = isPremium ? '标准席位' : '高级席位';
                        const switchButton = m.user_id ? `
                            <button type="button" onclick='switchMemberSeatType(${escapeHtml(JSON.stringify(teamId))}, ${escapeHtml(JSON.stringify(m.user_id))}, ${escapeHtml(JSON.stringify(m.email))}, ${escapeHtml(JSON.stringify(targetSeatType))}, this)' class="btn btn-sm btn-secondary">
                                <i data-lucide="repeat-2"></i> 转${targetSeatLabel}
                            </button>
                        ` : '';
                        const deleteButton = m.role !== 'account-owner' ? `
                            <button type="button" onclick='deleteMember(${escapeHtml(JSON.stringify(teamId))}, ${escapeHtml(JSON.stringify(m.user_id))}, ${escapeHtml(JSON.stringify(m.email))}, true, this)' class="btn btn-sm btn-danger">
                                <i data-lucide="trash-2"></i> 删除
                            </button>
                        ` : '';
                        const primaryAction = switchButton || '<span class="text-muted">不可操作</span>';
                        const deleteAction = deleteButton || '<span class="member-action-placeholder" aria-hidden="true"></span>';
                        return `
                            <tr>
                                <td class="member-email-cell" data-label="邮箱" title="${escapeHtml(m.email)}">${escapeHtml(m.email)}</td>
                                <td data-label="身份 / 席位">
                                    <div class="member-badge-group">
                                        <span class="role-badge role-${m.role === 'account-owner' ? 'account-owner' : 'member'}">
                                            ${m.role === 'account-owner' ? '所有者' : '成员'}
                                        </span>
                                        <span class="role-badge role-member">${escapeHtml(m.seat_type_label || m.seat_type || '未知')}</span>
                                    </div>
                                </td>
                                <td data-label="加入时间">${formatDateTime(m.added_at)}</td>
                                <td class="member-actions-cell" data-label="操作">
                                    <div class="member-actions">
                                        <span class="member-action-primary">${primaryAction}</span>
                                        <span class="member-action-danger">${deleteAction}</span>
                                    </div>
                                </td>
                            </tr>
                        `;
                    }).join('');
                }
            }

            // 渲染待加入成员
            if (invitedTableBody) {
                if (invitedMembers.length === 0) {
                    invitedTableBody.innerHTML = '<tr><td colspan="4" style="text-align: center; padding: 1.5rem; color: var(--text-muted);">暂无待加入成员</td></tr>';
                } else {
                    invitedTableBody.innerHTML = invitedMembers.map(m => `
                        <tr>
                            <td class="member-email-cell" data-label="邮箱" title="${escapeHtml(m.email)}">${escapeHtml(m.email)}</td>
                            <td data-label="身份 / 席位">
                                <div class="member-badge-group">
                                    <span class="role-badge role-member">成员</span>
                                    <span class="role-badge role-member">${escapeHtml(m.seat_type_label || m.seat_type || '未知')}</span>
                                </div>
                            </td>
                            <td data-label="邀请时间">${formatDateTime(m.added_at)}</td>
                            <td class="member-actions-cell" data-label="操作">
                                <div class="member-actions">
                                    <span class="member-action-primary">
                                        <button type="button" onclick='revokeInvite(${escapeHtml(JSON.stringify(teamId))}, ${escapeHtml(JSON.stringify(m.email))}, true, this)' class="btn btn-sm btn-warning">
                                            <i data-lucide="undo"></i> 撤回
                                        </button>
                                    </span>
                                    <span class="member-action-danger"><span class="member-action-placeholder" aria-hidden="true"></span></span>
                                </div>
                            </td>
                        </tr>
                    `).join('');
                }
            }

            if (window.lucide) lucide.createIcons();
        } else {
            const friendlyError = getFriendlyAdminErrorMessage(result.error || '加载失败', 0, 'member');
            const errorMsg = `<tr><td colspan="4" style="text-align: center; color: var(--danger);">${escapeHtml(friendlyError)}</td></tr>`;
            if (joinedTableBody) joinedTableBody.innerHTML = errorMsg;
            if (invitedTableBody) invitedTableBody.innerHTML = errorMsg;
        }
    } catch (error) {
        const errorMsg = '<tr><td colspan="4" style="text-align: center; color: var(--danger);">加载失败</td></tr>';
        if (joinedTableBody) joinedTableBody.innerHTML = errorMsg;
        if (invitedTableBody) invitedTableBody.innerHTML = errorMsg;
    }
}

async function revokeInvite(teamId, email, inModal = false, button = null) {
    if (!(await confirmAction(`确定要撤回对 "${email}" 的邀请吗？`))) {
        return;
    }

    const actionButton = button || (document.activeElement && document.activeElement.tagName === 'BUTTON' ? document.activeElement : null);
    await runAdminAction({
        button: actionButton,
        loadingText: '撤回中...',
        successMessage: '',
        errorMessage: '撤回失败',
        errorScene: 'member',
        request: () => apiCall(`/admin/teams/${teamId}/invites/revoke`, {
            method: 'POST',
            body: JSON.stringify({ email: email })
        }),
        onSuccess: async () => {
            showToast('撤回成功', 'success');
            if (inModal) {
                await loadModalMemberList(teamId);
            } else {
                window.setTimeout(() => window.location.reload(), 1000);
            }
        },
    });
}

function parseMemberInvitePairs(rawValue) {
    const items = [];
    const invalidLines = [];
    String(rawValue || '').split(/\r?\n/).forEach((rawLine, index) => {
        const line = rawLine.trim();
        if (!line) return;
        const parts = line.split(/\s*----\s*/).filter(Boolean);
        if (parts.length !== 2 || !parts[0].includes('@')) {
            invalidLines.push(index + 1);
            return;
        }
        items.push({ email: parts[0].trim(), redemptionCode: parts[1].trim().toUpperCase() });
    });
    return { items, invalidLines };
}

async function handleAddMember(event) {
    event.preventDefault();
    const form = event.target;
    const rawPairs = form.memberInvitePairs ? form.memberInvitePairs.value : '';
    const parsed = parseMemberInvitePairs(rawPairs);
    const emails = parsed.items.map(item => item.email);
    const redemptionCodes = parsed.items.map(item => item.redemptionCode);
    const submitButton = document.getElementById('addMemberSubmitBtn');
    const teamId = window.currentTeamId;
    if (!teamId) {
        showToast('无法获取 Team ID', 'error');
        return;
    }

    if (parsed.invalidLines.length) {
        showToast(`第 ${parsed.invalidLines.join('、')} 行格式不正确，请使用“邮箱 ---- 兑换码”`, 'error');
        return;
    }

    if (!emails.length) {
        showToast('请至少输入一组邮箱和兑换码', 'error');
        return;
    }

    await runAdminAction({
        button: submitButton,
        loadingText: '发送中...',
        successMessage: '',
        errorMessage: '添加失败',
        errorScene: 'member',
        request: () => apiCall(`/admin/teams/${teamId}/members/add`, {
            method: 'POST',
            body: JSON.stringify({ emails, redemption_codes: redemptionCodes })
        }),
        onSuccess: async (result) => {
            const data = result.data || {};
            const summary = data.summary || {};
            const invitedCount = Number(summary.invited || 0) + Number(summary.bound || 0);
            const failedCount = Number(summary.failed || 0) + Number(summary.invalid || 0) + Number(summary.duplicate || 0) + Number(summary.already_exists || 0) + Number(summary.no_seat || 0) + Number(summary.not_processed || 0);
            const message = data.message || `成功 ${invitedCount} 个，失败 ${failedCount} 个`;
            if (invitedCount > 0 && failedCount > 0) showToast(message, 'warning');
            else if (invitedCount > 0) {
                showToast(message, 'success');
                form.reset();
            } else showToast(getFriendlyAdminErrorMessage(message || '添加失败', 0, 'member'), 'error');
            if (invitedCount > 0 && document.getElementById('manageMembersModal').classList.contains('show')) {
                await loadModalMemberList(teamId);
                if (failedCount === 0) window.setTimeout(() => window.location.reload(), 800);
            }
        },
    });
}

async function switchMemberSeatType(teamId, userId, email, seatType, button = null) {
    const targetLabel = seatType === 'premium' ? '高级席位' : '标准席位';
    if (!(await confirmAction(`确定将 "${email}" 切换为${targetLabel}吗？系统会同步官方席位计数。`))) {
        return;
    }
    await runAdminAction({
        button,
        loadingText: '切换中...',
        successMessage: '',
        errorMessage: '席位切换失败',
        errorScene: 'member',
        request: () => apiCall(`/admin/teams/${teamId}/members/${encodeURIComponent(userId)}/seat-type`, {
            method: 'POST',
            body: JSON.stringify({ email, seat_type: seatType }),
        }),
        onSuccess: async (result) => {
            showToast(result?.data?.message || `已切换为${targetLabel}`, 'success');
            await loadModalMemberList(teamId);
            window.setTimeout(() => window.location.reload(), 900);
        },
    });
}

async function deleteMember(teamId, userId, email, inModal = false, button = null) {
    if (!(await confirmAction(`确定要删除成员 "${email}" 吗？此操作不可恢复！`))) {
        return;
    }

    const actionButton = button || (document.activeElement && document.activeElement.tagName === 'BUTTON' ? document.activeElement : null);
    await runAdminAction({
        button: actionButton,
        loadingText: '删除中...',
        successMessage: '',
        errorMessage: '删除失败',
        errorScene: 'member',
        request: () => apiCall(`/admin/teams/${teamId}/members/${userId}/delete`, {
            method: 'POST',
            body: JSON.stringify({ email })
        }),
        onSuccess: async () => {
            showToast('删除成功', 'success');
            if (inModal) await loadModalMemberList(teamId);
            else window.setTimeout(() => window.location.reload(), 1000);
        },
    });
}


// 确保内联 onclick 在任何加载模式下都可调用
if (typeof window !== 'undefined') {
    window.generateOAuthAuthorizeLink = generateOAuthAuthorizeLink;
    window.parseOAuthCallbackAndFill = parseOAuthCallbackAndFill;
    window.handleJsonFileImport = handleJsonFileImport;
}
