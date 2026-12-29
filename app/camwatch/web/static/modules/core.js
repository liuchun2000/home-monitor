/* 核心设施：全局状态 S、DOM/转义工具、鉴权与 api() 封装、toast。 */

export const S = { spaces: [], cameras: [], rules: [], status: [], incidents: [], selectedIds: new Set(), faces: null, view: 'status', editing: null, editingCamera: null, editingNoteId: null, annIds: null, timer: null, cooldownTimer: null, stub: false, liveTimer: null, liveCameraId: null, liveObjectUrl: null, liveBusy: false, dashIds: [], dashUrls: {}, dashBusy: {}, dashTimer: null, incPage: 1, incPageSize: 50, incTotal: 0, incSort: 'ts_desc', petsLostAfter: 0, preview: { mode: 'snapshot', hls_base_url: '' }, liveHls: null, liveHlsFallbackTimer: null, dashHls: {}, dashHlsFallback: {}, clipObjectUrl: null, csrf: '', user: '' };

export const $ = (id) => document.getElementById(id);
export const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

/* RTSP/URL 密码脱敏：把 scheme://user:password@host 里的 password 换成 ****，
   其余部分（协议、用户名、主机、路径）原样保留；无密码或非该结构则原样返回。 */
export function maskUrlPassword(url) {
  const s = String(url ?? '');
  const m = s.match(/^([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)([^/@:]*):([^@]*)@/);
  return m ? `${m[1]}${m[2]}:****@${s.slice(m[0].length)}` : s;
}

/* 密码输入框的 显示/隐藏 开关（拉流地址整串按密码框处理，避免肩窥泄露密码） */
export function togglePwd(inputId, btn) {
  const inp = $(inputId);
  if (!inp) return;
  const reveal = inp.type === 'password';
  inp.type = reveal ? 'text' : 'password';
  btn.textContent = reveal ? '隐藏' : '显示';
  btn.title = reveal ? '隐藏密码' : '显示密码';
}

export function toast(msg, bad) {
  const t = $('toast');
  t.textContent = msg;
  t.style.background = bad ? '#b91c1c' : '#111827';
  t.classList.add('on');
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove('on'), 2600);
}

/* 登录凭证由 HttpOnly 会话 Cookie 承载（浏览器自动随同源请求携带），
   CSRF 令牌仅放内存（登录/me 响应下发，写请求通过 X-CSRF-Token 头带回）。 */
export function authHeaders() {
  const h = { 'Content-Type': 'application/json' };
  if (S.csrf) h['X-CSRF-Token'] = S.csrf;
  return h;
}

let _authHandler = null;
/* 由 auth 模块注册：会话失效(401)/需首登改密(403) 时统一回到登录/改密界面。 */
export function setAuthHandler(fn) { _authHandler = fn; }
export function handleUnauthorized(forceChange) {
  S.csrf = '';
  S.user = '';
  if (_authHandler) { try { _authHandler(!!forceChange); } catch (e) {} }
}

export async function api(path, opts = {}) {
  const res = await fetch(path, {
    credentials: 'same-origin', ...opts,
    headers: { ...authHeaders(), ...(opts.headers || {}) },
  });
  if (res.status === 401) {
    if (String(path).startsWith('/api/auth/login')) {
      let detail = '登录失败';
      try { detail = (await res.json()).detail || detail; } catch (e) {}
      throw new Error(detail);
    }
    handleUnauthorized(false);
    throw new Error('未登录或会话已失效');
  }
  if (res.status === 403) {
    let detail = res.statusText || '无权限';
    try { detail = (await res.clone().json()).detail || detail; } catch (e) {}
    if (detail.includes('首次登录必须修改密码')) {
      handleUnauthorized(true);
      throw new Error(detail);
    }
  }
  if (!res.ok) {
    let detail = res.statusText;
    try { const j = await res.json(); detail = j.detail || JSON.stringify(j); } catch (e) {}
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}


/* ---------------- 统一弹窗 / 按钮忙碌态 / 图片懒加载 / 弹窗可访问性 ---------------- */

let _dialog = null; // { kind: 'confirm' | 'prompt', resolve }

/* Esc/取消统一入口：关闭确认/输入框并返回取消值（confirm→false，prompt→null）。 */
export function closeConfirm() {
  const modal = $('confirmModal');
  const d = _dialog; _dialog = null;
  if (modal) {
    modal.classList.remove('on');
    const prev = modal._prevFocus; modal._prevFocus = null;
    if (prev && typeof prev.focus === 'function') { try { prev.focus(); } catch (e) {} }
  }
  if (d) d.resolve(d.kind === 'prompt' ? null : false);
}

function _openDialog(kind, { title, message, okText, cancelText, danger, placeholder, inputType, defaultValue }) {
  return new Promise(resolve => {
    const modal = $('confirmModal');
    if (!modal) { // 极端兜底：页面缺少确认框 DOM 时退回原生实现
      resolve(kind === 'prompt' ? window.prompt(message, defaultValue) : window.confirm(message));
      return;
    }
    if (_dialog) closeConfirm();
    _dialog = { kind, resolve };
    modal._prevFocus = document.activeElement;
    $('confirmTitle').textContent = title;
    $('confirmMsg').textContent = typeof message === 'string' ? message : '';
    const wrap = $('confirmInputWrap'), inp = $('confirmInput');
    if (kind === 'prompt') {
      wrap.style.display = '';
      inp.type = inputType || 'text';
      inp.value = defaultValue ?? '';
      inp.placeholder = placeholder || '';
      inp.onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); finish(inp.value); } };
    } else {
      wrap.style.display = 'none';
      inp.onkeydown = null;
    }
    const ok = $('confirmOk'), cancel = $('confirmCancel');
    ok.textContent = okText || '确定';
    cancel.textContent = cancelText || '取消';
    ok.className = 'btn ' + (danger ? 'danger' : 'primary');
    function finish(val) {
      const d = _dialog; _dialog = null;
      modal.classList.remove('on');
      if (d) d.resolve(val);
      const prev = modal._prevFocus; modal._prevFocus = null;
      if (prev && typeof prev.focus === 'function') { try { prev.focus(); } catch (e) {} }
    }
    ok.onclick = () => finish(kind === 'prompt' ? inp.value : true);
    cancel.onclick = () => finish(kind === 'prompt' ? null : false);
    modal.onclick = e => { if (e.target === modal) finish(kind === 'prompt' ? null : false); };
    modal.classList.add('on');
    setTimeout(() => {
      try {
        if (kind === 'prompt') { inp.focus(); inp.select(); }
        else ok.focus();
      } catch (e) {}
    }, 0);
  });
}

