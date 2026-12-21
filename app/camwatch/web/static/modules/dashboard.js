/* 综合监控看板：九宫格实时预览、看板增删摄像机。 */
import { $, S, api, authHeaders, esc, toast, token, uiConfirm, uiPrompt } from './core.js';
import { attachHls, cameraHlsUrl, openLiveStream, previewMode } from './media.js';
import { camAction } from './status.js';

/* ---------------- 综合监控看板 ----------------
   看板配置存后端（GET/PUT /api/dashboard），每路独立轮询 snapshot 拼出实时画面，
   同样复用识别管道帧源、不额外拉流。放大直接复用上面的 openLiveStream。 */
export const DASHBOARD_MAX = 9;
export const DASH_INTERVAL_MS = 200;   // 5 帧/秒

export function releaseDashUrls() {
  for (const cid of Object.keys(S.dashUrls)) {
    try { URL.revokeObjectURL(S.dashUrls[cid]); } catch (e) {}
  }
  for (const cid of Object.keys(S.dashHls || {})) {
    try { S.dashHls[cid].destroy(); } catch (e) {}
  }
  S.dashUrls = {};
  S.dashBusy = {};
  S.dashHls = {};
}

export async function loadDashboard() {
  const grid = $('dashGrid');
  let ids, cams;
  try {
    [ids, cams] = await Promise.all([api('/api/dashboard'), api('/api/cameras')]);
  } catch (e) {
    grid.innerHTML = `<div class="empty">读取看板失败: ${esc(e.message)}</div>`;
    return;
  }
  if (S.view !== 'dashboard') return;   // 视图已切换，丢弃过期响应
  S.dashIds = ids || [];
  S.cameras = cams || [];
  S.dashHlsFallback = {};
  renderDashGrid();
  clearInterval(S.dashTimer);
  pollDashFrames();
  S.dashTimer = setInterval(pollDashFrames, DASH_INTERVAL_MS);
}

export function dashWaitHtml(cid) {
  return `等待实时画面…<div style="margin-top:6px"><span style="color:#93c5fd;cursor:pointer;text-decoration:underline" onclick="camAction('${cid}','start')">点此启动这一路</span></div>`;
}

export function renderDashGrid() {
  const grid = $('dashGrid');
  releaseDashUrls();   // 重建 DOM 前释放上一批 object URL
  $('dashCount').textContent = `${S.dashIds.length} / ${DASHBOARD_MAX}`;
  if (!S.dashIds.length) {
    grid.className = 'dash-grid';
    grid.innerHTML = `<div class="empty" style="grid-column:1/-1;padding:36px 14px;text-align:center">看板还是空的。点左上角「+ 添加摄像头」把已有摄像头放进来（最多 ${DASHBOARD_MAX} 路九宫格）。</div>`;
    return;
  }
  const cols = S.dashIds.length === 1 ? 1 : (S.dashIds.length <= 4 ? 2 : 3);
  grid.className = 'dash-grid cols-' + cols;
  const nameOf = Object.fromEntries(S.cameras.map(c => [c.id, c.name]));
  grid.innerHTML = S.dashIds.map(cid => {
    const name = nameOf[cid] || cid;
    return `<div class="dash-cell">
      <div class="dash-cell-head">
        <span class="dash-cell-name" title="${esc(name)}">${esc(name)}</span>
        <span class="dash-cell-status tag muted" data-status="${cid}">等待画面</span>
        <div class="dash-cell-actions">
          <button class="btn sm" onclick="openLiveStream('${cid}')" title="放大这一路">放大</button>
          <button class="btn sm danger" onclick="dashRemove('${cid}')" title="从看板移除">移除</button>
        </div>
      </div>
      <div class="dash-cell-stage">
        <video class="dash-cell-video" data-video="${cid}" muted playsinline style="display:none"></video>
        <img class="dash-cell-img" data-img="${cid}" alt="${esc(name)} 实时画面" style="display:none"/>
        <div class="dash-cell-msg" data-msg="${cid}">${dashWaitHtml(cid)}</div>
      </div>
    </div>`;
  }).join('');
  initDashHls();
}

export function initDashHls() {
  if (previewMode() === 'snapshot') return;
  for (const cid of S.dashIds) {
    if (S.dashHlsFallback[cid]) continue;
    const cam = S.cameras.find(c => c.id === cid);
    const url = cameraHlsUrl(cam);
    if (!url) continue;
    const video = document.querySelector(`[data-video="${cid}"]`);
    if (!video) continue;
    video.style.display = 'block';
    S.dashHls[cid] = attachHls(video, url, () => {
      if (!S.dashIds.includes(cid)) return;
      S.dashHlsFallback[cid] = true;
      const h = S.dashHls[cid];
      if (h) { try { h.destroy(); } catch (e) {} }
      delete S.dashHls[cid];
      if (video) video.style.display = 'none';
      dashSetStatus(cid, 'HLS 不可用，回退快照', 'warn');
    });
    video.onplaying = () => {
      if (!S.dashIds.includes(cid)) return;
      const img = document.querySelector(`[data-img="${cid}"]`);
      if (img) { img.style.display = 'none'; img.removeAttribute('src'); }
      const msg = document.querySelector(`[data-msg="${cid}"]`);
      if (msg) msg.style.display = 'none';
      dashSetStatus(cid, '● HLS 实时', 'ok');
    };
  }
}

