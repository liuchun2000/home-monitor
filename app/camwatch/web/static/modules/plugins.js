/* 第三方插件前端挂载点（P1-3）。
   启动时拉取 /api/plugins，对声明了 UI 的插件注册导航按钮与视图容器；
   切到该视图时动态 import 插件自己的 /api/plugins/<name>/ui.js 并调用 mount(ctx)。
   插件前端模块约定：
     export async function mount(ctx)   // ctx = { name, root, api, S, $, esc, toast }
     export async function refresh(ctx) // 可选：二次进入时调用（否则重新 mount）
*/
import { S, $, api, esc, toast } from './core.js';
import { registerPluginView } from './routing.js';

const _modules = {};

async function _loadPluginView(name) {
  const meta = (S.plugins || []).find(p => p.name === name);
  const root = document.querySelector(`#view-plugin-${name} .plugin-panel`);
  if (!meta || !root) return;
  try {
    let mod = _modules[name];
    if (!mod) {
      mod = await import(meta.ui_entry);
      if (typeof mod.mount !== 'function') throw new Error('插件前端需导出 mount(ctx)');
      _modules[name] = mod;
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
  for (const p of S.plugins) {
    if (!p.ui || !p.ui_entry) continue;
    registerPluginView(p.name, p.label || p.name, p.hint || '', _loadPluginView);
  }
}
