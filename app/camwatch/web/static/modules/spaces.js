/* 空间管理：列表渲染、新增/删除、下拉填充。 */
import { $, S, api, esc, toast, uiConfirm } from './core.js';

/* ---------------- spaces ---------------- */
export async function loadSpaces() {
  S.spaces = await api('/api/spaces');
  fillSpaceSelect();
  $('spaceBody').className = S.spaces.length ? '' : 'empty';
  if (!S.spaces.length) { $('spaceBody').textContent = '还没有空间。家用的典型划分：大门、客厅、走廊/楼梯、阳台、卧室、卫生间。'; return; }
  const count = Object.fromEntries(S.cameras.map(c => [c.space_id, (Object.fromEntries(S.cameras.map(x => [x.space_id, 0]))[c.space_id] || 0)]));
  $('spaceBody').innerHTML = `<table><thead><tr><th>名称</th><th>说明</th><th>摄像头</th><th>创建时间</th><th></th></tr></thead><tbody>
    ${S.spaces.map(sp => {
      const n = S.cameras.filter(c => c.space_id === sp.id).length;
      return `<tr><td><b>${esc(sp.name)}</b></td><td class="muted">${esc(sp.description || '—')}</td>
        <td class="mono">${n}</td><td class="mono muted">${esc((sp.created_at || '').slice(0, 19).replace('T', ' '))}</td>
        <td><button class="btn sm danger" onclick="delSpace('${sp.id}')">删除</button></td></tr>`;
    }).join('')}</tbody></table>`;
}

export function fillSpaceSelect() {
  $('camSpace').innerHTML = S.spaces.map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join('');
  // 宠物页「所属空间」与区域页「所属空间」下拉（M4/M5）
  for (const id of ['petSpace', 'zoneSpace']) {
    const sel = $(id);
    if (sel) {
      const curSel = sel.value;
      sel.innerHTML = S.spaces.map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join('');
      sel.value = curSel;
    }
  }
  const inc = $('incCam');
  const cur = inc.value;
  inc.innerHTML = '<option value="">全部</option>' + S.cameras.map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join('');
  inc.value = cur;
  // D3：事件页「空间」筛选下拉（保留当前选择）
  const incSpace = $('incSpace');
  if (incSpace) {
    const curSpace = incSpace.value;
    incSpace.innerHTML = '<option value="">全部</option>' + S.spaces.map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join('');
    incSpace.value = curSpace;
  }
}

export async function createSpace() {
  const name = $('spaceName').value.trim();
  if (!name) return toast('填个空间名', true);
  try {
    await api('/api/spaces', { method: 'POST', body: JSON.stringify({ name, description: $('spaceDesc').value.trim() }) });
    $('spaceName').value = ''; $('spaceDesc').value = '';
    toast('已新增'); loadSpaces();
  } catch (e) { toast(e.message, true); }
}

export async function delSpace(id) {
  if (!(await uiConfirm('删除该空间？绑定到它的摄像头需要另行处理。', { title: '删除空间', okText: '删除', danger: true }))) return;
  try { await api(`/api/spaces/${id}`, { method: 'DELETE' }); toast('已删除'); loadSpaces(); }
  catch (e) { toast(e.message, true); }
}
