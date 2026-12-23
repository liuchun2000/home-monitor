/* 视图路由：导航切换、TITLES、各视图加载调度。 */
import { $, S } from './core.js';
import { closeLiveModal } from './media.js';
import { loadDashboard, releaseDashUrls } from './dashboard.js';
import { loadStatus, tickCooldowns } from './status.js';
import { loadSpaces } from './spaces.js';
import { loadCameras, refreshCameraCooldowns } from './cameras.js';
import { loadPets } from './pets.js';
import { loadZones } from './zones.js';
import { loadSensors } from './sensors.js';
import { loadRules } from './rules.js';
import { loadIncidents } from './incidents.js';
import { loadFaces } from './faces.js';
import { loadEvaluation } from './evaluation.js';

/* ---------------- routing ---------------- */
export const TITLES = {
  status: ['运行状态', '每个摄像头一条管道：巡检 5s/帧 → 命中关联物切到加密采样 → 送智能判定'],
  dashboard: ['综合监控看板', '把已有摄像头加到看板，最多九路九宫格实时播放；可随时移除任意一路或放大单路'],
  spaces: ['空间管理', '按家里的物理区域划分，摄像头绑定到空间'],
  cameras: ['摄像头', '拉流地址 + 启用哪些事件规则；保存后管道自动热更新'],
  pets: ['宠物', '按空间+物种跨摄像头追踪宠物状态：最后见到哪路、超时未见判定丢失，再次看到派发回家事件'],
  zones: ['区域', '空间级 ROI（窗户/漏水）与规则绑定：按区域裁剪送 VLM，并持久化 schedule 规则状态跨重启延续'],
  sensors: ['传感器', '外部水浸/门窗传感器输入（HTTP/MQTT）：最新状态、历史读数与 VLM 规则融合'],
  rules: ['事件规则', '两阶段采样周期、关联物、P1 姿态/人脸初筛都在这里调'],
  incidents: ['事件记录', '按时间/类型/级别/标注筛选与分页；可批量标注、导出 CSV 或删除'],
  evaluation: ['评估与漏报', '确认/误报/漏报统计、延迟分位与评估集导出；框选时间即可标记漏报或负样本区间'],
  faces: ['家人库', '人脸比对是陌生人判定的确定性依据，VLM 只做辅助描述']
};

const PLUGIN_LOADERS = new Map();
const PLUGIN_NAME_RE = /^[a-z][a-z0-9_-]{0,63}$/;

/* 第三方插件面板：注册导航按钮 + 视图 section + 加载回调（由 modules/plugins.js 调用）。
   视图名为 plugin:<name>；切换沿用 setView/loadView 的既有显隐逻辑。 */
export function registerPluginView(name, label, hint, loader) {
  if (!PLUGIN_NAME_RE.test(name)) return;
  const view = 'plugin:' + name;
  if (Object.prototype.hasOwnProperty.call(TITLES, view) || PLUGIN_LOADERS.has(name)) {
    console.warn('插件面板同名冲突，已跳过:', name);
    return;
  }
  TITLES[view] = [String(label || name), String(hint || '')];
  PLUGIN_LOADERS.set(name, loader);
  const nav = document.getElementById('nav');
  if (nav && !nav.querySelector(`button[data-view="${view}"]`)) {
    const btn = document.createElement('button');
    btn.dataset.view = view;
    btn.textContent = label;
    btn.addEventListener('click', () => setView(view));
    nav.appendChild(btn);
  }
  const main = document.querySelector('main');
  if (main && !document.getElementById('view-plugin-' + name)) {
    const sec = document.createElement('section');
    sec.id = 'view-plugin-' + name;
    sec.hidden = true;
    const panel = document.createElement('div');
    panel.className = 'plugin-panel';
    sec.appendChild(panel);
    main.appendChild(sec);
  }
}

export function setView(view) {
  if (!TITLES[view]) return;
  document.querySelectorAll('#nav button').forEach(b => b.classList.toggle('on', b.dataset.view === view));
  S.view = view;
  document.querySelectorAll('main section').forEach(s => s.hidden = (s.id !== 'view-' + view));
  const [t, h] = TITLES[view];
  $('viewTitle').textContent = t;
  $('viewHint').textContent = h;
  loadView();
}

document.querySelectorAll('#nav button').forEach(btn => {
  btn.onclick = () => setView(btn.dataset.view);
});

export function loadView() {
  clearInterval(S.timer);
  clearInterval(S.cooldownTimer);
  clearInterval(S.dashTimer); S.dashTimer = null;
  releaseDashUrls();
  if ($('liveModal') && $('liveModal').classList.contains('on')) closeLiveModal();
  if (S.view === 'dashboard') loadDashboard();
  if (S.view === 'status') {
    loadStatus();
    S.timer = setInterval(loadStatus, 2000);
    S.cooldownTimer = setInterval(tickCooldowns, 1000);
  }
  if (S.view === 'incidents') {
    loadIncidents();
    S.timer = setInterval(loadIncidents, 5000);
  }
  if (S.view === 'evaluation') loadEvaluation();
  if (S.view === 'cameras') {
    loadCameras();
    S.timer = setInterval(refreshCameraCooldowns, 5000);
    S.cooldownTimer = setInterval(tickCooldowns, 1000);  // 绑定规则旁冷却倒计时逐秒刷新
  }
  if (S.view === 'rules') loadRules();
  if (S.view === 'spaces') loadSpaces();
  if (S.view === 'faces') loadFaces();
  if (S.view === 'pets') loadPets();
  if (S.view === 'zones') loadZones();
  if (S.view === 'sensors') loadSensors();
  if (S.view.startsWith('plugin:')) {
    const name = S.view.slice('plugin:'.length);
    const loader = PLUGIN_LOADERS.get(name);
    if (loader) loader(name);
  }
}
