/* 实时监控云台控制条：按后端解析出的驱动能力渲染方向键、停止、预置点与归位。
   方向键按住持续移动（duration_s=0），松开/移出/失焦/关闭弹窗都会下发 stop；
   驱动由 camwatch.camera_control 插件并发提供，本模块不感知具体品牌。 */
import { api, esc, toast } from './core.js';

const STEP = 0.35;
const MAX_HOLD_MS = 8000;

let _cameraId = null;
let _holding = null;
let _holdTimer = null;
let _unloadFns = [];

function _post(action, body = {}) {
  return api(`/api/camera-control/cameras/${encodeURIComponent(_cameraId)}/${action}`, {
    method: 'POST', body: JSON.stringify(body),
  });
}

function _endHold() {
  clearTimeout(_holdTimer);
  _holdTimer = null;
  if (!_holding) return;
  const btn = _holding.btn;
  _holding = null;
  if (btn) btn.classList.remove('active');
  _post('stop').catch(e => toast(e.message, true));
}

function _startHold(pan, tilt, btn) {
  if (_holding) _endHold();
  _holding = { pan, tilt, btn };
  if (btn) btn.classList.add('active');
  _post('move', { pan, tilt, duration_s: 0 }).catch(e => {
    toast(e.message, true);
    _endHold();
  });
  // 兜底：即便指针抬起事件丢失，也不会让云台一直转下去。
  _holdTimer = setTimeout(_endHold, MAX_HOLD_MS);
}

function _bindHold(btn, pan, tilt) {
  const down = e => {
    e.preventDefault();
    try { btn.setPointerCapture(e.pointerId); } catch (err) {}
    _startHold(pan, tilt, btn);
  };
  const up = e => {
    e.preventDefault();
    if (_holding && _holding.btn === btn) _endHold();
  };
  btn.addEventListener('pointerdown', down);
  btn.addEventListener('pointerup', up);
  btn.addEventListener('pointercancel', up);
  btn.addEventListener('lostpointercapture', up);
  btn.addEventListener('contextmenu', e => e.preventDefault());
  _unloadFns.push(() => {
    btn.removeEventListener('pointerdown', down);
    btn.removeEventListener('pointerup', up);
    btn.removeEventListener('pointercancel', up);
    btn.removeEventListener('lostpointercapture', up);
    btn.removeEventListener('contextmenu', e => e.preventDefault());
  });
}

function _renderUnavailable(bar, reason) {
  bar.innerHTML = `<div class="ptz-meta">${esc(reason || '当前摄像头没有可用的控制驱动')}</div>`;
}

function _renderPresets(bar, cameraId) {
  const wrap = bar.querySelector('[data-ptz-presets]');
  if (!wrap) return;
  api(`/api/camera-control/cameras/${encodeURIComponent(cameraId)}/presets`, {
    method: 'POST', body: JSON.stringify({ action: 'list' }),
  }).then(data => {
    if (_cameraId !== cameraId) return;
    const list = Array.isArray(data) ? data : (data.presets || data.items || []);
    const sel = wrap.querySelector('select');
    if (!sel) return;
    sel.innerHTML = list.map(p => {
      const token = typeof p === 'string' ? p : (p.token || p.id || '');
      const name = typeof p === 'string' ? p : (p.name || p.token || p.id || '');
      return `<option value="${esc(token)}">${esc(name)}</option>`;
    }).join('');
    wrap.style.display = list.length ? 'flex' : 'none';
    wrap.dataset.loaded = '1';
  }).catch(() => { wrap.style.display = 'none'; });
}

function _renderControls(bar, info) {
  const caps = info.capabilities || {};
  const driver = info.driver || {};
  const pad = caps.pan_tilt ? `<div class="ptz-pad">
      <button class="btn ptz-up" data-dir="up" title="向上">▲</button>
      <button class="btn ptz-left" data-dir="left" title="向左">◀</button>
      <button class="btn ptz-stop" data-dir="stop" title="停止">■</button>
      <button class="btn ptz-right" data-dir="right" title="向右">▶</button>
      <button class="btn ptz-down" data-dir="down" title="向下">▼</button>
    </div>` : '';
  const presets = caps.presets ? `<span class="ptz-extra" data-ptz-presets style="display:none">
      <select aria-label="预置点"></select>
      <button class="btn sm" data-ptz-goto>跳转</button>
    </span>` : '';
  const home = caps.home ? `<button class="btn sm" data-ptz-home>归位</button>` : '';
  bar.innerHTML = `<div class="ptz-meta">云台控制 · ${esc(driver.label || driver.name || '')}</div>${pad}
    <div class="ptz-extra">${presets}${home}</div>`;

  const dirs = {
    up: [0, STEP], down: [0, -STEP], left: [-STEP, 0], right: [STEP, 0],
  };
  Object.entries(dirs).forEach(([dir, [pan, tilt]]) => {
    const btn = bar.querySelector(`[data-dir="${dir}"]`);
    if (btn) _bindHold(btn, pan, tilt);
  });
  const stopBtn = bar.querySelector('[data-dir="stop"]');
  if (stopBtn) {
    const onClick = () => _post('stop').catch(e => toast(e.message, true));
    stopBtn.addEventListener('click', onClick);
    _unloadFns.push(() => stopBtn.removeEventListener('click', onClick));
  }
  const gotoBtn = bar.querySelector('[data-ptz-goto]');
  if (gotoBtn) {
    const onClick = () => {
      const token = bar.querySelector('[data-ptz-presets] select').value;
      if (!token) return toast('请先选择预置点', true);
      _post('presets', { action: 'goto', token }).then(() => toast('已跳转预置点')).catch(e => toast(e.message, true));
    };
    gotoBtn.addEventListener('click', onClick);
    _unloadFns.push(() => gotoBtn.removeEventListener('click', onClick));
    _renderPresets(bar, _cameraId);
  }
  const homeBtn = bar.querySelector('[data-ptz-home]');
  if (homeBtn) {
    const onClick = () => _post('home').then(() => toast('已归位')).catch(e => toast(e.message, true));
    homeBtn.addEventListener('click', onClick);
    _unloadFns.push(() => homeBtn.removeEventListener('click', onClick));
  }
}

export function unloadLiveControls() {
  if (_holding) _endHold();
  clearTimeout(_holdTimer);
  _holdTimer = null;
  _unloadFns.forEach(fn => { try { fn(); } catch (e) {} });
  _unloadFns = [];
  _cameraId = null;
  const bar = document.getElementById('liveControlBar');
  if (bar) bar.innerHTML = '';
}

export async function loadLiveControls(cameraId) {
  unloadLiveControls();
  _cameraId = cameraId;
  const bar = document.getElementById('liveControlBar');
  if (!bar) return;
  bar.innerHTML = '<div class="ptz-meta">正在检测摄像头控制能力…</div>';
  try {
    const info = await api(`/api/camera-control/cameras/${encodeURIComponent(cameraId)}`);
    if (_cameraId !== cameraId) return;
    if (!info.available) return _renderUnavailable(bar, info.reason);
    _renderControls(bar, info);
  } catch (e) {
    if (_cameraId === cameraId) _renderUnavailable(bar, '控制能力查询失败：' + (e && e.message ? e.message : e));
  }
}

/* 弹窗关闭时兜底停止，避免按住方向键后直接 Esc 关闭导致云台不停。 */
window.addEventListener('blur', () => { if (_holding) _endHold(); });
