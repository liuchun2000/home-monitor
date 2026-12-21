/* 事件记录：筛选/分页/导出、批量勾选删除、标注弹窗与时间线。 */
import { $, S, api, authHeaders, esc, toast, uiConfirm } from './core.js';
import { fillEvidenceImages, openClipModal, openLiveStream, showEvidenceModal } from './media.js';
import { cooldownRemaining, resetCameraCooldown, tickCooldowns } from './status.js';

/* ---------------- incidents ---------------- */
/* D3：筛选/分页/导出工具。时间输入转绝对时刻（ISO），后端按配置时区归一。 */
export function dtInputToIso(v) {
  if (!v) return '';
  const d = new Date(v);
  return isNaN(d.getTime()) ? v : d.toISOString();
}
export function ensureIncidentFilters() {
  const typeEl = $('incType');
  if (!typeEl || !S.rules.length) return;
  const cur = typeEl.value;
  typeEl.innerHTML = '<option value="">全部</option>' + S.rules.map(r => `<option value="${esc(r.id)}">${esc(r.name)}（${esc(r.id)}）</option>`).join('');
  typeEl.value = cur;
}
export function incFilterParams(includePaging) {
  const p = new URLSearchParams();
  const put = (k, v) => { if (v != null && String(v).trim() !== '') p.set(k, v); };
  put('camera_id', $('incCam').value);
  put('space_id', $('incSpace').value);
  put('incident_type', $('incType').value);
  put('severity', $('incSev').value);
  put('annotation_label', $('incLabel').value);
  put('review_status', $('incRev').value);
  put('from', dtInputToIso($('incFrom').value));
  put('to', dtInputToIso($('incTo').value));
  if (includePaging) {
    put('page', S.incPage);
    put('page_size', S.incPageSize);
    put('sort', S.incSort);
  }
  return p;
}
export function incFilterChanged() { S.incPage = 1; S.selectedIds.clear(); loadIncidents(); }
export function resetIncFilters() {
  ['incCam', 'incSpace', 'incType', 'incSev', 'incLabel', 'incRev', 'incFrom', 'incTo'].forEach(id => {
    const el = $(id); if (el) el.value = '';
  });
  incFilterChanged();
}
export function incPageGo(delta) {
  const pages = Math.max(1, Math.ceil(S.incTotal / S.incPageSize));
  const next = Math.min(pages, Math.max(1, S.incPage + delta));
  if (next === S.incPage) return;
  S.incPage = next; S.selectedIds.clear(); loadIncidents();
}
export async function downloadWithAuth(path, filename) {
  const res = await fetch(path, { headers: authHeaders() });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch (e) {}
    throw new Error(`${detail}（HTTP ${res.status}）`);
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = filename || 'download';
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return res.headers;
}
export async function exportIncidentsCsv() {
  try {
    const qs = incFilterParams(false).toString();
    const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, '');
    const headers = await downloadWithAuth('/api/incidents/export.csv' + (qs ? '?' + qs : ''), `camwatch-incidents-${stamp}.csv`);
    toast(headers.get('X-Export-Truncated') === '1' ? '已导出前 5000 条（超出上限，请缩小时间范围）' : 'CSV 已导出');
  } catch (e) { toast(e.message, true); }
}

