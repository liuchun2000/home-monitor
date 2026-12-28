/* 摄像头管理：新增/编辑/删除、规则绑定与参数覆盖、通知策略、连接寿命。 */
import { $, S, api, esc, maskUrlPassword, toast, togglePwd, uiConfirm } from './core.js';
import { openLiveStream } from './media.js';
import { fillSpaceSelect } from './spaces.js';
import { cooldownKind, cooldownReason, cooldownRemaining, tickCooldowns } from './status.js';

/* ---------------- cameras ---------------- */
function boundRuleHtml(cameraId, ruleId, ruleName, entry) {
  const until = entry ? (Number(entry.cooldown_until_wall) || 0) : 0;
  const remain = cooldownRemaining(until);
  const kind = cooldownKind(entry && entry.message);
  return `<span class="rule-binding"><span class="tag rule-name" title="${esc(ruleName || ruleId)}">${esc(ruleName || ruleId)}</span>${remain > 0
    ? `<span class="tag ${kind.cls} cooldown-countdown" data-cooldown-until="${until}" data-cooldown-label="${esc(kind.label)}" data-cooldown-camera="${esc(cameraId)}" data-cooldown-rule="${esc(ruleId)}" title="${esc(cooldownReason(entry.message))}（重置可立即恢复巡检）">${esc(kind.label)} ${remain}s</span><button type="button" class="btn sm" title="仅重置该摄像头下此规则的冷却" onclick="resetCooldown('${esc(cameraId)}','${esc(ruleId)}')">重置</button>`
    : ''}</span>`;
}

function cameraRulesHtml(camera, ruleName, cooldownByRule) {
  return (camera.rules || []).map(r => boundRuleHtml(
    camera.id, r.rule_id, ruleName[r.rule_id] || r.rule_id,
    cooldownByRule.get(JSON.stringify([camera.id, r.rule_id])) || null,
  )).join('') || '<span class="muted">无</span>';
}

function cooldownMapFromStatus(statusRows) {
  const cooldownByRule = new Map();
  for (const row of statusRows || []) {
    for (const rule of row.rules || []) {
      if (rule.state !== 'cooldown') continue;
      const key = JSON.stringify([row.camera_id, rule.rule_id]);
      const prev = cooldownByRule.get(key);
      if (!prev || (Number(rule.cooldown_until_wall) || 0) > (Number(prev.cooldown_until_wall) || 0)) {
        cooldownByRule.set(key, rule);
      }
    }
  }
  return cooldownByRule;
}

export async function loadCameras() {
  [S.cameras, S.spaces, S.rules, S.status] = await Promise.all([
    api('/api/cameras'), api('/api/spaces'), api('/api/rules'), api('/api/status'),
  ]);
  fillSpaceSelect();
  $('camRules').innerHTML = S.rules.map(r =>
    `<label class="chk"><input type="checkbox" value="${r.id}" ${['fall','stranger','pet_appear','window_open','water_leak'].includes(r.id) ? 'checked' : ''}/> ${esc(r.name)}</label>`
  ).join('') || '<span class="muted">先创建规则</span>';

  const spaceName = Object.fromEntries(S.spaces.map(s => [s.id, s.name]));
  const ruleName = Object.fromEntries(S.rules.map(r => [r.id, r.name]));
  const cooldownByRule = cooldownMapFromStatus(S.status);
  $('camBody').className = S.cameras.length ? '' : 'empty';
  if (!S.cameras.length) { $('camBody').textContent = '还没有摄像头。'; return; }
  $('camBody').innerHTML = `<table class="cam-table"><thead><tr><th class="col-cam">名称</th><th class="col-space">空间</th><th class="col-src">来源</th><th class="col-url">拉流地址</th><th class="col-age">连接寿命</th><th class="col-rules">规则</th><th class="col-ops">操作</th></tr></thead><tbody>
    ${S.cameras.map(c => `<tr>
      <td><b>${esc(c.name)}</b><div class="muted" style="font-size:11px">${c.enabled ? '启用' : '停用'}</div>${deviceInfoBriefHtml(c.onvif_info)}</td>
      <td>${esc(spaceName[c.space_id] || '—')}</td>
      <td><span class="tag">${esc(c.source_type)}</span></td>
      <td class="mono" style="word-break:break-all">${esc(maskUrlPassword(c.pull_url) || '—')}</td>
      <td class="mono">${fmtMaxAge(c.stream_max_age_s)}</td>
      <td data-camera-rules="${esc(c.id)}" style="vertical-align:top">${cameraRulesHtml(c, ruleName, cooldownByRule)}</td>
      <td><div class="cam-actions">
        <div class="cam-actions-row">
          <button class="btn sm primary" onclick="openLiveStream('${c.id}')">实时监控</button>
          <button class="btn sm" onclick="editCam('${c.id}')">编辑</button>
          <button class="btn sm" onclick="showDeviceInfo('${c.id}')" title="用拉流地址里的凭据带鉴权读取 ONVIF 设备信息">设备信息</button>
        </div>
        <div class="cam-actions-row">
          <button class="btn sm" onclick="probeCam('${c.id}')">测试流</button>
          <button class="btn sm" onclick="toggleCam('${c.id}', ${!c.enabled})">${c.enabled ? '停用' : '启用'}</button>
          <button class="btn sm danger" onclick="delCam('${c.id}')">删除</button>
        </div>
      </div></td></tr>`).join('')}</tbody></table>`;
  tickCooldowns();
}