export function dashSetStatus(cid, text, cls) {
  const el = document.querySelector(`[data-status="${cid}"]`);
  if (el) { el.textContent = text; el.className = 'dash-cell-status tag ' + (cls || 'muted'); }
}

export async function pollDashOne(cid) {
  if (S.dashBusy[cid] || !S.dashIds.includes(cid)) return;   // 上一帧未取回则跳过，避免堆叠
  S.dashBusy[cid] = true;
  try {
    const res = await fetch(`/api/cameras/${encodeURIComponent(cid)}/snapshot`, {
      headers: authHeaders(), cache: 'no-store',
    });
    if (!S.dashIds.includes(cid)) return;   // 视图/看板已变化，丢弃过期响应
    if (res.status === 401) {
      const t = await uiPrompt('需要 API 令牌（CAMWATCH_API_TOKEN），请输入：', token(), { title: 'API 令牌', inputType: 'password' });
      if (t && t.trim()) localStorage.setItem('camwatch_token', t.trim());
      dashSetStatus(cid, '需要令牌', 'warn');
    } else if (res.status === 503) {
      dashSetStatus(cid, '等待画面', 'warn');
      const img = document.querySelector(`[data-img="${cid}"]`);
      if (img) img.style.display = 'none';
      const msg = document.querySelector(`[data-msg="${cid}"]`);
      if (msg) { msg.style.display = 'block'; msg.innerHTML = dashWaitHtml(cid); }
    } else if (!res.ok) {
      dashSetStatus(cid, '取帧失败 ' + res.status, 'bad');
    } else {
      const blob = await res.blob();
      if (!S.dashIds.includes(cid)) return;
      const img = document.querySelector(`[data-img="${cid}"]`);
      if (!img) return;
      const url = URL.createObjectURL(blob);
      img.src = url;
      img.style.display = 'block';
      const msg = document.querySelector(`[data-msg="${cid}"]`);
      if (msg) msg.style.display = 'none';
      if (S.dashUrls[cid]) { try { URL.revokeObjectURL(S.dashUrls[cid]); } catch (e) {} }
      S.dashUrls[cid] = url;
      dashSetStatus(cid, '● 实时', 'ok');
    }
  } catch (e) {
    if (S.dashIds.includes(cid)) dashSetStatus(cid, '连接失败', 'bad');
  } finally {
    S.dashBusy[cid] = false;
  }
}

export function pollDashFrames() {
  if (S.view !== 'dashboard' || !S.dashIds.length) return;
  // 已在使用 HLS 的格不再轮询快照；HLS 失败回退后会删除标记自动恢复轮询。
  S.dashIds.forEach(cid => { if (!(S.dashHls && S.dashHls[cid])) pollDashOne(cid); });
}

export function openDashPicker() {
  const remaining = DASHBOARD_MAX - S.dashIds.length;
  const avail = S.cameras.filter(c => !S.dashIds.includes(c.id));
  $('dashPickerHint').textContent = `看板已有 ${S.dashIds.length} 路，最多 ${DASHBOARD_MAX} 路，还可添加 ${Math.max(0, remaining)} 路。`;
  const list = $('dashPickerList');
  if (!avail.length) {
    list.className = 'empty';
    list.textContent = '没有可添加的摄像头（可能都已加入看板，或还没有创建摄像头）。';
  } else {
    list.className = '';
    list.innerHTML = avail.map(c => `
      <label class="chk" style="display:flex;gap:10px;padding:9px 4px;border-bottom:1px solid var(--line);font-size:13px;cursor:pointer">
        <input type="checkbox" class="dash-pick" value="${esc(c.id)}"/>
        <b>${esc(c.name)}</b><span class="muted">${esc(c.source_type || '')}</span>
      </label>`).join('');
  }
  $('dashPickerModal').classList.add('on');
}

export function closeDashPicker() { $('dashPickerModal').classList.remove('on'); }

export async function confirmDashAdd() {
  const picked = [...document.querySelectorAll('.dash-pick:checked')].map(i => i.value);
  if (!picked.length) return toast('请先勾选要添加的摄像头', true);
  const remaining = DASHBOARD_MAX - S.dashIds.length;
  if (picked.length > remaining) return toast(`最多还能添加 ${remaining} 路`, true);
  try {
    S.dashIds = await api('/api/dashboard', {
      method: 'PUT', body: JSON.stringify({ camera_ids: [...S.dashIds, ...picked] }),
    });
    closeDashPicker();
    toast(`已添加 ${picked.length} 路到看板`);
    renderDashGrid();
    pollDashFrames();
  } catch (e) { toast(e.message, true); }
}

export async function dashRemove(cid) {
  if (!(await uiConfirm('从看板移除这一路？（摄像头本身不会被删除）', { title: '移除看板', okText: '移除', danger: true }))) return;
  try {
    S.dashIds = await api('/api/dashboard', {
      method: 'PUT', body: JSON.stringify({ camera_ids: S.dashIds.filter(x => x !== cid) }),
    });
    toast('已从看板移除');
    renderDashGrid();
    pollDashFrames();
  } catch (e) { toast(e.message, true); }
}