export async function loadIncidents() {
  // 正在编辑标注时暂停自动刷新，避免 5 秒轮询冲掉未保存输入。
  if (S.editingNoteId) return;
  ensureIncidentFilters();
  const qs = incFilterParams(true).toString();
  // 并行拉管道状态，取每个摄像头"最晚的一条冷却截止时间"用于按钮旁的倒计时。
  // 倒计时本身由前端 tickCooldowns 按 Date.now() 计算，不新增后端接口。
  const [res, cams, statusRows] = await Promise.all([
    api('/api/incidents/search' + (qs ? '?' + qs : '')), api('/api/cameras'), api('/api/status'),
  ]);
  const items = (res && res.items) || [];
  const total = Number(res && res.total) || 0;
  S.incTotal = total;
  const pages = Math.max(1, Math.ceil(total / S.incPageSize));
  if (total > 0 && S.incPage > pages) { S.incPage = pages; return loadIncidents(); }
  const cooldownUntil = {};
  for (const s of (statusRows || [])) {
    let until = 0;
    for (const r of (s.rules || [])) {
      if (r.state === 'cooldown') until = Math.max(until, Number(r.cooldown_until_wall) || 0);
    }
    cooldownUntil[s.camera_id] = until;
  }
  S.incidents = items;
  // 自动刷新后剔除已不在列表中的选中项（被删除或翻出筛选范围），避免误删。
  const visible = new Set(items.map(i => i.id));
  [...S.selectedIds].forEach(id => { if (!visible.has(id)) S.selectedIds.delete(id); });
  const camName = Object.fromEntries(cams.map(c => [c.id, c.name]));
  const sumEl = $('incSummary');
  if (sumEl) sumEl.textContent = `（共 ${total} 条 · 第 ${S.incPage}/${pages} 页）`;
  const pageEl = $('incPageInfo');
  if (pageEl) pageEl.textContent = total ? `第 ${S.incPage} / ${pages} 页` : '0 条';
  const prevBtn = $('incPrev'), nextBtn = $('incNext');
  if (prevBtn) prevBtn.disabled = S.incPage <= 1;
  if (nextBtn) nextBtn.disabled = S.incPage >= pages;
  $('incBody').className = items.length ? '' : 'empty';
  if (!items.length) {
    const filtered = !!incFilterParams(false).toString();
    $('incBody').textContent = filtered ? '没有符合筛选条件的事件。' : '暂无事件。演示模式下等十几秒就会出现。';
    updateIncSelInfo(); return;
  }
  const allChecked = items.every(i => S.selectedIds.has(i.id)) ? 'checked' : '';
  $('incBody').innerHTML = `<table class="inc-table">
    <colgroup>
      <col class="col-sel"/><col class="col-time"/><col class="col-cam"/><col class="col-type"/><col class="col-title"/>
      <col class="col-conf"/><col class="col-evid"/><col class="col-ann"/><col class="col-act"/>
    </colgroup>
    <thead><tr><th><input type="checkbox" id="incSelAll" title="选中/取消本页全部" ${allChecked} onchange="toggleIncSelAll(this.checked)"/></th><th>时间</th><th>摄像头</th><th>类型</th><th>标题 / 依据</th><th>置信度</th><th>证据</th><th>标注</th><th>操作</th></tr></thead><tbody>
    ${items.map(i => {
      // gates 里带下划线前缀的是内部字段（如 _face_vlm_agreement），不展示给用户，
      // 否则列表会出现 "初筛: pose+_face_vlm_agreement" 这种误导性文案。
      const gates = i.evidence && i.evidence.gates
        ? Object.keys(i.evidence.gates).filter(k => !k.startsWith('_')).join('+')
        : '';
      const frameInfo = i.evidence && i.evidence.evidence_frame;
      const frameTip = frameInfo ? `选帧: ${frameInfo.strategy}，触发后 ${frameInfo.after_trigger_s ?? 0}s，姿态分 ${frameInfo.pose_score ?? '—'}` : '';
      const cdUntil = Number(cooldownUntil[i.camera_id]) || 0;
      const cdRemain = cdUntil ? cooldownRemaining(cdUntil) : 0;
      const cdTag = cdRemain > 0
        ? ` <span class="tag cooldown-countdown" data-cooldown-until="${cdUntil}" title="该摄像头仍在冷却，重置可立即恢复巡检">冷却 ${cdRemain}s</span>`
        : '';
      return `<tr>
        <td><input type="checkbox" class="inc-sel" value="${i.id}" ${S.selectedIds.has(i.id) ? 'checked' : ''} onchange="toggleIncSel('${i.id}', this.checked)"/></td>
        <td class="inc-time mono">${esc((i.ts || '').slice(0, 19).replace('T', ' '))}
          ${i.created_ts && i.event_ts ? `<div class="muted" style="font-size:11px" title="事发 ${esc(i.event_ts)} · 落库 ${esc(i.created_ts)} · VLM 排队 ${Number((i.evidence||{}).vlm_queue_wait_s || 0).toFixed(1)}s / 推理 ${Number((i.evidence||{}).vlm_inference_s || 0).toFixed(1)}s">落库 ${esc(i.created_ts.slice(11, 19))} · <span style="white-space:nowrap">延迟 ${Number((i.evidence || {}).analysis_delay_s || 0).toFixed(1)}s</span></div>` : ''}</td>
        <td class="inc-cam"><a href="javascript:void(0)" class="cam-link" title="查看该摄像头实时监控" onclick="openLiveStream('${i.camera_id}')">${esc(camName[i.camera_id] || i.camera_id)}</a></td>
        <td class="inc-type"><span class="tag ${i.severity === 'critical' ? 'bad' : i.severity === 'high' ? 'warn' : ''}">${esc(i.incident_type)}</span>${i.is_candidate ? `<div style="margin-top:4px"><span class="tag ${i.review_status === 'false_positive' ? 'bad' : i.review_status === 'confirmed' ? '' : 'warn'}" title="候选粗判复核状态">${i.review_status === 'confirmed' ? '已确认' : i.review_status === 'false_positive' ? '误报' : i.review_status === 'coarse_only' ? '粗判·本地' : i.review_status === 'failed' ? '复核失败' : i.review_status === 'superseded' ? '已被取代' : '复核中'}</span></div>` : ''}${gates ? `<div class="muted" style="font-size:11px" title="判定前参与的确定性门控，不是事件状态">门控依据: ${esc(gates)}</div>` : ''}</td>
        <td class="inc-title"><b>${esc(i.title)}</b><div class="muted" style="font-size:12px">${esc(i.detail || '')}</div></td>
        <td class="inc-conf mono">${i.evidence && i.evidence.confidence != null ? Number(i.evidence.confidence).toFixed(2) : '—'}</td>
        <td class="inc-evid">${i.frame_path ? `<img class="thumb" data-frame="/api/incidents/${i.id}/frame" alt="证据，点击放大" title="${esc((frameTip ? frameTip + ' · ' : '') + '点击放大')}" onclick="showEvidenceModal('${i.id}')" onerror="this.style.display='none'"/>` : '<span class="muted">—</span>'}</td>
        <td class="inc-ann">${annTagHtml(i)}
          ${i.annotation && i.annotation.reason ? `<div style="white-space:pre-wrap;margin:4px 0">${esc(i.annotation.reason)}</div>` : '<div class="muted" style="font-size:12px;margin:4px 0">—</div>'}
          ${i.annotation && i.annotation.actor ? `<div class="muted" style="font-size:11px;margin-bottom:4px">处理人：${esc(i.annotation.actor)}</div>` : ''}
          <button class="btn sm" onclick="openAnnotationModal('${i.id}')">标注</button></td>
        <td class="inc-act"><div class="inc-actions"><button class="btn sm" title="重置该摄像头全部规则的冷却，不影响其他摄像头" onclick="resetCameraCooldown('${i.camera_id}')">重置冷却</button>${cdTag}${i.clip_path ? `<button class="btn sm primary" title="回放事件触发前后片段" onclick="openClipModal('${i.id}')">回放</button>` : ''}<button class="btn sm" onclick="openLiveStream('${i.camera_id}')">实时监控</button><button class="btn sm danger" onclick="delIncident('${i.id}')">删除</button></div></td>
      </tr>`;
    }).join('')}</tbody></table>`;
  fillEvidenceImages();
  updateIncSelInfo();
}