/* 每 5 秒只刷新绑定规则的冷却状态，不重建整张表，避免冲掉新增表单里的未保存选择。 */
export async function refreshCameraCooldowns() {
  try {
    S.status = await api('/api/status');
    const ruleName = Object.fromEntries(S.rules.map(r => [r.id, r.name]));
    const cooldownByRule = cooldownMapFromStatus(S.status);
    document.querySelectorAll('[data-camera-rules]').forEach(cell => {
      const camera = S.cameras.find(c => c.id === cell.dataset.cameraRules);
      if (camera) cell.innerHTML = cameraRulesHtml(camera, ruleName, cooldownByRule);
    });
    tickCooldowns();
  } catch (e) { /* 保留上次状态，下一次轮询再试。 */ }
}

/* 连接寿命：空串视为默认 0（关闭周期重建）；非法值回退默认。列表展示 0 显示为“不重建”。 */
export function parseMaxAge(v) {
  if (v === '' || v === null || v === undefined) return 0;
  const n = Number(v);
  if (!Number.isFinite(n) || n < 0) return 0;
  return Math.min(86400, n);
}
export function fmtMaxAge(v) {
  if (v === null || v === undefined) return '<span class="muted">0s</span>';
  const n = Number(v);
  if (n === 0) return '<span class="muted">不重建</span>';
  return esc(String(Number.isInteger(n) ? n : Math.round(n * 10) / 10)) + 's';
}

export async function createCamera() {
  const name = $('camName').value.trim();
  const space_id = $('camSpace').value;
  if (!name) return toast('填个摄像头名', true);
  if (!space_id) return toast('先建一个空间', true);
  const rules = [...$('camRules').querySelectorAll('input:checked')].map(i => ({ rule_id: i.value, enabled: true, overrides: {} }));
  const payload = {
    name, space_id,
    source_type: $('camType').value,
    pull_url: $('camUrl').value.trim(),
    ingest_path: $('camIngest').value.trim(),
    stream_max_age_s: parseMaxAge($('camMaxAge').value),
    // 新增默认 None=沿用全局；全局 CAMWATCH_TRACK_ENABLED 默认 0，因此默认不开。
    // 需要时再到编辑弹窗的「高级配置」里改为强制开/关。
    enabled: true, track_enabled: null, rules,
  };
  try {
    await api('/api/cameras', { method: 'POST', body: JSON.stringify(payload) });
    $('camName').value = ''; $('camUrl').value = ''; $('camIngest').value = ''; $('camMaxAge').value = '0';
    toast('已新增，管道即将启动'); loadCameras();
  } catch (e) { toast(e.message, true); }
}

/* 摄像头级参数覆盖：可按机位微调的字段子集（必须是后端 OVERRIDE_FIELDS 白名单内的键）。
   核心是 face_min_px——不同机位人脸大小差异大；其余人脸门控字段一并给出，便于同链路微调。
   kind 决定输入控件：number=可空数字(留空=不覆盖)、bool=三态(沿用/强制开/强制关)。 */
export const CAM_OVERRIDE_FIELDS = [
  ['face_min_px',          '人脸最小像素(px)', 'number', '留空=沿用规则值(规则未设则用全局 CAMWATCH_FACE_MIN_PX)。按 全局→规则→摄像头 逐级覆盖，以更精确层级为准，可放宽可收紧。'],
  ['face_threshold',       '人脸相似度阈值',    'number', '留空=沿用规则值。合法 0~1。'],
  ['use_face',             '启用人脸初筛',      'bool',   '沿用=跟规则；强制开/关=本摄像头覆盖。'],
  ['face_authoritative',   '以人脸比对为准',    'bool',   '沿用=跟规则；强制开=本路不调用 VLM，直接按人脸判。'],
];

