/* 第三方插件前端挂载点（P1-3）。
   启动时拉取 /api/plugins，对声明了 UI 的插件注册导航按钮与视图容器；
   切到该视图时动态 import 插件自己的 /api/plugins/<name>/ui.js 并调用 mount(ctx)。
   插件前端模块约定：
     export async function mount(ctx)   // ctx = { name, root, api, S, $, esc, toast }
     export async function refresh(ctx) // 可选：二次进入时调用（否则重新 mount）
   安全边界：插件名严格白名单、同名入口后端已拒绝；入口 URL 固定为
   /api/plugins/<name>/ui.js，拒绝服务端元数据指向其他地址。 */
import { S, $, api, esc, toast } from './core.js';
import { registerPluginView } from './routing.js';

const _modules = new Map();
const PLUGIN_NAME_RE = /^[a-z][a-z0-9_-]{0,63}$/;

function _uiEntry(name) {
  return `/api/plugins/${name}/ui.js`;
}

async function _loadPluginView(name) {
  const meta = (S.plugins || []).find(p => p && p.name === name);
  const sec = document.getElementById('view-plugin-' + name);
  const root = sec && sec.querySelector('.plugin-panel');
  if (!meta || !root) return;
  if (!PLUGIN_NAME_RE.test(name) || meta.ui_entry !== _uiEntry(name)) {
    root.innerHTML = `<div class="empty" style="color:var(--warn)">插件面板入口不合法：入口必须为 ${esc(_uiEntry(name))}</div>`;
    return;
  }
  try {
    let mod = _modules.get(name);
    if (!mod) {
      mod = await import(_uiEntry(name));
      if (typeof mod.mount !== 'function') throw new Error('插件前端需导出 mount(ctx)');
      _modules.set(name, mod);
    }
    const ctx = { name, root, api, S, $, esc, toast };
    if (typeof mod.refresh === 'function' && root.dataset.mounted === '1') {
      await mod.refresh(ctx);
      return;
    }
    root.innerHTML = '';
    await mod.mount(ctx);
    root.dataset.mounted = '1';
  } catch (e) {
    root.innerHTML = `<div class="empty" style="color:var(--warn)">插件面板加载失败：${esc(e && e.message ? e.message : e)}</div>`;
  }
}

export async function bootPlugins() {
  let list = [];
  try { list = await api('/api/plugins'); } catch (e) { list = []; }
  S.plugins = Array.isArray(list) ? list : [];
  const seen = new Set();
  for (const p of S.plugins) {
    if (!p || typeof p.name !== 'string' || !PLUGIN_NAME_RE.test(p.name)) continue;
    // 后端已拒绝同名入口；前端再做防御性去重，避免覆盖已有面板
    if (seen.has(p.name)) continue;
    seen.add(p.name);
    if (!p.ui || !p.ui_entry) continue;
    registerPluginView(p.name, String(p.label || p.name), String(p.hint || ''), _loadPluginView);
  }
}