/* 事件勾选：选中集合在自动刷新时保留，列索引因新增勾选列整体 +1 */
export function toggleIncSel(id, checked) {
  if (checked) S.selectedIds.add(id); else S.selectedIds.delete(id);
  const boxes = [...document.querySelectorAll('.inc-sel')];
  const selAll = $('incSelAll');
  if (selAll) selAll.checked = boxes.length > 0 && boxes.every(b => b.checked);
  updateIncSelInfo();
}

export function toggleIncSelAll(checked) {
  document.querySelectorAll('.inc-sel').forEach(b => {
    b.checked = checked;
    if (checked) S.selectedIds.add(b.value); else S.selectedIds.delete(b.value);
  });
  updateIncSelInfo();
}

export function updateIncSelInfo() {
  const el = $('incSelInfo');
  if (!el) return;
  const n = S.selectedIds.size;
  el.textContent = n ? `已选中 ${n} 条` : '';
}

export async function batchDeleteIncidents() {
  const ids = [...S.selectedIds];
  if (!ids.length) { toast('请先勾选要删除的事件'); return; }
  if (!(await uiConfirm(`确定删除选中的 ${ids.length} 条事件及其证据图？此操作不可恢复。`, { title: '批量删除', okText: '删除', danger: true }))) return;
  try {
    const r = await api('/api/incidents/batch-delete', { method: 'POST', body: JSON.stringify({ ids }) });
    S.selectedIds.clear();
    toast(`已删除 ${r.deleted} 条事件`);
    loadIncidents();
  } catch (e) { toast(e.message, true); }
}

