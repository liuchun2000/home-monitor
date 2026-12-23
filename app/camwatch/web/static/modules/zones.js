/* 区域：空间级 ROI（WatchZone）、按「摄像头+规则」绑定与 schedule 规则状态持久化（M5）。 */
import { $, S, api, esc, toast, uiConfirm } from './core.js';

function zoneSpaceName(id) {
  const sp = (S.spaces || []).find(s => s.id === id);
  return sp ? sp.name : (id || '—');
}

function zoneKindLabel(kind) {
  return { region: '通用区域', window: '窗户', water_leak: '漏水/地面' }[kind] || kind || '—';
}

function zoneFmtTs(ts) {
  return ts ? esc(String(ts).slice(0, 19).replace('T', ' ')) : '—';
}

function parseZonePoints(text) {
  const raw = String(text || '').trim();
  if (!raw) throw new Error('请填写区域多边形坐标（如 0.1,0.2; 0.6,0.2; 0.6,0.8; 0.1,0.8）');
  const parts = raw.split(/[;\n]+/).map(s => s.trim()).filter(Boolean);
  const points = [];
  for (const part of parts) {
    const xy = part.replace(/，/g, ',').split(/[,\s]+/).filter(Boolean);
    if (xy.length !== 2) throw new Error(`坐标点格式不对: ${part}（应为 x,y）`);
    const x = Number(xy[0]), y = Number(xy[1]);
    if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error(`坐标必须是数字: ${part}`);
    points.push([x, y]);
  }
  if (points.length < 3) throw new Error('至少需要 3 个坐标点');
  return points;
}

function fillZoneSelects() {
  const fill = (id, items, labelOf) => {
    const el = $(id);
    if (!el) return;
    const cur = el.value;
    el.innerHTML = items.map(it => `<option value="${esc(it.id)}">${esc(labelOf(it))}</option>`).join('')
      || '<option value="">（无）</option>';
    if (items.some(it => it.id === cur)) el.value = cur;
  };
  fill('zoneSpace', S.spaces || [], s => s.name);
  fill('bindingZone', S.zones || [], z => `${z.name}（${zoneSpaceName(z.space_id)}）`);
  fill('bindingCamera', S.cameras || [], c => `${c.name}（${zoneSpaceName(c.space_id)}）`);
  fill('bindingRule', S.rules || [], r => `${r.name}（${r.id}）`);
}

export async function loadZones() {
  let zones = [], bindings = [], states = [];
  try {
    [zones, bindings, states] = await Promise.all([
      api('/api/zones'),
      api('/api/zone-bindings'),
      api('/api/zone-states'),
    ]);
  } catch (e) {
    for (const [id, key] of [['zoneBody', 'zones'], ['bindingBody', 'bindings'], ['zoneStateBody', 'states']]) {
      const el = $(id);
      if (el) { el.className = 'empty'; el.textContent = `加载区域${key === 'zones' ? '' : key === 'bindings' ? '绑定' : '状态'}失败：${e.message}`; }
    }
    return;
  }
  S.zones = zones;
  S.zoneBindings = bindings;
  S.zoneStates = states;
  fillZoneSelects();
  renderZones();
  renderZoneBindings();
  renderZoneStates();
}

function renderZones() {
  const rows = S.zones || [];
  const body = $('zoneBody');
  body.className = rows.length ? '' : 'empty';
  if (!rows.length) {
    body.textContent = '还没有区域。先在上面填名称、所属空间与归一化多边形坐标（0~1，按画面宽高归一）；再在下方绑定到摄像头与规则（如 window_open / water_leak）。';
    return;
  }
  body.innerHTML = `<table><thead><tr>
    <th>名称</th><th>空间</th><th>类型</th><th>点数</th><th>启用</th><th>说明</th><th></th></tr></thead><tbody>
    ${rows.map(z => `<tr>
      <td><b>${esc(z.name)}</b></td>
      <td>${esc(zoneSpaceName(z.space_id))}</td>
      <td class="mono">${esc(zoneKindLabel(z.kind))}</td>
      <td class="mono">${(z.points || []).length}</td>
      <td>${z.enabled ? '<span class="tag ok">启用</span>' : '<span class="tag muted">停用</span>'}</td>
      <td class="muted">${esc(z.description || '—')}</td>
      <td><button class="btn sm danger" onclick="delZone('${z.id}', '${esc(z.name)}')">删除</button></td>
    </tr>`).join('')}</tbody></table>`;
}

function renderZoneBindings() {
  const rows = S.zoneBindings || [];
  const body = $('bindingBody');
  body.className = rows.length ? '' : 'empty';
  if (!rows.length) {
    body.textContent = '还没有绑定。绑定后该摄像头的该规则只按区域外接矩形裁剪送 VLM（并做无画面变化门控）。';
    return;
  }
  const zoneName = Object.fromEntries((S.zones || []).map(z => [z.id, z.name]));
  const camName = Object.fromEntries((S.cameras || []).map(c => [c.id, c.name]));
  const ruleName = Object.fromEntries((S.rules || []).map(r => [r.id, r.name]));
  body.innerHTML = `<table><thead><tr>
    <th>区域</th><th>摄像头</th><th>规则</th><th>启用</th><th></th></tr></thead><tbody>
    ${rows.map(b => `<tr>
      <td><b>${esc(zoneName[b.zone_id] || b.zone_id)}</b></td>
      <td>${esc(camName[b.camera_id] || b.camera_id)}</td>
      <td>${esc(ruleName[b.rule_id] || b.rule_id)}</td>
      <td>${b.enabled ? '<span class="tag ok">启用</span>' : '<span class="tag muted">停用</span>'}</td>
      <td><button class="btn sm danger" onclick="delZoneBinding('${b.id}')">删除</button></td>
    </tr>`).join('')}</tbody></table>`;
}

