/* 首页登录态：登录/首次改密/修改密码已独立到 /login 页面，这里只负责
   1) 启动时探测会话并回填用户名 / CSRF 令牌；
   2) 未登录或会话失效时整页跳转 /login；
   3) 顶栏「修改密码」「退出」入口。 */
import { $, S, api, setAuthHandler } from './core.js';

const LOGIN_URL = '/login';

function _showUserTag(name) {
  const el = $('userTag');
  if (el) { el.textContent = name || ''; el.title = name ? '当前登录用户：' + name : ''; }
}

function _toggleAuthButtons(show) {
  for (const id of ['btnChangePwd', 'btnLogout']) {
    const el = $(id);
    if (el) el.hidden = !show;
  }
}

export async function bootAuth() {
  let me = null;
  try {
    me = await api('/api/auth/me');
  } catch (e) {
    location.replace(LOGIN_URL);
    return;
  }
  if (!me || me.auth_enabled === false) {
    _toggleAuthButtons(false);
    if (typeof window.reloadAll === 'function') await window.reloadAll();
    return;
  }
  if (!me.authenticated) { location.replace(LOGIN_URL); return; }
  if (me.must_change_password) { location.replace(LOGIN_URL + '?change=1'); return; }
  S.user = me.username || '';
  S.csrf = me.csrf_token || '';
  _showUserTag(me.username === 'api-token' ? '' : S.user);
  _toggleAuthButtons(true);
  if (typeof window.reloadAll === 'function') await window.reloadAll();
}

/* 修改密码：进入独立登录页的改密模式（已登录态由服务端 /login?change=1 放行）。 */
export function openChangePwd() { location.href = LOGIN_URL + '?change=1'; }

export async function logout() {
  try { await api('/api/auth/logout', { method: 'POST' }); } catch (e) { /* 幂等 */ }
  S.csrf = '';
  S.user = '';
  _showUserTag('');
  location.replace(LOGIN_URL);
}

/* 会话失效(401) / 需首登改密(403) 时由 core.js 的 api() 统一回调。 */
setAuthHandler((forceChange) => {
  location.replace(forceChange ? LOGIN_URL + '?change=1' : LOGIN_URL);
});