export async function clearAllIncidents() {
  if (!(await uiConfirm('确定清空全部事件记录及其证据图？此操作不可恢复。', { title: '清空全部', okText: '清空', danger: true }))) return;
  try {
    const r = await api('/api/incidents', { method: 'DELETE' });
    S.selectedIds.clear();
    toast(`已清空 ${r.deleted} 条事件`);
    loadIncidents();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- B 组：事件标注（状态+说明+处理人+时间线） ---------------- */
export const ANN_LABELS = {
  unreviewed: ['未标注', ''],
  confirmed: ['已确认', 'ok'],
  false_positive: ['误报', 'bad'],
  ignored: ['已忽略', 'info'],
  needs_review: ['待复核', 'warn'],
};

export function annTagHtml(i) {
  const lab = (i.annotation && i.annotation.label) || 'unreviewed';
  const [txt, cls] = ANN_LABELS[lab] || [lab, ''];
  return `<span class="tag ${cls}" title="人工标注状态（与机器复核 review_status 分离）">${esc(txt)}</span>`;
}

export function openAnnotationModal(id) {
  const item = S.incidents.find(i => i.id === id);
  if (!item) return;
  S.editingNoteId = id;       // 暂停 5s 自动刷新，避免冲掉弹窗内输入
  S.annIds = [id];
  const a = item.annotation || {};
  $('annModalTitle').textContent = '事件标注';
  $('annLabel').value = a.label || 'unreviewed';
  $('annActor').value = a.actor || '';
  $('annReason').value = a.reason || item.note || '';
  $('annHistory').innerHTML = '';
  $('annModal').classList.add('on');
  // 时间线异步加载（失败不阻塞保存）
  api(`/api/incidents/${id}/annotations`).then(tl => {
    if (!S.annIds || S.annIds[0] !== id) return;
    $('annHistory').innerHTML = (tl && tl.length)
      ? `<div class="muted" style="font-size:12px;margin-bottom:4px">标注时间线</div>` + tl.map(e =>
          `<div class="muted" style="font-size:12px">· ${esc((e.ts || '').slice(0, 19).replace('T', ' '))} ${esc((ANN_LABELS[e.label] || [e.label])[0])}${e.actor ? ' · ' + esc(e.actor) : ''}${e.reason ? ' — ' + esc(e.reason) : ''}</div>`).join('')
      : '';
  }).catch(() => {});
}

export function openBatchAnnotation() {
  const ids = [...S.selectedIds];
  if (!ids.length) { toast('请先勾选要标注的事件'); return; }
  S.editingNoteId = 'batch';
  S.annIds = ids;
  $('annModalTitle').textContent = `批量标注 ${ids.length} 条事件`;
  $('annLabel').value = 'confirmed';
  $('annActor').value = '';
  $('annReason').value = '';
  $('annHistory').innerHTML = '';
  $('annModal').classList.add('on');
}

export function closeAnnotationModal() {
  $('annModal').classList.remove('on');
  S.editingNoteId = null;
  S.annIds = null;
}

export async function saveAnnotation() {
  const ids = S.annIds || [];
  if (!ids.length) { closeAnnotationModal(); return; }
  const payload = {
    label: $('annLabel').value,
    reason: $('annReason').value.trim(),
    actor: $('annActor').value.trim(),
  };
  try {
    if (ids.length === 1) {
      await api(`/api/incidents/${ids[0]}/annotation`, { method: 'PATCH', body: JSON.stringify(payload) });
      toast('标注已保存');
    } else {
      await api('/api/incidents/batch-annotate', { method: 'POST', body: JSON.stringify({ ids, ...payload }) });
      S.selectedIds.clear();
      toast(`已标注 ${ids.length} 条事件`);
    }
    S.editingNoteId = null;
    S.annIds = null;
    $('annModal').classList.remove('on');
    loadIncidents();
  } catch (e) { toast(e.message, true); }
}

export async function delIncident(id) {
  if (!(await uiConfirm('确定删除该事件及其证据图？此操作不可恢复。', { title: '删除事件', okText: '删除', danger: true }))) return;
  try {
    await api(`/api/incidents/${id}`, { method: 'DELETE' });
    if (S.editingNoteId === id) S.editingNoteId = null;
    S.selectedIds.delete(id);
    toast('事件已删除'); loadIncidents();
  } catch (e) { toast(e.message, true); }
}