/* 统一确认弹窗（替换原生 confirm）：返回 Promise<boolean>。 */
export function uiConfirm(message, opts = {}) {
  return _openDialog('confirm', {
    title: opts.title || '请确认', message, okText: opts.okText,
    cancelText: opts.cancelText, danger: !!opts.danger,
  });
}

/* 统一输入弹窗（替换原生 prompt）：返回 Promise<string|null>，取消返回 null。 */
export function uiPrompt(message, defaultValue = '', opts = {}) {
  return _openDialog('prompt', {
    title: opts.title || '请输入', message, okText: opts.okText,
    cancelText: opts.cancelText, placeholder: opts.placeholder,
    inputType: opts.inputType, defaultValue,
  });
}

/* 按钮忙碌包装：执行期间禁用并置 busy 态，防重复提交；异常照常抛出。 */
export function wrapBusy(fn, btnId) {
  return async function (...args) {
    const btn = $(btnId);
    if (btn && btn.classList.contains('busy')) return;
    if (btn) { btn.classList.add('busy'); btn.disabled = true; btn.setAttribute('aria-busy', 'true'); }
    try { return await fn.apply(this, args); }
    finally {
      if (btn) { btn.classList.remove('busy'); btn.disabled = false; btn.removeAttribute('aria-busy'); }
    }
  };
}

/* 缩略图懒加载：进入视口（提前 200px）才带鉴权拉取 blob；不支持 IntersectionObserver 时立即加载。 */
export function lazyLoadImages(selector, urlOf) {
  const imgs = [...document.querySelectorAll(selector)];
  const run = async (img) => {
    if (img._lazyLoaded) return;
    img._lazyLoaded = true;
    try {
      const res = await fetch(urlOf(img), { headers: authHeaders(), credentials: 'same-origin' });
      if (res.status === 401) { handleUnauthorized(false); img.style.display = 'none'; return; }
      if (!res.ok) { img.style.display = 'none'; return; }
      const url = URL.createObjectURL(await res.blob());
      if (img._objectUrl) URL.revokeObjectURL(img._objectUrl);
      img._objectUrl = url;
      img.src = url;
    } catch (e) { img.style.display = 'none'; }
  };
  if (!('IntersectionObserver' in window)) { imgs.forEach(run); return; }
  const io = new IntersectionObserver((entries, obs) => {
    for (const en of entries) {
      if (en.isIntersecting) { obs.unobserve(en.target); run(en.target); }
    }
  }, { rootMargin: '200px' });
  imgs.forEach(img => io.observe(img));
}

/* 弹窗可访问性：dialog 语义 + 打开聚焦首个输入/按钮 + 关闭还原焦点 + Tab 焦点圈定。 */
const _FOCUSABLE = 'a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])';
export function installModalA11y() {
  document.querySelectorAll('.modal').forEach(modal => {
    const box = modal.querySelector('.box');
    if (box) { box.setAttribute('role', 'dialog'); box.setAttribute('aria-modal', 'true'); }
    if (modal.id === 'confirmModal') return; // uiConfirm/uiPrompt 自带焦点管理
    let wasOpen = false;
    const sync = () => {
      const open = modal.classList.contains('on');
      if (open === wasOpen) return;
      wasOpen = open;
      if (open) {
        modal._prevFocus = document.activeElement;
        const boxEl = modal.querySelector('.box');
        const input = boxEl && boxEl.querySelector('input:not([type=hidden]):not([disabled]),select:not([disabled]),textarea:not([disabled])');
        const target = input || (boxEl && boxEl.querySelector(_FOCUSABLE)) || boxEl;
        setTimeout(() => { if (target) { try { target.focus(); } catch (e) {} } }, 0);
      } else {
        const prev = modal._prevFocus; modal._prevFocus = null;
        if (prev && typeof prev.focus === 'function') { try { prev.focus(); } catch (e) {} }
      }
    };
    new MutationObserver(sync).observe(modal, { attributes: true, attributeFilter: ['class'] });
  });
  document.addEventListener('keydown', e => {
    if (e.key !== 'Tab') return;
    const open = [...document.querySelectorAll('.modal.on')];
    const top = open[open.length - 1];
    if (!top) return;
    const items = [...top.querySelectorAll(_FOCUSABLE)].filter(el => el.offsetParent !== null || el === document.activeElement);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  });
}
