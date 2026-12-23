/* 独立登录 / 改密页（/login）。
   不依赖首页的 core.js / auth.js：只用 fetch + 会话 HttpOnly Cookie；
   改密写请求附带服务端下发的 X-CSRF-Token。登录成功后整页跳转到 /。 */

const $ = (id) => document.getElementById(id);
const qs = new URLSearchParams(location.search);
let csrf = '';
let mode = 'login'; // login | force-change | change

function err(msg) {
  const el = $('authError');
  if (el) el.textContent = msg || '';
}

function notice(msg) {
  const el = $('authNotice');
  if (!el) return;
  el.textContent = msg || '';
  el.hidden = !msg;
}

function setBusy(btnId, busy) {
  const b = $(btnId);
  if (!b) return;
  b.disabled = !!busy;
  b.classList.toggle('busy', !!busy);
}

async function request(path, opts = {}) {
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
  if (csrf) headers['X-CSRF-Token'] = csrf;
  const res = await fetch(path, {
    credentials: 'same-origin', ...opts, headers,
  });
  let body = null;
  try { body = await res.json(); } catch (e) { /* 空响应 */ }
  if (!res.ok) {
    let detail = (body && body.detail) || res.statusText || '请求失败';
    if (typeof detail !== 'string') detail = JSON.stringify(detail);
    const e = new Error(detail);
    e.status = res.status;
    throw e;
  }
  return body;
}

function showLogin() {
  mode = 'login';
  document.title = 'camwatch · 登录';
  $('loginForm').hidden = false;
  $('changeForm').hidden = true;
  $('cancelChangeBtn').hidden = true;
  err('');
  setTimeout(() => { try { $('loginPwd').focus(); } catch (e) {} }, 0);
}

function showChange(kind, username) {
  mode = kind;
  const force = kind === 'force-change';
  document.title = force ? 'camwatch · 首次登录改密' : 'camwatch · 修改密码';
  $('loginForm').hidden = true;
  $('changeForm').hidden = false;
  $('cancelChangeBtn').hidden = force;
  err('');
  const subtitle = document.querySelector('.login-sub');
  if (subtitle) {
    subtitle.textContent = force
      ? '当前仍在使用默认密码，修改后才能继续使用'
      : `修改账号 ${username || ''} 的密码，成功后需重新登录`;
  }
  setTimeout(() => { try { $('oldPwd').focus(); } catch (e) {} }, 0);
}

async function submitLogin(ev) {
  ev.preventDefault();
  const username = ($('loginUser').value || '').trim();
  const password = $('loginPwd').value || '';
  if (!username || !password) { err('请输入用户名和密码'); return; }
  setBusy('loginBtn', true);
  err('');
  notice('');
  try {
    const r = await request('/api/auth/login', {
      method: 'POST', body: JSON.stringify({ username, password }),
    });
    csrf = r.csrf_token || '';
    $('loginPwd').value = '';
    if (r.must_change_password) { showChange('force-change', r.username); return; }
    location.replace('/');
  } catch (e) {
    err(e.message || '登录失败');
  } finally {
    setBusy('loginBtn', false);
  }
}

async function submitChange(ev) {
  ev.preventDefault();
  const oldPwd = $('oldPwd').value || '';
  const newPwd = $('newPwd').value || '';
  const newPwd2 = $('newPwd2').value || '';
  if (!oldPwd || !newPwd) { err('请填写原密码和新密码'); return; }
  if (newPwd !== newPwd2) { err('两次输入的新密码不一致'); return; }
  setBusy('changeBtn', true);
  err('');
  try {
    await request('/api/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ old_password: oldPwd, new_password: newPwd }),
    });
    csrf = '';
    location.replace('/login?changed=1');
  } catch (e) {
    err(e.message || '修改失败');
  } finally {
    setBusy('changeBtn', false);
  }
}

/* 启动：按当前会话决定显示登录表单还是改密表单；已正常登录直接回首页。 */
async function init() {
  if (qs.get('changed') === '1') notice('密码已修改，请用新密码重新登录');
  let me = null;
  try {
    me = await request('/api/auth/me');
  } catch (e) {
    showLogin();
    err('无法连接服务，请稍后重试');
    return;
  }
  if (!me || me.auth_enabled === false) { location.replace('/'); return; }
  if (me.authenticated) {
    if (me.must_change_password) { csrf = me.csrf_token || ''; showChange('force-change', me.username); return; }
    if (qs.get('change') === '1') { csrf = me.csrf_token || ''; showChange('change', me.username); return; }
    location.replace('/');
    return;
  }
  showLogin();
}

$('loginForm').addEventListener('submit', submitLogin);
$('changeForm').addEventListener('submit', submitChange);
$('cancelChangeBtn').addEventListener('click', () => location.replace('/'));
init();