/* 渲染某条绑定规则的覆盖参数块。bound=该摄像头已有的 CameraRule 对象。 */
export function camOverrideBlockHtml(rule, bound) {
  const ov = (bound && bound.overrides) || {};
  const fields = CAM_OVERRIDE_FIELDS.map(([key, label, kind, tip]) => {
    const inputId = `ceOv_${rule.id}_${key}`;
    let ctrl;
    if (kind === 'bool') {
      const cur = ov[key];
      const val = cur === true ? '1' : (cur === false ? '0' : '');
      ctrl = `<select id="${inputId}"><option value="">沿用规则</option><option value="1" ${val === '1' ? 'selected' : ''}>强制开</option><option value="0" ${val === '0' ? 'selected' : ''}>强制关</option></select>`;
    } else {
      const v = (ov[key] === undefined || ov[key] === null) ? '' : String(ov[key]);
      ctrl = `<input id="${inputId}" type="number" value="${esc(v)}" title="${esc(tip)}" placeholder="沿用" />`;
    }
    return `<div class="field"><label title="${esc(tip)}">${esc(label)}</label>${ctrl}</div>`;
  }).join('');
  return `<details class="adv-group"><summary>${esc(rule.name)} <span class="muted">· 本路覆盖参数（点击展开）</span></summary>
    <div class="formgrid">${fields}</div></details>`;
}

/* 打开摄像头编辑弹窗：所有字段 + 事件规则绑定都可改 */
export function editCam(id) {
  const c = S.cameras.find(x => x.id === id);
  if (!c) return;
  S.editingCamera = c;
  $('cameraModalTitle').textContent = '编辑摄像头 · ' + c.name;
  const typeOpts = ['direct', 'mediamtx', 'file', 'device'].map(t =>
    `<option value="${t}" ${c.source_type === t ? 'selected' : ''}>${t}</option>`).join('');
  const spaceOpts = S.spaces.map(s =>
    `<option value="${s.id}" ${c.space_id === s.id ? 'selected' : ''}>${esc(s.name)}</option>`).join('');
  $('cameraForm').innerHTML = `
    <div class="field"><label>名称</label><input id="ceName" value="${esc(c.name)}" /></div>
    <div class="field"><label>所属空间</label><select id="ceSpace">${spaceOpts}</select></div>
    <div class="field"><label>来源类型</label><select id="ceType">${typeOpts}</select></div>
    <div class="field"><label>拉流地址 pull_url</label><div class="pwd-wrap"><input id="ceUrl" type="password" value="${esc(c.pull_url || '')}" placeholder="rtsp://user:password@192.168.1.10:554/stream1" autocomplete="off" /><button type="button" class="pwd-eye" onclick="togglePwd('ceUrl', this)" title="显示密码">显示</button></div></div>
    <div class="field"><label>推流路径 ingest_path</label><input id="ceIngest" value="${esc(c.ingest_path || '')}" placeholder="cam_front_door（mediamtx 用）" /></div>
    <div class="field"><label>连接最大寿命（秒）<span class="muted" style="font-weight:400"> · 0=不周期重建</span></label><input id="ceMaxAge" type="number" min="0" max="86400" step="1" value="${esc(String(c.stream_max_age_s ?? 0))}" title="每路独立配置；到期在巡检期重建连接以清除累积解码错误。0=一直沿用同一条连接，不按寿命主动重建。" /></div>
    <div class="field"><label>启用状态</label><label class="chk"><input id="ceEnabled" type="checkbox" ${c.enabled ? 'checked' : ''}/> 启用该摄像头</label></div>`;
  /* 高级配置：三态还原。null=沿用全局；true=强制开；false=强制关。 */
  $('ceTrack').value = c.track_enabled === true ? '1' : (c.track_enabled === false ? '0' : '');
  const bound = Object.fromEntries((c.rules || []).map(r => [r.rule_id, r]));
  $('cameraRuleList').innerHTML = S.rules.length
    ? S.rules.map(r => `<label class="chk"><input type="checkbox" data-rule="${r.id}" ${bound[r.id] ? 'checked' : ''}/> ${esc(r.name)}</label>`).join('')
    : '<span class="muted">暂无规则，请先到「事件规则」页创建</span>';
  // 覆盖区只渲染当前已绑定的规则；未勾选的规则不展示（保存时也只有勾选的才落 overrides）
  const boundRules = S.rules.filter(r => bound[r.id]);
  $('cameraOverrides').innerHTML = boundRules.length
    ? boundRules.map(r => camOverrideBlockHtml(r, bound[r.id])).join('')
    : '<span class="muted">先在上方勾选规则并保存，即可为该规则设置本路覆盖参数。</span>';
  /* A 组：通知策略回填（null=沿用全局，不勾选自定义） */
  const np = c.notify_policy || null;
  $('ceNotifyEnabled').checked = !!np;
  $('ceNotifyDedup').value = np ? (np.dedup_window_s ?? 0) : 0;
  $('ceNotifyScope').value = np ? (np.dedup_scope || 'rule') : 'rule';
  $('ceNotifySummary').checked = !!(np && np.summary_notify);
  renderQuietRows(np ? (np.quiet_windows || []) : []);
  $('cameraModal').classList.add('on');
}

