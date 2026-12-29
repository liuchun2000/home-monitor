/* 事件规则：列表、表单渲染（RLM 字段元数据）、校验与保存。 */
import { $, S, api, esc, toast, uiConfirm } from './core.js';

/* ---------------- rules ---------------- */
export async function loadRules() {
  [S.rules, S.petStatus] = await Promise.all([
    api('/api/rules'),
    api('/api/pets/status').catch(() => S.petStatus || []),
  ]);
  $('ruleBody').className = '';
  $('ruleBody').innerHTML = `<table><thead><tr>
      <th>规则</th><th>触发</th><th>巡检 / 加密</th><th>窗口</th><th>P1 初筛</th><th>阈值</th><th></th>
    </tr></thead><tbody>${S.rules.map(r => `<tr>
      <td><b>${esc(r.name)}</b><div class="muted" style="font-size:11px">${esc(r.id)} · ${esc(r.severity)}</div></td>
      <td><span class="tag">${r.trigger_mode}</span><div class="mono muted" style="font-size:11px">${(r.trigger_classes || []).join(',') || '定时'}</div></td>
      <td class="mono">${r.idle_interval_s}s / ${r.active_interval_s}s</td>
      <td class="mono">${r.window_s}s · ${r.vlm_max_frames}帧</td>
      <td>${r.use_pose ? '<span class="tag info">姿态</span>' : ''}${r.use_face ? '<span class="tag info">人脸</span>' : ''}${!r.use_pose && !r.use_face ? '<span class="muted">—</span>' : ''}</td>
      <td class="mono">${r.confidence_threshold}</td>
      <td style="white-space:nowrap">
        <button class="btn sm" onclick="editRule('${r.id}')">编辑</button>
        <button class="btn sm danger" onclick="delRule('${r.id}')">删除</button>
      </td></tr>`).join('')}</tbody></table>
    <div class="row" style="margin-top:14px"><button class="btn" onclick="newRule()">+ 新建规则</button></div>`;
}

/* P2：VLM 输出契约默认值——权威在后端 rule_specs.py，经 GET /api/meta/defaults 拉取。
   下方 FALLBACK 仅在接口不可达时兜底，避免新建规则完全不可用；正常路径一律用后端值。 */
export const FALLBACK_VLM_SCHEMA = { type: 'object', properties: {
  is_event: { type: 'boolean', description: '画面中是否正在发生该事件' },
  confidence: { type: 'number', minimum: 0, maximum: 1 },
  reason: { type: 'string', description: '判断依据，简短' },
  description: { type: 'string', description: '画面内容客观描述' }
}, required: ['is_event', 'confidence', 'reason'] };
export let RULE_DEFAULTS = { vlm_schema: FALLBACK_VLM_SCHEMA, vlm_prompt: '' };

/* 规则字段元数据：单一事实来源为后端 rule_specs.py，经 GET /api/schema/rules 拉取。
   RULE_FIELDS / RULE_FIELD_LIMITS / GATED_FIELDS / GATE_CONTROLS / RULE_HINTS 均由
   applyRuleSchema() 从接口响应派生，前端不维护第二份硬编码。 */
export let RULE_FIELDS = [];
export let RULE_FIELD_LIMITS = {};
export let GATED_FIELDS = {};
export let GATE_CONTROLS = [];
export let RULE_HINTS = [];
export let RULE_SCHEMA_READY = false;

export function applyRuleSchema(payload) {
  const fields = Array.isArray(payload && payload.fields) ? payload.fields : [];
  // 表单字段四元组：[key, label, kind, section]；section 仅 common/advanced 两档
  RULE_FIELDS = fields.map(f => [f.field, f.label, f.type, f.section === 'advanced' ? 'advanced' : 'common']);
  const limits = {};
  const gates = {};
  for (const f of fields) {
    if (f.limit) limits[f.field] = { ...f.limit, tip: f.tip || f.limit.tip || '' };
    if (f.gate) gates[f.field] = f.gate;
  }
  RULE_FIELD_LIMITS = limits;
  GATED_FIELDS = gates;
  const ctrls = [...new Set(Object.values(gates).filter(g => g && !g.startsWith('trigger_mode:')))];
  if (fields.some(f => f.field === 'trigger_mode')) ctrls.push('trigger_mode');
  GATE_CONTROLS = ctrls;
  RULE_HINTS = Array.isArray(payload && payload.hints) ? payload.hints : [];
  RULE_SCHEMA_READY = RULE_FIELDS.length > 0;
  return RULE_SCHEMA_READY;
}

export async function loadRuleDefaults() {
  const [defaults, schema] = await Promise.allSettled([
    api('/api/meta/defaults'),
    api('/api/schema/rules'),
  ]);
  if (defaults.status === 'fulfilled') RULE_DEFAULTS = defaults.value;
  /* 接口不可达时保留兜底值，不阻断页面；规则表单会因元数据未就绪给出提示。 */
  if (schema.status === 'fulfilled') applyRuleSchema(schema.value);
  else console.error('规则字段元数据加载失败:', schema.reason);
}

