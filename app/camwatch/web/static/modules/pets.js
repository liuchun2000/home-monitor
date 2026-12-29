/* 宠物：档案 CRUD、跨摄像头状态展示、状态事件与手动评估（M4）。 */
import { $, S, api, esc, toast, uiConfirm } from './core.js';

const PET_STATE_TAG = {
  unknown: ['muted', '未知/未见过'],
  home: ['ok', '在家'],
  lost: ['warn', '丢失'],
};

const PET_EVENT_LABEL = {
  pet_lost: ['warn', '判定丢失'],
  pet_returned: ['ok', '重新看到/回家'],
};

function petStateTag(state) {
  const [cls, label] = PET_STATE_TAG[state] || ['muted', state || '未知'];
  return `<span class="tag ${cls}">${esc(label)}</span>`;
}

function petEventTag(type) {
  const [cls, label] = PET_EVENT_LABEL[type] || ['muted', type || '—'];
  return `<span class="tag ${cls}">${esc(label)}</span>`;
}

function petFmtTs(ts) {
  return ts ? esc(String(ts).slice(0, 19).replace('T', ' ')) : '—';
}

function petSpaceName(id) {
  const sp = (S.spaces || []).find(s => s.id === id);
  return sp ? sp.name : (id || '—');
}

const PET_TRIGGER_CLASSES = new Set(['cat', 'dog']);

function isPetRule(rule) {
  if (!rule) return false;
  if (rule.id === 'pet_appear') return true;
  return (rule.trigger_classes || []).some(c => PET_TRIGGER_CLASSES.has(String(c).trim().toLowerCase()));
}

/* 前端预览用：与后端 PetPresenceService.cooldown_warnings 同口径，按当前选择的空间与阈值
   检查启用摄像头绑定的宠物规则；仅用于新增宠物时的实时提示，不参与保存校验。 */
function petCooldownConflicts(spaceId, threshold) {
  if (!spaceId || !Number.isFinite(threshold)) return [];
  const rules = Object.fromEntries((S.rules || [])
    .filter(r => r.enabled !== false && isPetRule(r))
    .map(r => [r.id, r]));
  const warnings = [];
  for (const cam of S.cameras || []) {
    if (!cam.enabled || cam.space_id !== spaceId) continue;
    for (const binding of cam.rules || []) {
      if (binding.enabled === false) continue;
      const rule = rules[binding.rule_id];
      if (!rule) continue;
      const cooldown = Number(rule.cooldown_s) || 0;
      if (cooldown > 0 && threshold <= cooldown) {
        warnings.push({
          camera_id: cam.id, camera_name: cam.name,
          rule_id: rule.id, rule_name: rule.name,
          cooldown_s: cooldown, threshold_s: threshold,
        });
      }
    }
  }
  return warnings;
}

function petCooldownWarnHtml(warnings, threshold) {
  if (!warnings.length) return '';
  const items = warnings.map(w =>
    `摄像头「${esc(w.camera_name)}」的「${esc(w.rule_name)}」冷却 ${esc(String(w.cooldown_s))}s`
  ).join('；');
  return `<span class="tag warn">阈值≤冷却</span> 丢失阈值 ${esc(String(threshold))}s 不大于 ${items}；`
    + '单路覆盖时可能在冷却期误判丢失，同空间多路摄像头可互补（仍可保存）。';
}

/* 新增宠物表单的实时提示：阈值留空时按全局丢失阈值判断。 */
export function updatePetCooldownHint() {
  const box = $('petCooldownHint');
  if (!box) return;
  const spaceId = $('petSpace') ? $('petSpace').value : '';
  const raw = $('petLostAfter') ? $('petLostAfter').value.trim() : '';
  const threshold = raw === '' ? Number(S.petsLostAfter) : Number(raw);
  if (!spaceId || !Number.isFinite(threshold) || threshold < 0) {
    box.innerHTML = '';
    return;
  }
  const warnings = petCooldownConflicts(spaceId, threshold);
  box.innerHTML = warnings.length ? petCooldownWarnHtml(warnings, threshold) : '';
}

export async function loadPets() {
  try {
    const [status, events] = await Promise.all([
      api('/api/pets/status'),
      api('/api/pets/events?limit=100'),
    ]);
    S.petStatus = status;
    S.petEvents = events;
  } catch (e) {
    $('petBody').className = 'empty';
    $('petBody').textContent = '加载宠物状态失败：' + e.message;
    $('petEventBody').className = 'empty';
    $('petEventBody').textContent = '—';
    $('petSummary').textContent = '';
    return;
  }
  renderPetStatus();
  renderPetEvents();
  updatePetCooldownHint();
}

