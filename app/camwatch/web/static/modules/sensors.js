/* 传感器：外部水浸/门窗输入的最新技术状态与事件历史（M6）。 */
import { $, S, api, esc, toast } from './core.js';

const SENSOR_KIND_LABEL = { water_leak: '水浸', window: '门窗' };
const SENSOR_STATE_LABEL = {
  wet: ['warn', '水浸 wet'],
  dry: ['ok', '干燥 dry'],
  open: ['warn', '打开 open'],
  closed: ['ok', '关闭 closed'],
};

function sensorSpaceName(id) {
  const sp = (S.spaces || []).find(s => s.id === id);
  return sp ? sp.name : (id || '—');
}

function sensorFmtTs(ts) {
  return ts ? esc(String(ts).slice(0, 19).replace('T', ' ')) : '—';
}

function sensorStateTag(state, active) {
  const [cls, label] = SENSOR_STATE_LABEL[state] || [(active ? 'warn' : 'ok'), state || '—'];
  return `<span class="tag ${cls}">${esc(label)}</span>`;
}

export async function loadSensors() {
  let states = [], events = [];
  try {
    [states, events] = await Promise.all([
      api('/api/sensors/states'),
      api('/api/sensors/events?limit=100'),
    ]);
  } catch (e) {
    for (const [id, what] of [['sensorStateBody', '传感器状态'], ['sensorEventBody', '传感器事件']]) {
      const el = $(id);
      if (el) { el.className = 'empty'; el.textContent = `加载${what}失败：${e.message}`; }
    }
    $('sensorSummary').textContent = '';
    return;
  }
  S.sensorStates = states;
  S.sensorEvents = events;
  renderSensorStates();
  renderSensorEvents();
}

function renderSensorStates() {
  const rows = S.sensorStates || [];
  const active = rows.filter(s => s.active).length;
  $('sensorSummary').textContent = `（共 ${rows.length} 个，异常 ${active} 个）`;
  const body = $('sensorStateBody');
  body.className = rows.length ? '' : 'empty';
  if (!rows.length) {
    body.textContent = '还没有传感器状态。通过 POST /api/sensors/events（kind=water_leak/window，state=wet/dry/open/closed）或开启 CAMWATCH_SENSOR_MQTT_ENABLED=1 订阅 MQTT 上报后，这里会显示最新读数。';
    return;
  }
  body.innerHTML = `<table><thead><tr>
    <th>空间</th><th>传感器</th><th>类型</th><th>状态</th><th>区域</th>
    <th>最后读数</th><th>来源</th><th></th></tr></thead><tbody>
    ${rows.map(s => `<tr>
      <td>${esc(sensorSpaceName(s.space_id))}</td>
      <td class="mono">${esc(s.sensor_id)}</td>
      <td>${esc(SENSOR_KIND_LABEL[s.kind] || s.kind)}</td>
      <td>${sensorStateTag(s.state, s.active)}${s.active ? ' <span class="tag warn">触发</span>' : ''}</td>
      <td class="muted">${s.zone_id ? esc(s.zone_id) : '空间级'}</td>
      <td class="mono muted">${sensorFmtTs(s.last_ts)}</td>
      <td class="mono muted">${esc(s.source || '—')}</td>
      <td><button class="btn sm" onclick="delSensorState('${esc(s.space_id)}', '${esc(s.sensor_id)}')" title="清除最新状态并同步清空运行中 worker 的传感器上下文（历史事件保留）">清除状态</button></td>
    </tr>`).join('')}</tbody></table>`;
}

function renderSensorEvents() {
  const rows = S.sensorEvents || [];
  const body = $('sensorEventBody');
  body.className = rows.length ? '' : 'empty';
  if (!rows.length) {
    body.textContent = '暂无传感器读数记录。';
    return;
  }
  body.innerHTML = `<table><thead><tr>
    <th>时间</th><th>空间</th><th>传感器</th><th>类型</th><th>状态</th>
    <th>区域</th><th>来源</th></tr></thead><tbody>
    ${rows.map(ev => `<tr>
      <td class="mono muted">${sensorFmtTs(ev.ts)}</td>
      <td>${esc(sensorSpaceName(ev.space_id))}</td>
      <td class="mono">${esc(ev.sensor_id)}</td>
      <td>${esc(SENSOR_KIND_LABEL[ev.kind] || ev.kind)}</td>
      <td>${sensorStateTag(ev.state, ev.active)}</td>
      <td class="muted">${ev.zone_id ? esc(ev.zone_id) : '—'}</td>
      <td class="mono muted">${esc(ev.source || '—')}</td>
    </tr>`).join('')}</tbody></table>`;
}

export async function delSensorState(spaceId, sensorId) {
  try {
    const res = await api(`/api/sensors/states/${encodeURIComponent(spaceId)}/${encodeURIComponent(sensorId)}`, { method: 'DELETE' });
    const extra = res.runtime_reset ? `，已清空 ${res.runtime_reset} 个运行中规则上下文` : '';
    toast(res.deleted ? `已清除状态${extra}` : `无持久化状态${extra}`);
  } catch (e) {
    toast('清除失败：' + e.message, true);
    return;
  }
  loadSensors();
}
