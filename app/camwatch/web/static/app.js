/* camwatch 前端入口（原生 ES module）。

功能实现分布在 static/modules/*.js；本入口负责：
  1) 装配模块，并把导出函数挂回 window（HTML 内联 onclick/onchange 与动态模板依赖全局函数）；
  2) 全局 Esc 关闭最上层弹窗；
  3) 启动加载（reloadAll）。
不引入打包器，浏览器原生 import 直接加载。
*/
import * as core from './modules/core.js';
import * as auth from './modules/auth.js';
import * as media from './modules/media.js';
import * as dashboard from './modules/dashboard.js';
import * as routing from './modules/routing.js';
import * as status from './modules/status.js';
import * as spaces from './modules/spaces.js';
import * as cameras from './modules/cameras.js';
import * as pets from './modules/pets.js';
import * as zones from './modules/zones.js';
import * as sensors from './modules/sensors.js';
import * as onvif from './modules/onvif.js';
import * as rules from './modules/rules.js';
import * as incidents from './modules/incidents.js';
import * as faces from './modules/faces.js';
import * as evaluation from './modules/evaluation.js';
import * as plugins from './modules/plugins.js';

const { S, $, api, toast } = core;
const { queueTagHtml } = status;
const { fillSpaceSelect } = spaces;
const { loadRuleDefaults } = rules;
const { loadView } = routing;

/* 暴露给 HTML 内联事件处理器 / 动态渲染的 onclick 字符串（页面依赖全局函数）。 */
const MODULES = { core, auth, media, dashboard, routing, status, spaces, cameras, pets, zones, sensors, onvif, rules, incidents, faces, evaluation, plugins };
for (const mod of Object.values(MODULES)) {
  for (const [name, value] of Object.entries(mod)) {
    if (typeof value === 'function') window[name] = value;
  }
}
window.reloadAll = reloadAll;
/* 将核心状态对象 S 挂到 window，供调试/控制台与外部脚本访问。 */
window.S = S;

/* 主提交动作包一层按钮 busy 态，防止重复点击造成重复提交。 */
const BUSY_ACTIONS = {
  saveRule: 'btnSaveRule', saveCamera: 'btnSaveCamera', saveAnnotation: 'btnSaveAnnotation',
  createSpace: 'btnCreateSpace', createCamera: 'btnCreateCamera', createPet: 'btnCreatePet',
  createZone: 'btnCreateZone', createZoneBinding: 'btnCreateBinding',
  createMissReport: 'btnSaveMiss', uploadFace: 'btnUploadFace', confirmDashAdd: 'btnDashAdd',
};
for (const [name, btnId] of Object.entries(BUSY_ACTIONS)) {
  if (typeof window[name] === 'function') window[name] = core.wrapBusy(window[name], btnId);
}

/* 弹窗可访问性（dialog 语义、自动聚焦、关闭还原焦点、Tab 圈定）。 */
core.installModalA11y();

/* 弹窗 Esc 关闭：按 DOM 顺序取最上层（最后）的可见弹窗关闭，剩余由各自 closeX 清理资源。 */
const MODAL_CLOSERS = {
  onvifModal: () => onvif.closeOnvifDiscover(),
  cameraModal: () => cameras.closeCameraModal(),
  deviceInfoModal: () => cameras.closeDeviceInfoModal(),
  annModal: () => incidents.closeAnnotationModal(),
  ruleModal: () => rules.closeRuleModal(),
  evidenceModal: () => media.closeEvidenceModal(),
  clipModal: () => media.closeClipModal(),
  liveModal: () => media.closeLiveModal(),
  dashPickerModal: () => dashboard.closeDashPicker(),
  confirmModal: () => core.closeConfirm(),
};
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  const open = [...document.querySelectorAll('.modal.on')];
  const top = open[open.length - 1];
  if (!top) return;
  const closer = MODAL_CLOSERS[top.id];
  if (closer) closer(); else top.classList.remove('on');
});

async function reloadAll() {
  try {
    const h = await api('/api/health');
    S.stub = h.stub;
    S.onvifNetwork = h.onvif_network || '';
    S.timezone = h.timezone || '';
    S.preview = h.preview || { mode: 'snapshot', hls_base_url: '' };
    S.petsLostAfter = Number(h.pets && h.pets.lost_after_s) || 0;
    $('tzTag').textContent = '时区 ' + (h.timezone || '未知');
    $('modeTag').className = 'tag ' + (h.stub ? 'warn' : 'ok');
    $('modeTag').textContent = h.stub ? '演示模式 (stub)' : '真实模式';
    $('queueTag').outerHTML = queueTagHtml(h.vlm_queue);
  } catch (e) {
    $('modeTag').textContent = '后端未就绪';
  }
  try {
    [S.spaces, S.cameras, S.rules] = await Promise.all([
      api('/api/spaces'), api('/api/cameras'), api('/api/rules'), loadRuleDefaults(),
    ]);
    fillSpaceSelect();
    await plugins.bootPlugins();
    loadView();
  } catch (e) {
    /* 401/403 已由 core.js 统一回调切到登录或改密界面；此处不再抛出未处理拒绝 */
  }
}

/* 先探测登录态：未登录/首登未改密时停留在登录遮罩，通过后才加载业务数据。 */
auth.bootAuth();
