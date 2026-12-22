/* ONVIF 发现：网段扫描、凭据验证、流地址选择回填。 */
import { $, S, api, esc, maskUrlPassword, toast } from './core.js';
import { setView } from './routing.js';

/* ---------------- ONVIF 发现 ---------------- */
/* 发现结果全部展示（含已添加的设备），已添加的只置灰按钮、不隐藏。
   凭据只在弹窗里输入、随请求发出，不写 localStorage、不落库。 */
export const ONVIF = { devices: [], selected: null, streams: [] };

export function openOnvifDiscover() {
  $('onvifNetwork').value = S.onvifNetwork || '';
  $('onvifResults').innerHTML = '<span class="muted" style="font-size:12px">输入网段后点「开始扫描」，将匿名列出网段内所有 ONVIF 设备。</span>';
  $('onvifCredPanel').style.display = 'none';
  $('onvifScanInfo').textContent = '';
  $('onvifCredInfo').textContent = '';
  ONVIF.devices = []; ONVIF.selected = null; ONVIF.streams = [];
  $('onvifModal').classList.add('on');
}
export function closeOnvifDiscover() { $('onvifModal').classList.remove('on'); }

export async function runOnvifScan() {
  const network = $('onvifNetwork').value.trim();
  if (!network) return toast('请填写扫描网段，如 192.168.50.0/24', true);
  const portsRaw = $('onvifPorts').value.trim();
  const payload = { network };
  if (portsRaw) payload.ports = portsRaw.split(',').map(x => parseInt(x, 10)).filter(n => n > 0 && n <= 65535);
  const t = parseFloat($('onvifTimeout').value); if (t > 0) payload.timeout_s = t;
  const c = parseInt($('onvifConc').value, 10); if (c > 0) payload.concurrency = c;

  $('onvifScanInfo').textContent = '扫描中…';
  $('onvifResults').innerHTML = '<span class="muted" style="font-size:12px">正在探测网段，请稍候…</span>';
  $('onvifCredPanel').style.display = 'none';
  try {
    const r = await api('/api/onvif/discover', { method: 'POST', body: JSON.stringify(payload) });
    ONVIF.devices = r.devices || [];
    ONVIF.selected = null; ONVIF.streams = [];
    $('onvifScanInfo').textContent = `扫描 ${r.scanned} 个地址，发现 ${ONVIF.devices.length} 台 ONVIF 设备（${(r.elapsed_s||0).toFixed(1)}s）`;
    renderOnvifDevices();
  } catch (e) { toast(e.message, true); $('onvifScanInfo').textContent = '扫描失败'; }
}

export function renderOnvifDevices() {
  const box = $('onvifResults');
  if (!ONVIF.devices.length) {
    box.innerHTML = '<span class="muted" style="font-size:12px">未发现 ONVIF 设备。确认网段正确、设备同网段且已开启 ONVIF；也可缩小网段重试。</span>';
    return;
  }
  box.innerHTML = `<table><thead><tr><th>设备</th><th>地址</th><th>型号 / 厂商</th><th>序列号</th><th>状态</th><th></th></tr></thead><tbody>
    ${ONVIF.devices.map((d, i) => {
      const extra = [d.firmware_version && `固件 ${d.firmware_version}`, d.hardware_id && `硬件 ${d.hardware_id}`, d.device_info_fetched_at && `获取于 ${d.device_info_fetched_at}`].filter(Boolean).join(' · ');
      const infoTip = d.already_added && extra ? ` title="${esc(extra)}"` : '';
      return `<tr>
      <td><b>${esc(d.camera_name || d.suggested_name || d.model || 'ONVIF 设备')}</b></td>
      <td class="mono">${esc(d.address || (d.ip + ':' + d.port))}</td>
      <td${infoTip}>${esc([d.manufacturer, d.model].filter(Boolean).join(' / ') || '—')}</td>
      <td class="mono" style="font-size:11px">${esc(d.serial_number || '—')}</td>
      <td>${d.already_added ? '<span class="tag ok" title="已添加摄像头：显示已缓存的设备信息（可在摄像头列表点「设备信息」刷新）">已添加</span>' : '<span class="tag">未添加</span>'}</td>
      <td><button class="btn sm ${d.already_added ? '' : 'primary'}" ${d.already_added ? 'disabled title="该摄像头已添加"' : ''} onclick="selectOnvifDevice(${i})">${d.already_added ? '已添加' : '选择'}</button></td>
    </tr>`;
    }).join('')}</tbody></table>`;
}

export function selectOnvifDevice(idx) {
  const d = ONVIF.devices[idx];
  if (!d || d.already_added) return;
  ONVIF.selected = d;
  ONVIF.streams = [];
  $('onvifCredPanel').style.display = '';
  $('onvifCredInfo').textContent = `已选择 ${d.suggested_name || d.address} · 填入该设备用户名密码后获取流地址`;
  $('onvifStreams').innerHTML = '';
}

export async function runOnvifStreamUri() {
  if (!ONVIF.selected) return toast('请先选择一台设备', true);
  const username = $('onvifUser').value.trim();
  const password = $('onvifPass').value;
  if (!username || !password) return toast('请填写用户名和密码', true);
  $('onvifCredInfo').textContent = '正在鉴权并获取流地址…';
  $('onvifStreams').innerHTML = '';
  try {
    const r = await api('/api/onvif/stream-uri', {
      method: 'POST',
      body: JSON.stringify({ device: ONVIF.selected, username, password }),
    });
    if (!r.ok) { $('onvifCredInfo').textContent = r.message || '获取失败'; toast(r.message || '获取失败', true); return; }
    ONVIF.streams = r.streams || [];
    $('onvifCredInfo').textContent = r.message || `获取到 ${ONVIF.streams.length} 个流地址`;
    renderOnvifStreams();
  } catch (e) { toast(e.message, true); $('onvifCredInfo').textContent = '获取失败'; }
}

export function renderOnvifStreams() {
  if (!ONVIF.streams.length) {
    $('onvifStreams').innerHTML = '<span class="muted" style="font-size:12px">未获取到流地址。</span>';
    return;
  }
  $('onvifStreams').innerHTML = `<div class="adv" style="margin:6px 0">选择一条码流填入新增表单（主码流通常更清晰，子码流更省资源）：</div>
    ${ONVIF.streams.map((s, i) => `<div class="row" style="gap:8px;align-items:center;margin:6px 0;padding:8px;border:1px solid var(--line);border-radius:8px">
      <div style="flex:1;min-width:0">
        <div style="font-size:12px"><b>${esc(s.profile_name || s.profile_token || '码流')}</b></div>
        <div class="mono muted" style="font-size:11px;word-break:break-all">${esc(maskUrlPassword(s.rtsp_url))}</div>
      </div>
      <button class="btn sm primary" onclick="applyOnvifStream(${i})">填入表单</button>
    </div>`).join('')}`;
}

export function applyOnvifStream(idx) {
  const s = ONVIF.streams[idx];
  if (!s) return;
  // 切到摄像头视图并确保新增表单存在；把名称/来源/地址填好，用户补空间与规则即可保存。
  const url = s.rtsp_url;
  $('camUrl').value = url;
  $('camType').value = 'direct';
  const base = ONVIF.selected ? (ONVIF.selected.suggested_name || ONVIF.selected.model || 'ONVIF摄像头') : 'ONVIF摄像头';
  if (!$('camName').value.trim()) $('camName').value = `${s.profile_name ? base + '-' + s.profile_name : base}`;
  closeOnvifDiscover();
  setView('cameras');
  toast('已填充拉流地址，请选择所属空间并确认规则后保存');
}