/* 表单顶部的关联说明：文案由后端 RULE_FIELD_HINTS 提供，这里只做转义与轻量排版
   （反引号转 <code>，首个「：」前加粗）。 */
function hintHtml(h) {
  const text = esc(h).replace(/`([^`]+)`/g, '<code>$1</code>');
  const i = text.indexOf('：');
  return (i > 0 && i <= 24) ? `<b>${text.slice(0, i)}</b>：${text.slice(i + 1)}` : text;
}
export function ruleHintsHtml() {
  if (!RULE_HINTS.length) return '';
  return `<div class="field full"><label>参数关联（保存前请确认）</label>
    <div style="font-size:11px;line-height:1.7;color:var(--muted);padding:8px 10px;border:1px solid var(--line);border-radius:8px">
      ${RULE_HINTS.map(h => '· ' + hintHtml(h)).join('<br>\n      ')}
    </div></div>`;
}

export function validateRulePayload(p) {
  const errs = [];
  for (const [key, lim] of Object.entries(RULE_FIELD_LIMITS)) {
    if (!(key in p)) continue;
    if (p[key] === null) continue; // 可空字段（如 face_min_px 留空=用全局）
    const v = Number(p[key]);
    if (!Number.isFinite(v)) { errs.push(`${key} 不是有效数字`); continue; }
    if (v < lim.min || v > lim.max) errs.push(`${key} 应在 ${lim.min}~${lim.max}${lim.unit || ''}`);
  }
  if ((p.trigger_mode === 'object' || p.trigger_mode === 'motion') && Number(p.window_s) <= 0)
    errs.push('object/motion 模式要求「窗口时长」>0；单帧快照请改用 schedule 模式');
  if (Number(p.window_s) > 0 && Number(p.active_interval_s) >= Number(p.window_s))
    errs.push('「触发后周期」必须小于「窗口时长」，否则窗口只有 1 帧');
  /* P2：判定字段/置信字段/命中值 与 Schema 联动校验 */
  let schema = null;
  try { schema = p.vlm_schema ? (typeof p.vlm_schema === 'string' ? JSON.parse(p.vlm_schema) : p.vlm_schema) : null; }
  catch (e) { errs.push('「VLM 输出 Schema」不是合法 JSON'); }
  if (schema) {
    const props = (schema && typeof schema === 'object') ? (schema.properties || {}) : {};
    if (Object.keys(props).length) {
      if (!(p.verdict_key in props)) errs.push(`判定字段 ${p.verdict_key} 不在 Schema.properties 中`);
      if (!(p.confidence_key in props)) errs.push(`置信字段 ${p.confidence_key} 不在 Schema.properties 中`);
      const typ = (props[p.verdict_key] || {}).type;
      const val = String(p.verdict_value).toLowerCase();
      if (typ === 'boolean' && !['true', 'false', '1', '0'].includes(val))
        errs.push(`判定字段是 boolean，「判定命中值」应为 true/false，当前 ${p.verdict_value}`);
    } else errs.push('「VLM 输出 Schema」缺少 properties');
  }
  return errs;
}

/* 门控联动：GATED_FIELDS/GATE_CONTROLS 由 /api/schema/rules 的 gate 字段派生
   （'use_pose' = 该 checkbox 勾选时显示；'trigger_mode:motion' = 下拉等于该值时显示）。 */

export function gateSatisfied(gate, view) {
  if (gate.startsWith('trigger_mode:')) return view.trigger_mode === gate.slice(13);
  return !!view[gate];
}

/* 切换开关/触发方式后，即时显示或隐藏被门控的字段。 */
export function syncGatedFields() {
  document.querySelectorAll('#ruleForm [data-gate]').forEach(el => {
    const gate = el.getAttribute('data-gate');
    let show;
    if (gate.startsWith('trigger_mode:')) {
      const sel = $('rf_trigger_mode');
      show = !!(sel && sel.value === gate.slice(13));
    } else {
      const sw = $('rf_' + gate);
      show = !!(sw && sw.checked);
    }
    el.style.display = show ? '' : 'none';
  });
}

export function fieldHtml(f, v, view) {
  const [key, label, kind] = f;
  const id = 'rf_' + key;
  const gate = GATED_FIELDS[key] || '';
  const gateAttr = gate ? ` data-gate="${esc(gate)}"` : '';
  const hidden = gate && view && !gateSatisfied(gate, view) ? ' style="display:none"' : '';
  const onChange = GATE_CONTROLS.includes(key) ? ' onchange="syncGatedFields()"' : '';
  if (kind === 'bool') return `<div class="field"${gateAttr}${hidden}><label>${label}</label><label class="chk"><input id="${id}" type="checkbox" ${v ? 'checked' : ''}${onChange}/> 开启</label></div>`;
  if (kind === 'textarea' || kind === 'json') return `<div class="field full"${gateAttr}${hidden}><label>${label}</label><textarea id="${id}" rows="${kind === 'json' ? 8 : 5}" ${kind === 'json' ? 'class="mono" spellcheck="false"' : ''}>${esc(v || '')}</textarea></div>`;
  if (kind.startsWith('select:')) {
    const opts = kind.slice(7).split(',');
    return `<div class="field"${gateAttr}${hidden}><label>${label}</label><select id="${id}"${onChange}>${opts.map(o => `<option value="${o}" ${v === o ? 'selected' : ''}>${o}</option>`).join('')}</select></div>`;
  }
  if (kind === 'csv') {
    const onInput = key === 'trigger_classes' ? ' oninput="updateRuleCooldownHint()"' : '';
    return `<div class="field"${gateAttr}${hidden}><label>${label}</label><input id="${id}" value="${esc((v || []).join(','))}"${onInput} /></div>`;
  }
  if (kind === 'number') {
    const lim = RULE_FIELD_LIMITS[key];
    const attrs = lim
      ? `min="${lim.min}" max="${lim.max}" step="${lim.step}" title="${esc(lim.tip)}"`
      : 'step="0.01"';
    const onInput = key === 'cooldown_s' ? ' oninput="updateRuleCooldownHint()"' : '';
    return `<div class="field"${gateAttr}${hidden}><label>${label} <span class="muted">${lim ? `${lim.min}~${lim.max}${lim.unit || ''}` : ''}</span></label><input id="${id}" type="number" ${attrs} value="${esc(v ?? '')}"${onInput} /></div>`;
  }
  return `<div class="field"${gateAttr}${hidden}><label>${label}</label><input id="${id}" type="text" value="${esc(v ?? '')}" /></div>`;
}

/* 渲染规则表单：通用配置直接展开，高级配置放在默认收起的 <details> 里。
   <details> 收起时输入框仍在 DOM 中，saveRule() 可照常读写。 */
export function renderRuleForm(v) {
  // P2：把对象/布尔值转成表单可编辑的文本（保存时再还原）
  const view = { ...v };
  if (view.vlm_schema && typeof view.vlm_schema === 'object') view.vlm_schema = JSON.stringify(view.vlm_schema, null, 2);
  if (typeof view.verdict_value === 'boolean') view.verdict_value = String(view.verdict_value);
  const common = RULE_FIELDS.filter(f => f[3] !== 'advanced');
  const advanced = RULE_FIELDS.filter(f => f[3] === 'advanced');
  return `
    <div class="section-title">通用配置</div>
    <div class="formgrid">${common.map(f => fieldHtml(f, view[f[0]], view)).join('')}</div>
    <div id="ruleCooldownHint" class="hint" style="margin-top:8px"></div>
    <details class="adv-group">
      <summary>高级配置 <span class="muted">采样周期、VLM 与各类阈值等（需 IT / 大模型知识，点击展开）</span></summary>
      <div class="formgrid">
        ${advanced.map(f => fieldHtml(f, view[f[0]], view)).join('')}
        ${ruleHintsHtml()}
      </div>
    </details>`;
}

/* 宠物规则冷却与宠物丢失阈值的关系提示（软校验，不阻止保存）。
   仅针对已绑定生效摄像头覆盖的空间内宠物；无冲突时保留一般性提醒。 */
export function updateRuleCooldownHint() {
  const box = $('ruleCooldownHint');
  if (!box) return;
  const cooldown = Number($('rf_cooldown_s') ? $('rf_cooldown_s').value : 0);
  const classes = String($('rf_trigger_classes') ? $('rf_trigger_classes').value : '')
    .split(',').map(x => x.trim().toLowerCase()).filter(Boolean);
  const ruleId = (S.editing && S.editing.id) || '';
  const petRule = ruleId === 'pet_appear' || classes.some(c => c === 'cat' || c === 'dog');
  if (!petRule) { box.innerHTML = ''; return; }
  const note = '宠物丢失阈值应大于规则冷却（建议再留出分析延迟与评估周期）；同空间多路摄像头可互补，不作强制限制。';
  const boundSpaces = new Set();
  if (ruleId) {
    for (const cam of S.cameras || []) {
      if (!cam.enabled) continue;
      if ((cam.rules || []).some(b => b.rule_id === ruleId && b.enabled !== false)) boundSpaces.add(cam.space_id);
    }
  }
  const conflicts = (S.petStatus || []).filter(p => {
    if (p.enabled === false || !boundSpaces.has(p.space_id)) return false;
    const th = Number(p.effective_lost_after_s);
    return Number.isFinite(th) && cooldown > 0 && th <= cooldown;
  });
  if (!conflicts.length) {
    box.innerHTML = `<span class="muted">${esc(note)}</span>`;
    return;
  }
  const names = conflicts.map(p =>
    `${p.name}（${petSpaceLabel(p.space_id)}，阈值 ${esc(String(p.effective_lost_after_s))}s）`
  ).join('、');
  box.innerHTML = `<span class="tag warn">阈值≤冷却</span> 当前冷却 ${esc(String(cooldown))}s 不小于 ${esc(names)} 的丢失阈值；单路覆盖时可能误判丢失，可继续保存。`
    + `<div class="muted" style="margin-top:4px">${esc(note)}</div>`;
}

function petSpaceLabel(id) {
  const sp = (S.spaces || []).find(s => s.id === id);
  return sp ? sp.name : (id || '—');
}

export function editRule(id) {
  const r = S.rules.find(x => x.id === id);
  if (!r) return;
  if (!RULE_SCHEMA_READY) { toast('规则字段元数据未就绪，请刷新页面重试', true); return; }
  S.editing = { mode: 'edit', id };
  $('ruleModalTitle').textContent = '编辑规则 · ' + r.name;
  $('ruleForm').innerHTML = renderRuleForm(r);
  syncGatedFields();
  updateRuleCooldownHint();
  $('ruleModal').classList.add('on');
}

export function newRule() {
  if (!RULE_SCHEMA_READY) { toast('规则字段元数据未就绪，请刷新页面重试', true); return; }
  const blank = { name: '新规则', trigger_mode: 'object', trigger_classes: ['person'], idle_interval_s: 5, active_interval_s: 0.3,
    pre_buffer_s: 1, window_s: 3, vlm_max_frames: 6, confidence_threshold: 0.6, cooldown_s: 10, severity: 'medium',
    use_pose: false, pose_fall_threshold: 0.6, pose_confirm_s: 1.5, use_face: false, face_threshold: 0.45,
    face_empty_as_stranger: true, face_authoritative: false,
    motion_hold_s: 8, motion_threshold: 0.02, candidate_first: false, candidate_notify: true,
    verdict_key: 'is_event', verdict_value: 'true', confidence_key: 'confidence',
    vlm_schema: JSON.stringify(RULE_DEFAULTS.vlm_schema, null, 2),
    save_evidence: true, vlm_prompt: '' };
  S.editing = { mode: 'new' };
  $('ruleModalTitle').textContent = '新建规则';
  $('ruleForm').innerHTML = renderRuleForm(blank);
  syncGatedFields();
  updateRuleCooldownHint();
  $('ruleModal').classList.add('on');
}

export function closeRuleModal() { $('ruleModal').classList.remove('on'); S.editing = null; }

export async function saveRule() {
  const payload = {};
  for (const [key, , kind] of RULE_FIELDS) {
    const el = $('rf_' + key);
    if (!el) continue;
    if (kind === 'bool') payload[key] = el.checked;
    else if (kind === 'csv') payload[key] = el.value.split(',').map(s => s.trim()).filter(Boolean);
    else if (kind === 'number') {
      // face_min_px 留空=用全局值，传 null；其它 number 字段空串仍按 0 处理（旧行为）
      if (key === 'face_min_px' && el.value.trim() === '') payload[key] = null;
      else payload[key] = Number(el.value);
    }
    else if (kind === 'json') {
      try { payload[key] = JSON.parse(el.value); }
      catch (e) { toast('「VLM 输出 Schema」不是合法 JSON', true); return; }
    }
    else if (key === 'verdict_value') {
      const raw = el.value.trim(), low = raw.toLowerCase();
      payload[key] = ['true', '1', 'yes', '是'].includes(low) ? true
        : ['false', '0', 'no', '否'].includes(low) ? false
        : (raw !== '' && Number.isFinite(Number(raw)) ? Number(raw) : raw);
    }
    else payload[key] = el.value;
  }
  const errs = validateRulePayload(payload);
  if (errs.length) { toast('参数不合法：' + errs.join('；'), true); return; }
  try {
    if (S.editing.mode === 'new') await api('/api/rules', { method: 'POST', body: JSON.stringify(payload) });
    else await api(`/api/rules/${S.editing.id}`, { method: 'PUT', body: JSON.stringify(payload) });
    closeRuleModal(); toast('已保存，管道已热更新'); loadRules();
  } catch (e) { toast(e.message, true); }
}

export async function delRule(id) {
  if (!(await uiConfirm('删除该规则？引用它的摄像头会失去对应事件。', { title: '删除规则', okText: '删除', danger: true }))) return;
  try { await api(`/api/rules/${id}`, { method: 'DELETE' }); toast('已删除'); loadRules(); }
  catch (e) { toast(e.message, true); }
}