/* ---------------- A 组：通知策略行（静默时段增删） ---------------- */
export function quietRowHtml(w) {
  w = w || {};
  const days = Array.isArray(w.days) ? w.days.join(',') : '';
  return `<div class="row quiet-row" style="gap:8px;margin-top:6px;align-items:center">
    <input class="q-start" type="time" value="${esc(w.start || '22:00')}" />
    <span>-</span>
    <input class="q-end" type="time" value="${esc(w.end || '07:00')}" />
    <input class="q-days" placeholder="每天(留空) 或 0=周一…6=周日" style="width:180px" value="${esc(days)}" title="留空=每天；否则逗号分隔星期序号，0=周一…6=周日" />
    <label class="chk"><input class="q-crit" type="checkbox" ${w.allow_critical === false ? '' : 'checked'}/> critical 穿透</label>
    <button type="button" class="btn sm danger" onclick="this.closest('.quiet-row').remove()">删除</button>
  </div>`;
}
export function addQuietRow(w) {
  $('ceQuietRows').insertAdjacentHTML('beforeend', quietRowHtml(w));
}
export function renderQuietRows(list) {
  $('ceQuietRows').innerHTML = (list || []).map(quietRowHtml).join('');
}
export function collectQuietRows() {
  return [...$('ceQuietRows').querySelectorAll('.quiet-row')].map(row => {
    const days = row.querySelector('.q-days').value.trim()
      .split(',').map(s => s.trim()).filter(s => s !== '').map(Number)
      .filter(n => Number.isInteger(n) && n >= 0 && n <= 6);
    return {
      start: row.querySelector('.q-start').value,
      end: row.querySelector('.q-end').value,
      days,
      allow_critical: row.querySelector('.q-crit').checked,
    };
  }).filter(w => w.start && w.end);
}

/* 三态下拉 → None/true/false：
   ''=沿用全局(None，默认项) | '1'=强制开 | '0'=强制关。
   默认项配合全局 CAMWATCH_TRACK_ENABLED=0，保证未配置时不开。 */
export function parseTrackEnabled(v) {
  return v === '1' ? true : (v === '0' ? false : null);
}

export function closeCameraModal() { $('cameraModal').classList.remove('on'); S.editingCamera = null; }