function renderZoneStates() {
  const rows = S.zoneStates || [];
  const body = $('zoneStateBody');
  body.className = rows.length ? '' : 'empty';
  if (!rows.length) {
    body.textContent = '暂无持久化的规则状态（schedule 规则首次判定后会写入 last_verdict，用于重启/重建后延续翻转基线）。';
    return;
  }
  const camName = Object.fromEntries((S.cameras || []).map(c => [c.id, c.name]));
  const ruleName = Object.fromEntries((S.rules || []).map(r => [r.id, r.name]));
  const zoneName = Object.fromEntries((S.zones || []).map(z => [z.id, z.name]));
  body.innerHTML = `<table><thead><tr>
    <th>摄像头</th><th>规则</th><th>区域</th><th>最近判定</th><th>判定时间</th><th>更新时间</th><th></th></tr></thead><tbody>
    ${rows.map(st => {
      const verdict = st.last_verdict === true
        ? '<span class="tag warn">命中</span>'
        : st.last_verdict === false ? '<span class="tag ok">未命中</span>' : '<span class="tag muted">—</span>';
      const zone = st.zone_id ? (zoneName[st.zone_id] || st.zone_id) : '全幅';
      return `<tr>
        <td>${esc(camName[st.camera_id] || st.camera_id)}</td>
        <td>${esc(ruleName[st.rule_id] || st.rule_id)}</td>
        <td>${esc(zone)}</td>
        <td>${verdict}</td>
        <td class="mono muted">${zoneFmtTs(st.last_ts)}</td>
        <td class="mono muted">${zoneFmtTs(st.updated_at)}</td>
        <td><button class="btn sm" onclick="delZoneState('${st.camera_id}', '${st.rule_id}')" title="清除持久化状态；运行中的 worker 下一次判定视为首次">清除状态</button></td>
      </tr>`;
    }).join('')}</tbody></table>`;
}

export async function createZone() {
  const name = $('zoneName').value.trim();
  const space_id = $('zoneSpace').value;
  const kind = $('zoneKind').value || 'region';
  if (!name) return toast('填个区域名称', true);
  if (!space_id) return toast('请先创建并选择空间', true);
  let points;
  try {
    points = parseZonePoints($('zonePoints').value);
  } catch (e) {
    return toast(e.message, true);
  }
  const body = { name, space_id, kind, points };
  const desc = $('zoneDesc').value.trim();
  if (desc) body.description = desc;
  try {
    await api('/api/zones', { method: 'POST', body: JSON.stringify(body) });
    $('zoneName').value = '';
    $('zonePoints').value = '';
    $('zoneDesc').value = '';
    toast('已新增区域');
    loadZones();
  } catch (e) { toast(e.message, true); }
}

export async function delZone(id, name) {
  const ok = await uiConfirm(`删除区域「${name}」？其绑定与规则状态会一并清理。`, { title: '删除区域', danger: true });
  if (!ok) return;
  try {
    await api(`/api/zones/${encodeURIComponent(id)}`, { method: 'DELETE' });
    toast('已删除区域');
    loadZones();
  } catch (e) { toast(e.message, true); }
}

export async function createZoneBinding() {
  const zone_id = $('bindingZone').value;
  const camera_id = $('bindingCamera').value;
  const rule_id = $('bindingRule').value;
  if (!zone_id) return toast('请先创建并选择区域', true);
  if (!camera_id) return toast('请选择摄像头', true);
  if (!rule_id) return toast('请选择规则', true);
  try {
    await api('/api/zone-bindings', {
      method: 'POST',
      body: JSON.stringify({ zone_id, camera_id, rule_id }),
    });
    toast('已绑定区域；该摄像头+规则的旧状态已清除');
    loadZones();
  } catch (e) { toast(e.message, true); }
}

export async function delZoneBinding(id) {
  const ok = await uiConfirm('删除该区域绑定？对应摄像头+规则的持久化状态也会清除。', { title: '删除绑定', danger: true });
  if (!ok) return;
  try {
    await api(`/api/zone-bindings/${encodeURIComponent(id)}`, { method: 'DELETE' });
    toast('已删除绑定');
    loadZones();
  } catch (e) { toast(e.message, true); }
}

export async function delZoneState(camera_id, rule_id) {
  const ok = await uiConfirm('清除该规则的持久化状态？下一次判定将视为首次观测（已开窗会重新告警一次）。', { title: '清除规则状态', danger: true });
  if (!ok) return;
  try {
    await api(`/api/zone-states/${encodeURIComponent(camera_id)}/${encodeURIComponent(rule_id)}`, { method: 'DELETE' });
    toast('已清除规则状态');
    loadZones();
  } catch (e) { toast(e.message, true); }
}