function renderPetStatus() {
  const rows = S.petStatus || [];
  const lost = rows.filter(p => p.state === 'lost').length;
  $('petSummary').textContent = `（共 ${rows.length} 只，丢失 ${lost} 只）`;
  $('petBody').className = rows.length ? '' : 'empty';
  if (!rows.length) {
    $('petBody').textContent = '还没有宠物档案。先在上面填名称、所属空间与物种（cat/dog）新增一只；配合「宠物出现」规则即可自动跨摄像头追踪。';
    return;
  }
  $('petBody').innerHTML = `<table><thead><tr>
    <th>名称</th><th>空间</th><th>物种</th><th>状态</th><th>最后见到</th>
    <th>丢失阈值</th><th>reid_key</th><th>说明</th><th></th></tr></thead><tbody>
    ${rows.map(p => {
      const seenCam = p.last_seen_camera_name || p.last_seen_camera_id || '—';
      const seenAt = p.last_seen_ts ? `${esc(seenCam)} · ${petFmtTs(p.last_seen_ts)}` : '—';
      const elapsed = p.elapsed_s != null ? `（已 ${Math.round(p.elapsed_s)}s）` : '';
      const lostSince = p.state === 'lost' && p.lost_since_ts ? `<div class="muted mono">丢失自 ${petFmtTs(p.lost_since_ts)}</div>` : '';
      const reid = p.reid_key ? `<code>${esc(p.reid_key)}</code>` : '<span class="muted">物种级</span>';
      const warns = p.cooldown_warnings || [];
      const warnHtml = warns.length
        ? `<div style="margin-top:4px;max-width:280px;white-space:normal;line-height:1.5;color:var(--warn)"><span class="tag warn">阈值≤冷却</span> ${esc(warns[0].message || '')}${warns.length > 1 ? ` 等 ${warns.length} 路` : ''}</div>`
        : '';
      return `<tr>
        <td><b>${esc(p.name)}</b>${p.enabled ? '' : ' <span class="tag muted">停用</span>'}</td>
        <td>${esc(petSpaceName(p.space_id))}</td>
        <td class="mono">${esc(p.species)}</td>
        <td>${petStateTag(p.state)}${lostSince}</td>
        <td>${seenAt}<span class="muted">${elapsed}</span></td>
        <td class="mono">${esc(String(p.effective_lost_after_s))}s${warnHtml}</td>
        <td>${reid}</td>
        <td class="muted">${esc(p.description || '—')}</td>
        <td><button class="btn sm" onclick="resetPet('${p.id}', '${esc(p.name)}')" title="清空当前状态与最后见到记录，保留历史事件">重置状态</button>
            <button class="btn sm danger" onclick="deletePet('${p.id}', '${esc(p.name)}')">删除</button></td>
      </tr>`;
    }).join('')}</tbody></table>`;
}

function renderPetEvents() {
  const rows = S.petEvents || [];
  $('petEventBody').className = rows.length ? '' : 'empty';
  if (!rows.length) {
    $('petEventBody').textContent = '暂无状态转换事件。';
    return;
  }
  const names = Object.fromEntries((S.petStatus || []).map(p => [p.id, p.name]));
  $('petEventBody').innerHTML = `<table><thead><tr>
    <th>时间</th><th>宠物</th><th>类型</th><th>结果状态</th><th>摄像头</th>
    <th>最后见到</th><th>阈值</th><th>依据</th></tr></thead><tbody>
    ${rows.map(ev => {
      const d = ev.detail || {};
      const cam = (S.cameras || []).find(c => c.id === ev.camera_id);
      const camText = cam ? cam.name : (ev.camera_id || '—');
      const name = names[ev.pet_id] || ev.pet_id;
      const basis = ev.event_type === 'pet_lost'
        ? `已 ${d.elapsed_s != null ? d.elapsed_s : '?'}s 未见到`
        : (d.lost_since_ts ? `曾于 ${petFmtTs(d.lost_since_ts)} 判定丢失` : '再次出现');
      return `<tr>
        <td class="mono muted">${petFmtTs(ev.ts)}</td>
        <td>${esc(name)}</td>
        <td>${petEventTag(ev.event_type)}</td>
        <td>${esc(ev.state || '—')}</td>
        <td>${esc(camText)}</td>
        <td class="mono muted">${petFmtTs(ev.last_seen_ts)}</td>
        <td class="mono">${esc(String(ev.lost_after_s ?? '—'))}s</td>
        <td class="muted">${esc(basis)}</td>
      </tr>`;
    }).join('')}</tbody></table>`;
}

export async function createPet() {
  const name = $('petName').value.trim();
  const space_id = $('petSpace').value;
  const species = ($('petSpecies').value || 'cat').trim().toLowerCase();
  if (!name) return toast('填个宠物名称', true);
  if (!space_id) return toast('请先创建并选择空间', true);
  if (!species) return toast('填个物种（如 cat / dog）', true);
  const body = { name, space_id, species };
  const reid = $('petReid').value.trim();
  if (reid) body.reid_key = reid;
  const lost = $('petLostAfter').value.trim();
  if (lost !== '') body.lost_after_s = Number(lost);
  try {
    await api('/api/pets', { method: 'POST', body: JSON.stringify(body) });
    $('petName').value = '';
    $('petReid').value = '';
    $('petLostAfter').value = '';
    updatePetCooldownHint();
    toast('已新增宠物档案');
    loadPets();
  } catch (e) { toast(e.message, true); }
}

export async function resetPet(id, name) {
  if (!(await uiConfirm(`将「${name}」状态重置为未知？\n会清空最后见到/丢失时刻，历史事件记录保留。`, {
    title: '重置宠物状态', okText: '重置',
  }))) return;
  try {
    await api(`/api/pets/${id}/reset`, { method: 'POST' });
    toast('已重置状态');
    loadPets();
  } catch (e) { toast(e.message, true); }
}

export async function deletePet(id, name) {
  if (!(await uiConfirm(`删除宠物档案「${name}」？\n其当前状态与状态事件记录将一并删除。`, {
    title: '删除宠物档案', okText: '删除', danger: true,
  }))) return;
  try {
    await api(`/api/pets/${id}`, { method: 'DELETE' });
    toast('已删除');
    loadPets();
  } catch (e) { toast(e.message, true); }
}

export async function evaluatePets() {
  try {
    const res = await api('/api/pets/evaluate', { method: 'POST' });
    const evs = res.events || [];
    toast(evs.length
      ? `评估完成：${evs.map(e => `${e.pet_name} ${e.event === 'pet_lost' ? '判定丢失' : '回到'}`).join('；')}`
      : '评估完成：暂无状态变化');
    loadPets();
  } catch (e) { toast(e.message, true); }
}