export async function saveCamera() {
  const c = S.editingCamera;
  if (!c) return;
  const name = $('ceName').value.trim();
  if (!name) return toast('填个摄像头名', true);
  const space_id = $('ceSpace').value;
  if (!space_id) return toast('先建一个空间', true);
  const bound = Object.fromEntries((c.rules || []).map(r => [r.rule_id, r]));
  const rules = [...$('cameraRuleList').querySelectorAll('input[data-rule]:checked')].map(i => {
    const old = bound[i.dataset.rule];
    // 保留旧 overrides 里未在 UI 暴露的键（未来新增字段/历史数据），只覆盖本弹窗暴露的字段
    const overrides = { ...(old ? (old.overrides || {}) : {}) };
    for (const [key, , kind] of CAM_OVERRIDE_FIELDS) {
      const el = $('ceOv_' + i.dataset.rule + '_' + key);
      if (!el) continue;
      if (kind === 'bool') {
        if (el.value === '') delete overrides[key];           // 沿用规则 → 不写入覆盖
        else overrides[key] = el.value === '1';
      } else {
        const raw = el.value.trim();
        if (raw === '') delete overrides[key];               // 留空 → 不覆盖，用规则/全局值
        else overrides[key] = Number(raw);
      }
    }
    return { rule_id: i.dataset.rule, enabled: old ? old.enabled : true, overrides };
  });
  const payload = {
    name, space_id,
    source_type: $('ceType').value,
    pull_url: $('ceUrl').value.trim(),
    ingest_path: $('ceIngest').value.trim(),
    stream_max_age_s: parseMaxAge($('ceMaxAge').value),
    enabled: $('ceEnabled').checked,
    track_enabled: parseTrackEnabled($('ceTrack').value),
    notify_policy: $('ceNotifyEnabled').checked ? {
      enabled: true,
      quiet_windows: collectQuietRows(),
      dedup_window_s: Math.max(0, Number($('ceNotifyDedup').value) || 0),
      dedup_scope: $('ceNotifyScope').value,
      summary_notify: $('ceNotifySummary').checked,
    } : null,
    rules,
  };
  try {
    await api(`/api/cameras/${c.id}`, { method: 'PUT', body: JSON.stringify(payload) });
    closeCameraModal(); toast('已保存，管道已热更新'); loadCameras();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- ONVIF 设备信息（已添加摄像头，带鉴权读取并缓存） ---------------- */
const DEVICE_INFO_FIELDS = [
  ['manufacturer', '厂商'],
  ['model', '型号'],
  ['serial_number', '序列号'],
  ['firmware_version', '固件版本'],
  ['hardware_id', '硬件 ID'],
  ['xaddr', 'ONVIF 服务地址'],
  ['fetched_at', '获取时间'],
];

function deviceInfoBriefHtml(info) {
  if (!info) return '';
  const parts = [info.manufacturer, info.model].filter(Boolean).join(' / ');
  const sn = info.serial_number ? ` · SN ${info.serial_number}` : '';
  const text = (parts + sn).trim();
  return text ? `<div class="muted mono" style="font-size:11px;word-break:break-all" title="已缓存的 ONVIF 设备信息">${esc(text)}</div>` : '';
}

function deviceInfoTableHtml(info) {
  if (!info || !Object.keys(info).length) return '<span class="muted" style="font-size:12px">暂无设备信息。</span>';
  return `<table><tbody>${DEVICE_INFO_FIELDS.map(([k, label]) => `<tr>
    <td style="width:130px;color:var(--muted)">${esc(label)}</td>
    <td class="mono" style="word-break:break-all">${esc(info[k] || '—')}</td>
  </tr>`).join('')}</tbody></table>`;
}

export function closeDeviceInfoModal() { $('deviceInfoModal').classList.remove('on'); }

export async function showDeviceInfo(id) {
  const c = S.cameras.find(x => x.id === id);
  if (!c) return;
  $('deviceInfoTitle').textContent = 'ONVIF 设备信息 · ' + c.name;
  $('deviceInfoBody').innerHTML = '<span class="muted" style="font-size:12px">正在用该摄像头拉流地址中的凭据鉴权读取…</span>';
  $('deviceInfoModal').classList.add('on');
  try {
    const r = await api('/api/onvif/device-info', {
      method: 'POST', body: JSON.stringify({ camera_id: id }),
    });
    const banner = r.ok
      ? '<div class="adv" style="margin-bottom:10px">已通过 ONVIF GetDeviceInformation 读取并缓存，后续 ONVIF 发现列表中该设备会直接显示这些信息。</div>'
      : `<div class="adv" style="margin-bottom:10px;color:var(--danger,#b91c1c)">${esc(r.message || '获取失败')}${r.info && Object.keys(r.info).length ? '（以下为上次缓存的信息）' : ''}</div>`;
    $('deviceInfoBody').innerHTML = banner + deviceInfoTableHtml(r.info);
    if (r.ok) loadCameras();
  } catch (e) {
    $('deviceInfoBody').innerHTML = `<div class="adv" style="color:var(--danger,#b91c1c)">${esc(e.message)}</div>`;
  }
}

export async function probeCam(id) {
  toast('正在打开流…');
  try {
    const r = await api(`/api/cameras/${id}/probe`, { method: 'POST' });
    toast(r.ok ? `连接正常 ${r.width}×${r.height} @${r.fps.toFixed(1)}fps` : `失败：${r.message}`, !r.ok);
  } catch (e) { toast(e.message, true); }
}

export async function toggleCam(id, enabled) {
  try { await api(`/api/cameras/${id}`, { method: 'PUT', body: JSON.stringify({ enabled }) }); toast(enabled ? '已启用' : '已停用'); loadCameras(); }
  catch (e) { toast(e.message, true); }
}

export async function delCam(id) {
  if (!(await uiConfirm('删除该摄像头及其运行中的管道？', { title: '删除摄像头', okText: '删除', danger: true }))) return;
  try { await api(`/api/cameras/${id}`, { method: 'DELETE' }); toast('已删除'); loadCameras(); }
  catch (e) { toast(e.message, true); }
}
