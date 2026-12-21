const S = { spaces: [], cameras: [], rules: [], status: [], incidents: [], selectedIds: new Set(), faces: null, view: 'status', editing: null, editingCamera: null, editingNoteId: null, annIds: null, timer: null, cooldownTimer: null, stub: false, liveTimer: null, liveCameraId: null, liveObjectUrl: null, liveBusy: false, dashIds: [], dashUrls: {}, dashBusy: {}, dashTimer: null, incPage: 1, incPageSize: 50, incTotal: 0, incSort: 'ts_desc', preview: { mode: 'snapshot', hls_base_url: '' }, liveHls: null, liveHlsFallbackTimer: null, dashHls: {}, dashHlsFallback: {}, clipObjectUrl: null };

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

/* RTSP/URL 密码脱敏：把 scheme://user:password@host 里的 password 换成 ****，
   其余部分（协议、用户名、主机、路径）原样保留；无密码或非该结构则原样返回。 */
function maskUrlPassword(url) {
  const s = String(url ?? '');
  const m = s.match(/^([a-zA-Z][a-zA-Z0-9+.-]*:\/\/)([^/@:]*):([^@]*)@/);
  return m ? `${m[1]}${m[2]}:****@${s.slice(m[0].length)}` : s;
}

/* 密码输入框的 显示/隐藏 开关（拉流地址整串按密码框处理，避免肩窥泄露密码） */
function togglePwd(inputId, btn) {
  const inp = $(inputId);
  if (!inp) return;
  const reveal = inp.type === 'password';
  inp.type = reveal ? 'text' : 'password';
  btn.textContent = reveal ? '隐藏' : '显示';
  btn.title = reveal ? '隐藏密码' : '显示密码';
}

function toast(msg, bad) {
  const t = $('toast');
  t.textContent = msg;
  t.style.background = bad ? '#b91c1c' : '#111827';
  t.classList.add('on');
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove('on'), 2600);
}

function token() { return localStorage.getItem('camwatch_token') || ''; }
function authHeaders() {
  const h = { 'Content-Type': 'application/json' };
  if (token()) h['Authorization'] = 'Bearer ' + token();
  return h;
}
async function api(path, opts = {}) {
  const res = await fetch(path, { ...opts, headers: { ...authHeaders(), ...(opts.headers || {}) } });
  if (res.status === 401) {
    const t = window.prompt('需要 API 令牌（CAMWATCH_API_TOKEN），请输入：', token());
    if (t && t.trim()) { localStorage.setItem('camwatch_token', t.trim()); return api(path, opts); }
  }
  if (!res.ok) {
    let detail = res.statusText;
    try { const j = await res.json(); detail = j.detail || JSON.stringify(j); } catch (e) {}
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}
/* 证据图也走鉴权接口：用 fetch+blob，避免把令牌拼进 URL 泄漏到日志 */
function fillEvidenceImages() {
  document.querySelectorAll('img[data-frame]').forEach(async (img) => {
    try {
      const res = await fetch(img.dataset.frame, { headers: authHeaders() });
      if (!res.ok) { img.style.display = 'none'; return; }
      img.src = URL.createObjectURL(await res.blob());
    } catch (e) { img.style.display = 'none'; }
  });
}

/* 证据大图同样走鉴权接口，不在 URL 中暴露令牌。 */
async function showEvidenceModal(id) {
  const item = S.incidents.find(i => i.id === id);
  if (!item) return;
  const modal = $('evidenceModal');
  const img = $('evidencePreview');
  $('evidenceTitle').textContent = `${item.title || '事件证据'} · ${(item.ts || '').slice(0, 19).replace('T', ' ')}`;
  img.removeAttribute('src');
  modal.classList.add('on');
  try {
    const res = await fetch(`/api/incidents/${id}/frame`, { headers: authHeaders() });
    if (!res.ok) throw new Error(res.status === 404 ? '证据图不存在或已删除' : '证据图加载失败');
    const blob = await res.blob();
    if (img._objectUrl) URL.revokeObjectURL(img._objectUrl);
    img._objectUrl = URL.createObjectURL(blob);
    img.src = img._objectUrl;
  } catch (e) {
    closeEvidenceModal();
    toast(e.message, true);
  }
}

function closeEvidenceModal() {
  $('evidenceModal').classList.remove('on');
  const img = $('evidencePreview');
  img.removeAttribute('src');
  if (img._objectUrl) { URL.revokeObjectURL(img._objectUrl); img._objectUrl = null; }
}

/* ---------------- 事件录像回放（D2） ---------------- */
function closeClipMedia() {
  const video = $('clipVideo');
  if (video) {
    try { video.pause(); } catch (e) {}
    video.removeAttribute('src');
    try { video.load(); } catch (e) {}
    video.style.display = 'none';
  }
  if (S.clipObjectUrl) { URL.revokeObjectURL(S.clipObjectUrl); S.clipObjectUrl = null; }
}

function closeClipModal() {
  $('clipModal').classList.remove('on');
  closeClipMedia();
}

async function openClipModal(id) {
  const item = S.incidents.find(i => i.id === id);
  const modal = $('clipModal');
  const video = $('clipVideo');
  const msg = $('clipMsg');
  const ts = item && item.ts ? ' · ' + (item.ts || '').slice(0, 19).replace('T', ' ') : '';
  $('clipTitle').textContent = `${(item && item.title) || '事件'} · 录像回放${ts}`;
  $('clipStatus').textContent = '加载中…';
  $('clipStatus').className = 'tag muted';
  closeClipMedia();
  msg.style.display = 'block';
  msg.textContent = '正在加载录像片段…';
  modal.classList.add('on');
  try {
    const res = await fetch(`/api/incidents/${encodeURIComponent(id)}/clip`, {
      headers: authHeaders(), cache: 'no-store',
    });
    if (!res.ok) {
      let detail = '';
      try { detail = (await res.json()).detail || ''; } catch (e) {}
      throw new Error(detail || (res.status === 404 ? '该事件没有录像片段，或片段已过期被清理' : '录像加载失败 ' + res.status));
    }
    const blob = await res.blob();
    if (!modal.classList.contains('on')) return;
    closeClipMedia();
    S.clipObjectUrl = URL.createObjectURL(blob);
    video.src = S.clipObjectUrl;
    video.style.display = 'block';
    msg.style.display = 'none';
    $('clipStatus').textContent = '已加载';
    $('clipStatus').className = 'tag ok';
    video.play().catch(() => {});
  } catch (e) {
    msg.style.display = 'block';
    msg.textContent = e.message;
    $('clipStatus').textContent = '不可用';
    $('clipStatus').className = 'tag bad';
  }
}

/* ---------------- 实时预览：HLS 优先，失败回退 snapshot 轮询 ----------------
   G 组：mediamtx 开启 hls: yes 后，用本地 hls.js（或 Safari 原生 HLS）播放
   http://<host>:8888/<ingest_path>/index.m3u8；不可用/超时自动回退老的快照轮询。
   快照轮询不把令牌拼进图片 URL（会泄漏到日志），用 fetch + blob 逐帧取回再交给 <img>，
   复用 worker 共享帧源、不新建 RTSP 连接。 */
const LIVE_INTERVAL_MS = 200;

function previewMode() {
  return (S.preview && S.preview.mode) || 'snapshot';
}

function cameraHlsUrl(cam) {
  if (!cam || previewMode() === 'snapshot') return null;
  if (cam.source_type !== 'mediamtx' || !cam.ingest_path) return null;
  const base = (S.preview.hls_base_url || `${location.protocol}//${location.hostname}:8888`).replace(/\/+$/, '');
  return `${base}/${encodeURIComponent(cam.ingest_path)}/index.m3u8`;
}

function attachHls(video, url, onFail) {
  let failed = false;
  const fail = () => { if (failed) return; failed = true; try { onFail && onFail(); } catch (e) {} };
  const timer = setTimeout(() => { if (!failed && video.readyState < 2) fail(); }, 8000);
  const clearTimer = () => { try { clearTimeout(timer); } catch (e) {} };
  const onPlaying = () => clearTimer();
  video.addEventListener('playing', onPlaying);
  if (video.canPlayType && video.canPlayType('application/vnd.apple.mpegurl')) {
    const onErr = () => { if (!failed) fail(); };
    video.addEventListener('error', onErr);
    video.src = url;
    video.play().catch(() => {});
    return {
      destroy() {
        clearTimer();
        try { video.removeEventListener('playing', onPlaying); video.removeEventListener('error', onErr); } catch (e) {}
        video.removeAttribute('src'); try { video.load(); } catch (e) {}
      },
    };
  }
  if (window.Hls && window.Hls.isSupported()) {
    const hls = new window.Hls({ lowLatencyMode: true, liveSyncDurationCount: 2, maxBufferLength: 8 });
    hls.on(window.Hls.Events.ERROR, (_, data) => {
      if (!data || !data.fatal) return;
      try { hls.destroy(); } catch (e) {}
      fail();
    });
    hls.on(window.Hls.Events.MANIFEST_PARSED, () => { video.play().catch(() => {}); });
    hls.loadSource(url);
    hls.attachMedia(video);
    return {
      destroy() {
        clearTimer();
        try { video.removeEventListener('playing', onPlaying); } catch (e) {}
        try { hls.destroy(); } catch (e) {}
        video.removeAttribute('src');
      },
    };
  }
  clearTimer();
  fail();
  return { destroy() {} };
}

function liveStatus(text, bad) {
  const el = $('liveStatus');
  if (!el) return;
  el.textContent = text;
  el.className = 'tag ' + (bad ? 'bad' : 'ok');
}

async function pollLiveFrame() {
  if (!S.liveCameraId || S.liveBusy) return;
  S.liveBusy = true;
  const cid = S.liveCameraId;
  try {
    const res = await fetch(`/api/cameras/${encodeURIComponent(cid)}/snapshot`, {
      headers: authHeaders(), cache: 'no-store',
    });
    if (cid !== S.liveCameraId) return;   // 弹窗已关闭或切到别的摄像头，丢弃过期响应
    if (res.ok) {
      const blob = await res.blob();
      if (cid !== S.liveCameraId) return;
      if (S.liveObjectUrl) URL.revokeObjectURL(S.liveObjectUrl);
      S.liveObjectUrl = URL.createObjectURL(blob);
      const img = $('liveImg');
      img.src = S.liveObjectUrl;
      img.style.display = 'block';
      $('liveMsg').style.display = 'none';
      liveStatus('● 实时 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false }), false);
    } else if (res.status === 503) {
      liveStatus('等待画面（摄像头可能未启动）', true);
      $('liveImg').style.display = 'none';
      $('liveMsg').style.display = 'block';
      $('liveMsg').textContent = '等待实时画面…\n摄像头未启动或视频流未连接，启动后可在此观看。';
    } else if (res.status === 401) {
      const t = window.prompt('需要 API 令牌（CAMWATCH_API_TOKEN），请输入：', token());
      if (t && t.trim()) localStorage.setItem('camwatch_token', t.trim());
      liveStatus('需要令牌', true);
    } else {
      liveStatus('取帧失败 ' + res.status, true);
    }
  } catch (e) {
    if (cid === S.liveCameraId) liveStatus('连接失败：' + e.message, true);
  } finally {
    S.liveBusy = false;
  }
}

function stopLiveHls() {
  clearTimeout(S.liveHlsFallbackTimer);
  S.liveHlsFallbackTimer = null;
  if (S.liveHls) { try { S.liveHls.destroy(); } catch (e) {} S.liveHls = null; }
  const video = $('liveVideo');
  if (video) {
    video.onplaying = null;
    video.style.display = 'none';
    video.removeAttribute('src');
    try { video.load(); } catch (e) {}
  }
}

function startLiveSnapshot(cameraId) {
  if (cameraId !== S.liveCameraId) return;
  const video = $('liveVideo');
  if (video) { video.style.display = 'none'; video.removeAttribute('src'); try { video.load(); } catch (e) {} }
  clearInterval(S.liveTimer);
  pollLiveFrame();
  S.liveTimer = setInterval(pollLiveFrame, LIVE_INTERVAL_MS);
}

function openLiveStream(cameraId) {
  const cam = S.cameras.find(c => c.id === cameraId);
  $('liveTitle').textContent = '实时监控 · ' + (cam ? cam.name : cameraId);
  clearInterval(S.liveTimer);
  S.liveTimer = null;
  stopLiveHls();
  const img = $('liveImg');
  img.removeAttribute('src');
  img.style.display = 'none';
  $('liveMsg').style.display = 'block';
  $('liveMsg').textContent = '正在连接实时画面…';
  liveStatus('连接中…', false);
  S.liveCameraId = cameraId;
  $('liveModal').classList.add('on');
  const url = cameraHlsUrl(cam);
  if (url) {
    const video = $('liveVideo');
    video.style.display = 'block';
    $('liveMsg').style.display = 'none';
    liveStatus('连接 HLS 预览…', false);
    S.liveHls = attachHls(video, url, () => {
      if (S.liveCameraId !== cameraId) return;
      stopLiveHls();
      liveStatus('HLS 不可用，回退快照轮询', true);
      startLiveSnapshot(cameraId);
    });
    video.onplaying = () => { if (S.liveCameraId === cameraId) liveStatus('● HLS 实时', false); };
    return;
  }
  startLiveSnapshot(cameraId);
}

function closeLiveModal() {
  clearInterval(S.liveTimer);
  S.liveTimer = null;
  S.liveCameraId = null;
  stopLiveHls();
  $('liveModal').classList.remove('on');
  const img = $('liveImg');
  img.removeAttribute('src');
  img.style.display = 'none';
  if (S.liveObjectUrl) { URL.revokeObjectURL(S.liveObjectUrl); S.liveObjectUrl = null; }
  $('liveMsg').style.display = 'block';
}

/* ---------------- 综合监控看板 ----------------
   看板配置存后端（GET/PUT /api/dashboard），每路独立轮询 snapshot 拼出实时画面，
   同样复用识别管道帧源、不额外拉流。放大直接复用上面的 openLiveStream。 */
const DASHBOARD_MAX = 9;
const DASH_INTERVAL_MS = 200;   // 5 帧/秒

function releaseDashUrls() {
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

async function loadDashboard() {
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

function dashWaitHtml(cid) {
  return `等待实时画面…<div style="margin-top:6px"><span style="color:#93c5fd;cursor:pointer;text-decoration:underline" onclick="camAction('${cid}','start')">点此启动这一路</span></div>`;
}

function renderDashGrid() {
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

function initDashHls() {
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

function dashSetStatus(cid, text, cls) {
  const el = document.querySelector(`[data-status="${cid}"]`);
  if (el) { el.textContent = text; el.className = 'dash-cell-status tag ' + (cls || 'muted'); }
}

async function pollDashOne(cid) {
  if (S.dashBusy[cid] || !S.dashIds.includes(cid)) return;   // 上一帧未取回则跳过，避免堆叠
  S.dashBusy[cid] = true;
  try {
    const res = await fetch(`/api/cameras/${encodeURIComponent(cid)}/snapshot`, {
      headers: authHeaders(), cache: 'no-store',
    });
    if (!S.dashIds.includes(cid)) return;   // 视图/看板已变化，丢弃过期响应
    if (res.status === 401) {
      const t = window.prompt('需要 API 令牌（CAMWATCH_API_TOKEN），请输入：', token());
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

function pollDashFrames() {
  if (S.view !== 'dashboard' || !S.dashIds.length) return;
  // 已在使用 HLS 的格不再轮询快照；HLS 失败回退后会删除标记自动恢复轮询。
  S.dashIds.forEach(cid => { if (!(S.dashHls && S.dashHls[cid])) pollDashOne(cid); });
}

function openDashPicker() {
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

function closeDashPicker() { $('dashPickerModal').classList.remove('on'); }

async function confirmDashAdd() {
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

async function dashRemove(cid) {
  if (!confirm('从看板移除这一路？（摄像头本身不会被删除）')) return;
  try {
    S.dashIds = await api('/api/dashboard', {
      method: 'PUT', body: JSON.stringify({ camera_ids: S.dashIds.filter(x => x !== cid) }),
    });
    toast('已从看板移除');
    renderDashGrid();
    pollDashFrames();
  } catch (e) { toast(e.message, true); }
}

document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  if ($('evidenceModal').classList.contains('on')) closeEvidenceModal();
  if ($('clipModal').classList.contains('on')) closeClipModal();
  if ($('liveModal').classList.contains('on')) closeLiveModal();
  if ($('cameraModal').classList.contains('on')) closeCameraModal();
  if ($('dashPickerModal').classList.contains('on')) closeDashPicker();
});

/* ---------------- routing ---------------- */
const TITLES = {
  status: ['运行状态', '每个摄像头一条管道：巡检 5s/帧 → 命中关联物切到加密采样 → 送智能判定'],
  dashboard: ['综合监控看板', '把已有摄像头加到看板，最多九路九宫格实时播放；可随时移除任意一路或放大单路'],
  spaces: ['空间管理', '按家里的物理区域划分，摄像头绑定到空间'],
  cameras: ['摄像头', '拉流地址 + 启用哪些事件规则；保存后管道自动热更新'],
  rules: ['事件规则', '两阶段采样周期、关联物、P1 姿态/人脸初筛都在这里调'],
  incidents: ['事件记录', '按时间/类型/级别/标注筛选与分页；可批量标注、导出 CSV 或删除'],
  evaluation: ['评估与漏报', '确认/误报/漏报统计、延迟分位与评估集导出；框选时间即可标记漏报或负样本区间'],
  faces: ['家人库', '人脸比对是陌生人判定的确定性依据，VLM 只做辅助描述']
};

function setView(view) {
  if (!TITLES[view]) return;
  document.querySelectorAll('#nav button').forEach(b => b.classList.toggle('on', b.dataset.view === view));
  S.view = view;
  document.querySelectorAll('main section').forEach(s => s.hidden = (s.id !== 'view-' + view));
  const [t, h] = TITLES[view];
  $('viewTitle').textContent = t;
  $('viewHint').textContent = h;
  loadView();
}

document.querySelectorAll('#nav button').forEach(btn => {
  btn.onclick = () => setView(btn.dataset.view);
});

function loadView() {
  clearInterval(S.timer);
  clearInterval(S.cooldownTimer);
  clearInterval(S.dashTimer); S.dashTimer = null;
  releaseDashUrls();
  if ($('liveModal') && $('liveModal').classList.contains('on')) closeLiveModal();
  if (S.view === 'dashboard') loadDashboard();
  if (S.view === 'status') {
    loadStatus();
    S.timer = setInterval(loadStatus, 2000);
    S.cooldownTimer = setInterval(tickCooldowns, 1000);
  }
  if (S.view === 'incidents') {
    loadIncidents();
    S.timer = setInterval(loadIncidents, 5000);
    S.cooldownTimer = setInterval(tickCooldowns, 1000);  // 按钮旁冷却倒计时逐秒刷新
  }
  if (S.view === 'evaluation') loadEvaluation();
  if (S.view === 'cameras') loadCameras();
  if (S.view === 'rules') loadRules();
  if (S.view === 'spaces') loadSpaces();
  if (S.view === 'faces') loadFaces();
}

/* ---------------- status ---------------- */
const STATE_TAG = { idle: ['ok', '巡检中'], triggered: ['warn', '加密采样'], vlm: ['info', '智能判定'], cooldown: ['', '冷却'], connecting: ['info', '连接中'], stopped: ['', '已停止'], error: ['bad', '错误'] };

function cooldownRemaining(untilWall) {
  const remain = Math.max(0, (Number(untilWall) || 0) - Date.now() / 1000);
  return remain > 0 ? Math.ceil(remain) : 0;
}
function tickCooldowns() {
  document.querySelectorAll('[data-cooldown-until]').forEach(el => {
    const remain = cooldownRemaining(Number(el.dataset.cooldownUntil));
    el.textContent = remain > 0 ? `冷却 ${remain}s` : '冷却结束';
  });
}

/* P1：把全局 VLM 队列（含积压趋势告警）与流缓冲队列画进运行状态页。 */
function queueTagHtml(q) {
  if (!q || !q.enabled) return '<span class="tag muted" id="queueTag">队列 未启用</span>';
  const cls = q.backlog_alert ? 'tag bad' : (q.queued > 0 ? 'tag warn' : 'tag');
  const trend = q.depth_trend === 'rising' ? '↑' : q.depth_trend === 'falling' ? '↓' : '→';
  const tip = `等待 ${q.queued}/${q.queue_max} · 在途 ${q.inflight}/${q.max_concurrency} · 最老等待 ${q.oldest_wait_s}s · 连续上升 ${q.rising_streak} 次 · 排队超时 ${q.wait_timeouts} 次`;
  return `<span class="${cls}" id="queueTag" title="${esc(tip)}">队列 ${q.queued}/${q.queue_max} ${trend}${q.backlog_alert ? ' ⚠积压' : ''}</span>`;
}
function notifyCellHtml(s) {
  const n = s.notify;
  if (!n || (!n.configured && !n.quiet_now && !n.suppressed_today)) return '';
  const parts = [];
  if (n.quiet_now) parts.push('<span style="color:var(--bad)">免打扰中</span>');
  if (n.suppressed_today) parts.push(`今日抑制 ${n.suppressed_today} 条`);
  if (n.dedup_window_s > 0) parts.push(`去重 ${n.dedup_window_s}s`);
  return parts.length ? `<div style="font-size:11px;margin-top:3px">通知策略：${parts.join(' · ')}</div>` : '';
}

function queueCellHtml(s) {
  const q = s.vlm_queue, d = s.delay_queue || {};
  const trend = q ? (q.depth_trend === 'rising' ? '↑' : q.depth_trend === 'falling' ? '↓' : '→') : '→';
  // 每行一个信息；信息项数量不固定，有几项就显示几行（可超过 5 行）
  const lines = [`判定 ${s.vlm_calls} 次`];
  if (s.vlm_inflight) lines.push(`判定在途 +${s.vlm_inflight}`);
  if (q && q.enabled) {
    lines.push(
      `等待 ${q.queued}/${q.queue_max} ${trend}`,
      `在途 ${q.inflight}/${q.max_concurrency}`,
      `最老 ${q.oldest_wait_s}s`,
      `超时 ${q.wait_timeouts}`,
    );
    if (d.delay_queue_len) lines.push(`缓冲 ${d.delay_queue_len}/${d.delay_queue_cap}`);
  }
  const title = lines.join(' · ');
  return `<div class="queue-detail" title="${esc(title)}">${lines.map(l => `<div>${esc(l)}</div>`).join('')}</div>`
    + (q && q.backlog_alert ? `<div style="color:var(--bad);font-size:11px">⚠ ${esc(q.backlog_reason)}</div>` : '');
}

async function loadStatus() {
  try {
    S.status = await api('/api/status');
    S.cameras = await api('/api/cameras');
    // 每 2 秒随状态刷新队列趋势告警（reloadAll 的 health 只在页面加载时取一次）
    if (S.status.length && $('queueTag')) $('queueTag').outerHTML = queueTagHtml(S.status[0].vlm_queue);
  } catch (e) { $('statusBody').textContent = '读取失败: ' + e.message; return; }
  const camName = Object.fromEntries(S.cameras.map(c => [c.id, c.name]));
  if (!S.status.length) { $('statusBody').className = 'empty'; $('statusBody').textContent = '还没有摄像头。先到「摄像头」页新增一个。'; return; }
  $('statusBody').className = '';
  $('statusBody').innerHTML = `<div class="status-wrap"><table class="status-table">
    <colgroup>
      <col class="col-cam"/><col class="col-state"/><col class="col-rule"/><col class="col-num"/><col class="col-num"/><col class="col-conn"/><col class="col-hit"/><col class="col-ai"/><col class="col-flag"/><col class="col-review"/><col class="col-act"/>
    </colgroup>
    <thead><tr>
      <th>摄像头</th><th>状态</th><th>当前规则 / 消息</th><th>采样</th><th>预取</th><th>连接</th><th>目标命中</th><th>智能判定</th><th>事件</th><th title="先行候选 / 复核完成 / 复核误报">候选 / 复核 / 误报</th><th></th>
    </tr></thead><tbody>${S.status.map(s => {
      const [cls, label] = STATE_TAG[s.state] || ['', s.state];
      return `<tr>
        <td><b>${esc(camName[s.camera_id] || s.camera_name || s.camera_id)}</b></td>
        <td><span class="tag ${cls}">${label}</span></td>
        <td><div class="mono">${esc(s.active_rule || '—')}</div><div class="muted" style="font-size:12px">${esc(s.message || '')}</div>
            ${(s.rules || []).length ? `<div style="margin-top:4px">${s.rules.map(r => {
              const cooling = r.state === 'cooldown';
              const until = Number(r.cooldown_until_wall) || 0;
              const remain = cooling ? cooldownRemaining(until) : 0;
              const stateLabel = (STATE_TAG[r.state] || ['', r.state])[1];
              return `<div class="muted" style="font-size:11px">· ${esc(r.rule_name || r.rule_id)}: ${esc(stateLabel)} ${esc((r.message || '').slice(0, 46))}${cooling ? ` <span class="cooldown-countdown" data-cooldown-until="${until}">冷却 ${remain}s</span>` : ''}</div>`;
            }).join('')}</div>` : ''}
            ${s.last_error ? `<div style="color:var(--bad);font-size:12px">${esc(s.last_error)}</div>` : ''}
            ${notifyCellHtml(s)}</td>
        <td class="mono num">${s.samples_total}</td><td class="mono num" title="P1-3 后台预取小图帧数">${s.prefetch_frames ?? 0}</td>
        <td class="mono num" title="单 RTSP 连接；解码 ${s.decoded_fps ?? 0}fps；最新帧 ${s.last_frame_age_s ?? 0}s。累计重建次数 / 当前连接寿命：${esc(s.stream_reconnect_reason || '尚未重建')}">${s.rtsp_connections ?? 1}<span class="muted"> / ${Math.round(s.stream_opened_age_s ?? 0)}s</span><div class="muted" style="font-size:11px">${s.decoded_fps ?? 0}fps · ${s.last_frame_age_s ?? 0}s</div></td><td class="mono num">${s.yolo_hits}</td>
        <td class="cell-ai">${queueCellHtml(s)}</td><td class="mono num">${s.incidents}</td>
        <td class="mono num" title="先行候选 / 复核完成 / 复核误报">${s.candidates_sent ?? 0}<span class="muted"> / ${s.reviews_done ?? 0} / ${s.false_positives ?? 0}</span></td>
        <td class="act">
          <button class="btn sm" onclick="camAction('${s.camera_id}','start')">启动</button>
          <button class="btn sm" onclick="camAction('${s.camera_id}','stop')">停止</button>
        </td></tr>`;
    }).join('')}</tbody></table></div>`;
  tickCooldowns();
}

async function camAction(id, action) {
  try { await api(`/api/cameras/${id}/${action}`, { method: 'POST' }); toast(action === 'start' ? '已启动' : '已停止'); loadStatus(); }
  catch (e) { toast(e.message, true); }
}

async function resetCameraCooldown(cameraId) {
  try {
    const r = await api(`/api/cameras/${cameraId}/reset-cooldown`, { method: 'POST' });
    toast(`已重置此摄像头冷却（${r.was_cooling_count} 条规则正在冷却），不影响其他摄像头`);
    // 本地即时反馈：清掉当前页该摄像头所有倒计时标记，无需等下次轮询。
    document.querySelectorAll(`[data-cooldown-until]`).forEach(el => {
      const row = el.closest('tr');
      const btn = row && row.querySelector(`button[onclick="resetCameraCooldown('${cameraId}')"]`);
      if (btn) el.remove();
    });
    if (S.view === 'status') loadStatus();
  } catch (e) { toast(e.message, true); }
}

async function resetCooldown(cameraId, ruleId) {
  try {
    const r = await api(`/api/cameras/${cameraId}/rules/${ruleId}/reset-cooldown`, { method: 'POST' });
    toast(r.was_cooling ? '冷却已重置，规则恢复巡检' : '当前不在冷却，已清理残留记录');
    loadStatus();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- spaces ---------------- */
async function loadSpaces() {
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

function fillSpaceSelect() {
  $('camSpace').innerHTML = S.spaces.map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join('');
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

async function createSpace() {
  const name = $('spaceName').value.trim();
  if (!name) return toast('填个空间名', true);
  try {
    await api('/api/spaces', { method: 'POST', body: JSON.stringify({ name, description: $('spaceDesc').value.trim() }) });
    $('spaceName').value = ''; $('spaceDesc').value = '';
    toast('已新增'); loadSpaces();
  } catch (e) { toast(e.message, true); }
}

async function delSpace(id) {
  if (!confirm('删除该空间？绑定到它的摄像头需要另行处理。')) return;
  try { await api(`/api/spaces/${id}`, { method: 'DELETE' }); toast('已删除'); loadSpaces(); }
  catch (e) { toast(e.message, true); }
}

/* ---------------- cameras ---------------- */
async function loadCameras() {
  [S.cameras, S.spaces, S.rules] = await Promise.all([api('/api/cameras'), api('/api/spaces'), api('/api/rules')]);
  fillSpaceSelect();
  $('camRules').innerHTML = S.rules.map(r =>
    `<label class="chk"><input type="checkbox" value="${r.id}" ${['fall','stranger','pet_appear','window_open','water_leak'].includes(r.id) ? 'checked' : ''}/> ${esc(r.name)}</label>`
  ).join('') || '<span class="muted">先创建规则</span>';

  const spaceName = Object.fromEntries(S.spaces.map(s => [s.id, s.name]));
  const ruleName = Object.fromEntries(S.rules.map(r => [r.id, r.name]));
  $('camBody').className = S.cameras.length ? '' : 'empty';
  if (!S.cameras.length) { $('camBody').textContent = '还没有摄像头。'; return; }
  $('camBody').innerHTML = `<table><thead><tr><th>名称</th><th>空间</th><th>来源</th><th>拉流地址</th><th>连接寿命</th><th>规则</th><th></th></tr></thead><tbody>
    ${S.cameras.map(c => `<tr>
      <td><b>${esc(c.name)}</b><div class="muted" style="font-size:11px">${c.enabled ? '启用' : '停用'}</div></td>
      <td>${esc(spaceName[c.space_id] || '—')}</td>
      <td><span class="tag">${esc(c.source_type)}</span></td>
      <td class="mono" style="max-width:280px;word-break:break-all">${esc(maskUrlPassword(c.pull_url) || '—')}</td>
      <td class="mono">${fmtMaxAge(c.stream_max_age_s)}</td>
      <td>${(c.rules || []).map(r => `<span class="tag">${esc(ruleName[r.rule_id] || r.rule_id)}</span>`).join(' ') || '<span class="muted">无</span>'}</td>
      <td style="white-space:nowrap">
        <button class="btn sm primary" onclick="openLiveStream('${c.id}')">实时监控</button>
        <button class="btn sm" onclick="editCam('${c.id}')">编辑</button>
        <button class="btn sm" onclick="probeCam('${c.id}')">测试流</button>
        <button class="btn sm" onclick="toggleCam('${c.id}', ${!c.enabled})">${c.enabled ? '停用' : '启用'}</button>
        <button class="btn sm danger" onclick="delCam('${c.id}')">删除</button>
      </td></tr>`).join('')}</tbody></table>`;
}

/* 连接寿命：空串视为默认 0（关闭周期重建）；非法值回退默认。列表展示 0 显示为“不重建”。 */
function parseMaxAge(v) {
  if (v === '' || v === null || v === undefined) return 0;
  const n = Number(v);
  if (!Number.isFinite(n) || n < 0) return 0;
  return Math.min(86400, n);
}
function fmtMaxAge(v) {
  if (v === null || v === undefined) return '<span class="muted">0s</span>';
  const n = Number(v);
  if (n === 0) return '<span class="muted">不重建</span>';
  return esc(String(Number.isInteger(n) ? n : Math.round(n * 10) / 10)) + 's';
}

async function createCamera() {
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
const CAM_OVERRIDE_FIELDS = [
  ['face_min_px',          '人脸最小像素(px)', 'number', '留空=沿用规则值(规则未设则用全局 CAMWATCH_FACE_MIN_PX)。按 全局→规则→摄像头 逐级覆盖，以更精确层级为准，可放宽可收紧。'],
  ['face_threshold',       '人脸相似度阈值',    'number', '留空=沿用规则值。合法 0~1。'],
  ['use_face',             '启用人脸初筛',      'bool',   '沿用=跟规则；强制开/关=本摄像头覆盖。'],
  ['face_authoritative',   '以人脸比对为准',    'bool',   '沿用=跟规则；强制开=本路不调用 VLM，直接按人脸判。'],
];

/* 渲染某条绑定规则的覆盖参数块。bound=该摄像头已有的 CameraRule 对象。 */
function camOverrideBlockHtml(rule, bound) {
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
function editCam(id) {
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
function quietRowHtml(w) {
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
function addQuietRow(w) {
  $('ceQuietRows').insertAdjacentHTML('beforeend', quietRowHtml(w));
}
function renderQuietRows(list) {
  $('ceQuietRows').innerHTML = (list || []).map(quietRowHtml).join('');
}
function collectQuietRows() {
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
function parseTrackEnabled(v) {
  return v === '1' ? true : (v === '0' ? false : null);
}

function closeCameraModal() { $('cameraModal').classList.remove('on'); S.editingCamera = null; }

async function saveCamera() {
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

async function probeCam(id) {
  toast('正在打开流…');
  try {
    const r = await api(`/api/cameras/${id}/probe`, { method: 'POST' });
    toast(r.ok ? `连接正常 ${r.width}×${r.height} @${r.fps.toFixed(1)}fps` : `失败：${r.message}`, !r.ok);
  } catch (e) { toast(e.message, true); }
}

/* ---------------- ONVIF 发现 ---------------- */
/* 发现结果全部展示（含已添加的设备），已添加的只置灰按钮、不隐藏。
   凭据只在弹窗里输入、随请求发出，不写 localStorage、不落库。 */
const ONVIF = { devices: [], selected: null, streams: [] };

function openOnvifDiscover() {
  $('onvifNetwork').value = S.onvifNetwork || '';
  $('onvifResults').innerHTML = '<span class="muted" style="font-size:12px">输入网段后点「开始扫描」，将匿名列出网段内所有 ONVIF 设备。</span>';
  $('onvifCredPanel').style.display = 'none';
  $('onvifScanInfo').textContent = '';
  $('onvifCredInfo').textContent = '';
  ONVIF.devices = []; ONVIF.selected = null; ONVIF.streams = [];
  $('onvifModal').classList.add('on');
}
function closeOnvifDiscover() { $('onvifModal').classList.remove('on'); }

async function runOnvifScan() {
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

function renderOnvifDevices() {
  const box = $('onvifResults');
  if (!ONVIF.devices.length) {
    box.innerHTML = '<span class="muted" style="font-size:12px">未发现 ONVIF 设备。确认网段正确、设备同网段且已开启 ONVIF；也可缩小网段重试。</span>';
    return;
  }
  box.innerHTML = `<table><thead><tr><th>设备</th><th>地址</th><th>型号 / 厂商</th><th>序列号</th><th>状态</th><th></th></tr></thead><tbody>
    ${ONVIF.devices.map((d, i) => `<tr>
      <td><b>${esc(d.suggested_name || d.model || 'ONVIF 设备')}</b></td>
      <td class="mono">${esc(d.address || (d.ip + ':' + d.port))}</td>
      <td>${esc([d.manufacturer, d.model].filter(Boolean).join(' / ') || '—')}</td>
      <td class="mono" style="font-size:11px">${esc(d.serial_number || '—')}</td>
      <td>${d.already_added ? '<span class="tag ok">已添加</span>' : '<span class="tag">未添加</span>'}</td>
      <td><button class="btn sm ${d.already_added ? '' : 'primary'}" ${d.already_added ? 'disabled title="该摄像头已添加"' : ''} onclick="selectOnvifDevice(${i})">${d.already_added ? '已添加' : '选择'}</button></td>
    </tr>`).join('')}</tbody></table>`;
}

function selectOnvifDevice(idx) {
  const d = ONVIF.devices[idx];
  if (!d || d.already_added) return;
  ONVIF.selected = d;
  ONVIF.streams = [];
  $('onvifCredPanel').style.display = '';
  $('onvifCredInfo').textContent = `已选择 ${d.suggested_name || d.address} · 填入该设备用户名密码后获取流地址`;
  $('onvifStreams').innerHTML = '';
}

async function runOnvifStreamUri() {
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

function renderOnvifStreams() {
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

function applyOnvifStream(idx) {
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

async function toggleCam(id, enabled) {
  try { await api(`/api/cameras/${id}`, { method: 'PUT', body: JSON.stringify({ enabled }) }); toast(enabled ? '已启用' : '已停用'); loadCameras(); }
  catch (e) { toast(e.message, true); }
}

async function delCam(id) {
  if (!confirm('删除该摄像头及其运行中的管道？')) return;
  try { await api(`/api/cameras/${id}`, { method: 'DELETE' }); toast('已删除'); loadCameras(); }
  catch (e) { toast(e.message, true); }
}

/* ---------------- rules ---------------- */
async function loadRules() {
  S.rules = await api('/api/rules');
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

/* 第 4 项为分组：'common'=通用配置（不需要 IT 知识），'advanced'=高级配置（需 IT / 大模型知识，默认收起）。
   保存逻辑仍遍历整个数组，因此字段无论在哪一组都会被正确读写。 */
const RULE_FIELDS = [
  /* 通用配置 */
  ['name', '名称', 'text', 'common'], ['description', '说明', 'text', 'common'],
  ['trigger_mode', '触发方式', 'select:object,schedule,motion', 'common'],
  ['trigger_classes', '关联物(逗号分隔)', 'csv', 'common'],
  ['severity', '级别', 'select:info,low,medium,high,critical', 'common'],
  ['cooldown_s', '冷却(s)', 'number', 'common'],
  /* 人脸路线开关放在通用配置，且必须排在它的三个门控子项之前：
     use_face 若在默认收起的高级配置里，用户找不到开关就会看不到下面两项。 */
  ['use_face', '启用人脸初筛', 'bool', 'common'],
  ['face_empty_as_stranger', '家人库空时见到人即陌生人', 'bool', 'common'],
  ['face_authoritative', '以人脸比对为准（不调用 VLM）', 'bool', 'common'],
  ['save_evidence', '保存证据图', 'bool', 'common'],
  /* 高级配置 */
  ['idle_interval_s', '巡检周期(s)', 'number', 'advanced'], ['active_interval_s', '触发后周期(s)', 'number', 'advanced'],
  ['pre_buffer_s', '触发前缓冲(s)', 'number', 'advanced'], ['window_s', '窗口时长(s)', 'number', 'advanced'],
  ['vlm_max_frames', '送 VLM 帧数', 'number', 'advanced'],
  ['confidence_threshold', 'VLM 置信阈值', 'number', 'advanced'],
  ['object_min_confidence', '关联物最低置信度', 'number', 'advanced'],
  ['use_pose', '启用姿态初筛', 'bool', 'advanced'], ['pose_fall_threshold', '倒地分阈值', 'number', 'advanced'], ['pose_confirm_s', '持续确认(s)', 'number', 'advanced'],
  ['face_threshold', '人脸相似度阈值', 'number', 'advanced'],
  ['face_min_px', '人脸最小像素(留空用全局)', 'number', 'advanced'],
  ['motion_hold_s', '运动保持(s)·C1', 'number', 'advanced'], ['motion_threshold', '运动帧差阈值·C1', 'number', 'advanced'],
  ['candidate_first', '候选先行告警·C2', 'bool', 'advanced'],
  ['candidate_notify', '粗判立即发告警·C2增强', 'bool', 'advanced'],
  ['verdict_key', '判定字段', 'text', 'advanced'],
  ['verdict_value', '判定命中值', 'text', 'advanced'],
  ['confidence_key', '置信字段', 'text', 'advanced'],
  ['vlm_schema', 'VLM 输出 Schema (JSON)', 'json', 'advanced'],
  ['vlm_prompt', 'VLM 提示词', 'textarea', 'advanced'],
];

/* P2：VLM 输出契约默认值——权威在后端 rule_specs.py，经 GET /api/meta/defaults 拉取。
   下方 FALLBACK 仅在接口不可达时兜底，避免新建规则完全不可用；正常路径一律用后端值。 */
const FALLBACK_VLM_SCHEMA = { type: 'object', properties: {
  is_event: { type: 'boolean', description: '画面中是否正在发生该事件' },
  confidence: { type: 'number', minimum: 0, maximum: 1 },
  reason: { type: 'string', description: '判断依据，简短' },
  description: { type: 'string', description: '画面内容客观描述' }
}, required: ['is_event', 'confidence', 'reason'] };
let RULE_DEFAULTS = { vlm_schema: FALLBACK_VLM_SCHEMA, vlm_prompt: '' };
async function loadRuleDefaults() {
  try { RULE_DEFAULTS = await api('/api/meta/defaults'); }
  catch (e) { /* 接口不可达时用兜底值，不阻断页面 */ }
}

/* 数值字段的合法边界，与后端 models.py 的 Field(ge/le) 严格一致。
   min/max 只拦"必然出错"的值；括号里的建议区间见 USER_GUIDE §6.2。 */
const RULE_FIELD_LIMITS = {
  idle_interval_s:      { min: 0.01, max: 3600, step: 0.01, unit: 's', tip: '合法 0.01~3600s，必须>0（为0会让取帧循环空转）。建议：实时事件 3~5s，状态类 120~180s。' },
  active_interval_s:    { min: 0.01, max: 60,   step: 0.01, unit: 's', tip: '合法 0.01~60s，必须>0 且小于窗口时长。建议 0.2~1s。' },
  pre_buffer_s:         { min: 0,    max: 300,  step: 0.01, unit: 's', tip: '合法 0~300s。超过预取缓冲能力（ring_max_frames/prefetch_fps）会被截断。' },
  window_s:             { min: 0,    max: 3600, step: 0.01, unit: 's', tip: '合法 0~3600s。object 模式必须>0；schedule 模式为 0（单帧快照）。' },
  vlm_max_frames:       { min: 1,    max: 32,   step: 1,    unit: '帧', tip: '合法 1~32 帧。实际送 VLM 还会按 token 预算再裁减。' },
  confidence_threshold: { min: 0,    max: 1,    step: 0.01, unit: '', tip: '合法 0~1，建议 0.6。' },
  cooldown_s:           { min: 0,    max: 86400,step: 0.01, unit: 's', tip: '合法 0~86400s（1天）。防重复告警的静默期，过长会漏报。' },
  pose_fall_threshold:  { min: 0,    max: 1,    step: 0.01, unit: '', tip: '合法 0~1，建议 0.6。' },
  pose_confirm_s:       { min: 0,    max: 60,   step: 0.01, unit: 's', tip: '合法 0~60s。在巡检节拍上累计，太小无意义（详见下方关联说明）。' },
  face_threshold:       { min: 0,    max: 1,    step: 0.01, unit: '', tip: '合法 0~1，建议 0.45。' },
  face_min_px:          { min: 4,    max: 4000, step: 1,    unit: 'px', tip: '按 全局→规则→摄像头 逐级覆盖，以更精确层级为准（可放宽可收紧）。留空=沿用上一级（规则未设则用全局 CAMWATCH_FACE_MIN_PX）。顶装俯拍脸小调低、通道平拍脸大调高。' },
  motion_hold_s:        { min: 0.1,  max: 120,  step: 0.1,  unit: 's', tip: '合法 0.1~120s，默认 8s。一次运动信号保持多久算运动期，应覆盖"持续确认+窗口"时长。仅 motion 模式有意义。' },
  motion_threshold:     { min: 0.001,max: 1,    step: 0.001,unit: '', tip: '合法 0.001~1，默认 0.02。缩略帧灰度差像素占比阈值，超过即判定有运动。仅 motion 模式有意义。' },
  object_min_confidence:{ min: 0,    max: 1,    step: 0.01, unit: '', tip: '合法 0~1，建议 0.35。' },
};

/* 表单顶部的关联说明：把后端模型 validator 与文档里的约束前置到用户眼前。 */
function ruleHintsHtml() {
  return `<div class="field full"><label>参数关联（保存前请确认）</label>
    <div style="font-size:11px;line-height:1.7;color:var(--muted);padding:8px 10px;border:1px solid var(--line);border-radius:8px">
      · <b>触发方式与窗口</b>：<code>object</code>/<code>motion</code> 才有"加密采样 + 时序窗口"，要求「窗口时长」&gt;0；<code>schedule</code> 是单帧快照，会忽略窗口时长/加密周期/前置缓冲，窗口时长保持 0 即可。<br>
      · <b>加密周期 &lt; 窗口时长</b>：否则窗口只剩 1 帧，VLM 看不到"从直立到倒地"的过程。建议加密周期 ≤ 窗口的 1/3。<br>
      · <b>C1 运动触发</b>：<code>motion</code> 模式用帧差信号把发现节拍动态提到高频，静止后退回兜底巡检（静止倒地不漏检）。「运动保持」应 ≥ 持续确认+窗口时长；「运动帧差阈值」越小越敏感、也越易被光影误触发。需全局 <code>CAMWATCH_MOTION_ENABLED=1</code>。<br>
      · <b>持续确认 与 巡检周期</b>：pose_confirm_s 在每个评估点上累计，不是连续采样；确认时长小于巡检周期时延迟≈2×巡检周期。motion 模式在运动期走高频节拍可缓解这一点。<br>
      · <b>C2 候选先行</b>：开启后门控通过即先落一条候选事件（独立类型 <code>规则id_candidate</code>）。「粗判立即发告警」开=门控通过即告警（&lt;3s），VLM 复核只更新状态、先发通知不撤回；关=粗判只落本地记录(coarse_only)不告警，VLM 命中才升级正式事件并补发告警、未命中静默标记误报（误报零打扰）。默认关闭。<br>
      · <b>前置缓冲 与 容量</b>：pre_buffer_s 超过预取环形缓冲能力（ring_max_frames ÷ prefetch_fps 秒）后会被截断，多余部分不生效。<br>
      · <b>VLM 输出契约</b>：「判定字段」「置信字段」必须出现在「VLM 输出 Schema」的 <code>properties</code> 里；「判定命中值」要与判定字段的 <code>type</code> 一致（boolean 用 true/false）。改判定字段时必须同步改 Schema，否则 VLM 仍按旧字段输出、判定永远不命中。<br>
      · 数值超界会被拒绝；鼠标悬停任一输入框可看单项合法范围与建议值。
    </div></div>`;
}

function validateRulePayload(p) {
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

/* 门控联动：某些参数只在对应开关/触发方式下才有意义，动态隐藏无关项，
   但元素始终留在 DOM 中，saveRule() 照常读写、切换开关不丢失已填的值。
   值格式：'字段名' = 该 checkbox 勾选时显示；'trigger_mode:motion' = 下拉等于该值时显示。 */
const GATED_FIELDS = {
  pose_fall_threshold: 'use_pose',
  pose_confirm_s: 'use_pose',
  face_threshold: 'use_face',
  face_empty_as_stranger: 'use_face',
  face_authoritative: 'use_face',
  motion_hold_s: 'trigger_mode:motion',
  motion_threshold: 'trigger_mode:motion',
};
const GATE_CONTROLS = ['use_pose', 'use_face', 'trigger_mode'];

function gateSatisfied(gate, view) {
  if (gate.startsWith('trigger_mode:')) return view.trigger_mode === gate.slice(13);
  return !!view[gate];
}

/* 切换开关/触发方式后，即时显示或隐藏被门控的字段。 */
function syncGatedFields() {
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

function fieldHtml(f, v, view) {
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
  if (kind === 'csv') return `<div class="field"${gateAttr}${hidden}><label>${label}</label><input id="${id}" value="${esc((v || []).join(','))}" /></div>`;
  if (kind === 'number') {
    const lim = RULE_FIELD_LIMITS[key];
    const attrs = lim
      ? `min="${lim.min}" max="${lim.max}" step="${lim.step}" title="${esc(lim.tip)}"`
      : 'step="0.01"';
    return `<div class="field"${gateAttr}${hidden}><label>${label} <span class="muted">${lim ? `${lim.min}~${lim.max}${lim.unit || ''}` : ''}</span></label><input id="${id}" type="number" ${attrs} value="${esc(v ?? '')}" /></div>`;
  }
  return `<div class="field"${gateAttr}${hidden}><label>${label}</label><input id="${id}" type="text" value="${esc(v ?? '')}" /></div>`;
}

/* 渲染规则表单：通用配置直接展开，高级配置放在默认收起的 <details> 里。
   <details> 收起时输入框仍在 DOM 中，saveRule() 可照常读写。 */
function renderRuleForm(v) {
  // P2：把对象/布尔值转成表单可编辑的文本（保存时再还原）
  const view = { ...v };
  if (view.vlm_schema && typeof view.vlm_schema === 'object') view.vlm_schema = JSON.stringify(view.vlm_schema, null, 2);
  if (typeof view.verdict_value === 'boolean') view.verdict_value = String(view.verdict_value);
  const common = RULE_FIELDS.filter(f => f[3] !== 'advanced');
  const advanced = RULE_FIELDS.filter(f => f[3] === 'advanced');
  return `
    <div class="section-title">通用配置</div>
    <div class="formgrid">${common.map(f => fieldHtml(f, view[f[0]], view)).join('')}</div>
    <details class="adv-group">
      <summary>高级配置 <span class="muted">采样周期、VLM 与各类阈值等（需 IT / 大模型知识，点击展开）</span></summary>
      <div class="formgrid">
        ${advanced.map(f => fieldHtml(f, view[f[0]], view)).join('')}
        ${ruleHintsHtml()}
      </div>
    </details>`;
}

function editRule(id) {
  const r = S.rules.find(x => x.id === id);
  if (!r) return;
  S.editing = { mode: 'edit', id };
  $('ruleModalTitle').textContent = '编辑规则 · ' + r.name;
  $('ruleForm').innerHTML = renderRuleForm(r);
  syncGatedFields();
  $('ruleModal').classList.add('on');
}

function newRule() {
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
  $('ruleModal').classList.add('on');
}

function closeRuleModal() { $('ruleModal').classList.remove('on'); S.editing = null; }

async function saveRule() {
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

async function delRule(id) {
  if (!confirm('删除该规则？引用它的摄像头会失去对应事件。')) return;
  try { await api(`/api/rules/${id}`, { method: 'DELETE' }); toast('已删除'); loadRules(); }
  catch (e) { toast(e.message, true); }
}

/* ---------------- incidents ---------------- */
/* D3：筛选/分页/导出工具。时间输入转绝对时刻（ISO），后端按配置时区归一。 */
function dtInputToIso(v) {
  if (!v) return '';
  const d = new Date(v);
  return isNaN(d.getTime()) ? v : d.toISOString();
}
function ensureIncidentFilters() {
  const typeEl = $('incType');
  if (!typeEl || !S.rules.length) return;
  const cur = typeEl.value;
  typeEl.innerHTML = '<option value="">全部</option>' + S.rules.map(r => `<option value="${esc(r.id)}">${esc(r.name)}（${esc(r.id)}）</option>`).join('');
  typeEl.value = cur;
}
function incFilterParams(includePaging) {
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
function incFilterChanged() { S.incPage = 1; S.selectedIds.clear(); loadIncidents(); }
function resetIncFilters() {
  ['incCam', 'incSpace', 'incType', 'incSev', 'incLabel', 'incRev', 'incFrom', 'incTo'].forEach(id => {
    const el = $(id); if (el) el.value = '';
  });
  incFilterChanged();
}
function incPageGo(delta) {
  const pages = Math.max(1, Math.ceil(S.incTotal / S.incPageSize));
  const next = Math.min(pages, Math.max(1, S.incPage + delta));
  if (next === S.incPage) return;
  S.incPage = next; S.selectedIds.clear(); loadIncidents();
}
async function downloadWithAuth(path, filename) {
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
async function exportIncidentsCsv() {
  try {
    const qs = incFilterParams(false).toString();
    const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, '');
    const headers = await downloadWithAuth('/api/incidents/export.csv' + (qs ? '?' + qs : ''), `camwatch-incidents-${stamp}.csv`);
    toast(headers.get('X-Export-Truncated') === '1' ? '已导出前 5000 条（超出上限，请缩小时间范围）' : 'CSV 已导出');
  } catch (e) { toast(e.message, true); }
}

async function loadIncidents() {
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
function toggleIncSel(id, checked) {
  if (checked) S.selectedIds.add(id); else S.selectedIds.delete(id);
  const boxes = [...document.querySelectorAll('.inc-sel')];
  const selAll = $('incSelAll');
  if (selAll) selAll.checked = boxes.length > 0 && boxes.every(b => b.checked);
  updateIncSelInfo();
}

function toggleIncSelAll(checked) {
  document.querySelectorAll('.inc-sel').forEach(b => {
    b.checked = checked;
    if (checked) S.selectedIds.add(b.value); else S.selectedIds.delete(b.value);
  });
  updateIncSelInfo();
}

function updateIncSelInfo() {
  const el = $('incSelInfo');
  if (!el) return;
  const n = S.selectedIds.size;
  el.textContent = n ? `已选中 ${n} 条` : '';
}

async function batchDeleteIncidents() {
  const ids = [...S.selectedIds];
  if (!ids.length) { toast('请先勾选要删除的事件'); return; }
  if (!confirm(`确定删除选中的 ${ids.length} 条事件及其证据图？此操作不可恢复。`)) return;
  try {
    const r = await api('/api/incidents/batch-delete', { method: 'POST', body: JSON.stringify({ ids }) });
    S.selectedIds.clear();
    toast(`已删除 ${r.deleted} 条事件`);
    loadIncidents();
  } catch (e) { toast(e.message, true); }
}

async function clearAllIncidents() {
  if (!confirm('确定清空全部事件记录及其证据图？此操作不可恢复。')) return;
  try {
    const r = await api('/api/incidents', { method: 'DELETE' });
    S.selectedIds.clear();
    toast(`已清空 ${r.deleted} 条事件`);
    loadIncidents();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- B 组：事件标注（状态+说明+处理人+时间线） ---------------- */
const ANN_LABELS = {
  unreviewed: ['未标注', ''],
  confirmed: ['已确认', 'ok'],
  false_positive: ['误报', 'bad'],
  ignored: ['已忽略', 'info'],
  needs_review: ['待复核', 'warn'],
};

function annTagHtml(i) {
  const lab = (i.annotation && i.annotation.label) || 'unreviewed';
  const [txt, cls] = ANN_LABELS[lab] || [lab, ''];
  return `<span class="tag ${cls}" title="人工标注状态（与机器复核 review_status 分离）">${esc(txt)}</span>`;
}

function openAnnotationModal(id) {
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

function openBatchAnnotation() {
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

function closeAnnotationModal() {
  $('annModal').classList.remove('on');
  S.editingNoteId = null;
  S.annIds = null;
}

async function saveAnnotation() {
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

async function delIncident(id) {
  if (!confirm('确定删除该事件及其证据图？此操作不可恢复。')) return;
  try {
    await api(`/api/incidents/${id}`, { method: 'DELETE' });
    if (S.editingNoteId === id) S.editingNoteId = null;
    S.selectedIds.delete(id);
    toast('事件已删除'); loadIncidents();
  } catch (e) { toast(e.message, true); }
}

/* ---------------- faces ---------------- */
async function loadFaces() {
  S.faces = await api('/api/faces');
  $('faceDir').textContent = S.faces.dir;
  const people = Object.entries(S.faces.people || {});
  const photos = S.faces.photos || {};
  $('faceBody').innerHTML = people.length
    ? people.map(([n, c]) => {
        const imgs = (photos[n] || []).map(p => {
          const f = p.file || p;  // 兼容旧结构（纯文件名字符串）
          const ts = p.ts || '';
          const url = `/api/faces/photo/${encodeURIComponent(n)}/${encodeURIComponent(f)}`;
          const tip = `${n} / ${f}${ts ? ' · 上传于 ' + ts : ''}`;
          return `<div class="face-thumb"><img data-face-src="${esc(url)}" data-face-title="${esc(tip)}" alt="${esc(n)} 已录入照片，点击放大" title="点击放大 · ${esc(tip)}" onclick="showFacePhoto(this)"/><button class="del" title="删除这张照片" onclick="deleteFacePhoto('${esc(n)}','${esc(f)}')">×</button><span class="ts">${esc(ts)}</span></div>`;
        }).join('');
        const addBtn = `<button class="face-add" title="给「${esc(n)}」追加照片（可多选）" onclick="appendFacePhotos('${esc(n)}')">+</button>`;
        return `<div class="card" style="margin:0"><div style="display:flex;align-items:center;gap:8px"><b>${esc(n)}</b><button class="btn sm ghost" title="修改姓名" onclick="renameFace('${esc(n)}')">改名</button><button class="btn sm danger" title="删除此人所有照片" onclick="deleteFacePerson('${esc(n)}')">删除此人</button></div><div class="muted" style="font-size:12px">${c} 张有效人脸${c < 3 ? '<span style="color:var(--warn)"> · 建议补到 3~5 张不同角度</span>' : ''}</div><div class="face-thumbs">${imgs}${addBtn}</div></div>`;
      }).join('')
    : `<div class="empty">家人库为空。陌生人规则的「家人库空时见到人即陌生人」开关开启时，检出人脸即触发事件；关掉则库空跳过（宁可放过，也不误报）。</div>`;
  if (!S.faces.enabled) $('faceBody').innerHTML += `<div class="empty" style="color:var(--warn)">当前未启用人脸比对（CAMWATCH_FACE_ENABLED=0 或演示模式）。</div>`;
  if (S.faces.fallback) $('faceBody').innerHTML += `<div class="empty" style="color:var(--warn)">${esc(S.faces.message || '人脸比对不可用，陌生人规则已退回纯 VLM 判断')}</div>`;
  fillFaceImages();
}

/* 家人照片走鉴权接口加载（fetch+blob，令牌不进 URL），与证据图同一机制 */
function fillFaceImages() {
  document.querySelectorAll('img[data-face-src]').forEach(async (img) => {
    try {
      const res = await fetch(img.dataset.faceSrc, { headers: authHeaders() });
      if (!res.ok) { img.style.display = 'none'; return; }
      if (img._objectUrl) URL.revokeObjectURL(img._objectUrl);
      img._objectUrl = URL.createObjectURL(await res.blob());
      img.src = img._objectUrl;
    } catch (e) { img.style.display = 'none'; }
  });
}

/* 复用证据大图弹窗查看家人照片 */
async function showFacePhoto(img) {
  const modal = $('evidenceModal');
  const preview = $('evidencePreview');
  $('evidenceTitle').textContent = `家人照片 · ${img.dataset.faceTitle || ''}`;
  preview.removeAttribute('src');
  modal.classList.add('on');
  try {
    const res = await fetch(img.dataset.faceSrc, { headers: authHeaders() });
    if (!res.ok) throw new Error('照片加载失败');
    const blob = await res.blob();
    if (preview._objectUrl) URL.revokeObjectURL(preview._objectUrl);
    preview._objectUrl = URL.createObjectURL(blob);
    preview.src = preview._objectUrl;
  } catch (e) {
    closeEvidenceModal();
    toast(e.message, true);
  }
}

async function deleteFacePhoto(name, filename) {
  if (!confirm(`确定删除「${name}」的这张照片（${filename}）吗？\n删除后会自动重建家人库索引。`)) return;
  try {
    const url = `/api/faces/photo/${encodeURIComponent(name)}/${encodeURIComponent(filename)}`;
    await api(url, { method: 'DELETE' });
    toast('已删除并重建索引');
    loadFaces();
  } catch (e) { toast(e.message, true); }
}

/* 把一组 File 读成 data URL 数组（含 data:image/... 前缀） */
function filesToB64(files) {
  return Promise.all([...files].map(file => new Promise((res, rej) => {
    const fr = new FileReader();
    fr.onload = () => res(fr.result);
    fr.onerror = rej;
    fr.readAsDataURL(file);
  })));
}

/* 给已有家人追加照片：复用录入接口，姓名不变即追加到同一目录/索引 */
function appendFacePhotos(name) {
  const input = document.createElement('input');
  input.type = 'file';
  input.accept = 'image/*';
  input.multiple = true;
  input.style.display = 'none';
  document.body.appendChild(input);
  input.onchange = async () => {
    const files = [...input.files];
    input.remove();
    if (!files.length) return;
    try {
      const images = await filesToB64(files);
      const r = await api('/api/faces', {
        method: 'POST',
        body: JSON.stringify({ name, images_b64: images }),
      });
      const added = r.added ?? 1, total = r.total ?? images.length, failed = r.failed || [];
      if (failed.length) toast(`已追加 ${added}/${total} 张，${failed.length} 张失败：${failed[0].reason}`, true);
      else toast(`已给「${name}」追加 ${added} 张`);
      loadFaces();
    } catch (e) { toast(e.message, true); }
  };
  input.click();
}

async function renameFace(oldName) {
  const newName = (prompt(`把「${oldName}」改名为：`, oldName) || '').trim();
  if (!newName || newName === oldName) return;
  if (!confirm(`确定把家人「${oldName}」改名为「${newName}」吗？\n照片和人脸索引会一并迁移，已产生的历史事件不受影响。`)) return;
  try {
    await api('/api/faces/rename', {
      method: 'PUT',
      body: JSON.stringify({ old_name: oldName, new_name: newName }),
    });
    toast('已改名'); loadFaces();
  } catch (e) { toast(e.message, true); }
}

async function deleteFacePerson(name) {
  if (!confirm(`确定删除家人「${name}」的全部照片吗？\n该姓名下所有照片和人脸索引都会被清除，操作不可恢复。已产生的历史事件不受影响。`)) return;
  try {
    const r = await api(`/api/faces/person/${encodeURIComponent(name)}`, { method: 'DELETE' });
    toast(`已删除「${name}」的 ${r.deleted ?? 0} 张照片`); loadFaces();
  } catch (e) { toast(e.message, true); }
}

async function uploadFace() {
  const name = $('faceName').value.trim();
  const files = [...$('faceFile').files];
  if (!name || !files.length) return toast('填姓名并选择照片', true);
  try {
    const images = await filesToB64(files);
    const r = await api('/api/faces', {
      method: 'POST',
      body: JSON.stringify({ name, images_b64: images }),
    });
    $('faceName').value = ''; $('faceFile').value = '';
    const added = r.added ?? 1, total = r.total ?? images.length;
    const failed = r.failed || [];
    if (failed.length) {
      toast(`已录入 ${added}/${total} 张，${failed.length} 张失败：${failed[0].reason}`, true);
    } else {
      toast(`已录入 ${added} 张`);
    }
    loadFaces();
  } catch (e) { toast(e.message, true); }
}

async function reloadFaces() {
  try { const r = await api('/api/faces/reload', { method: 'POST' }); toast('已重建：' + Object.keys(r.people || {}).length + ' 人'); loadFaces(); }
  catch (e) { toast(e.message, true); }
}

/* ---------------- H 组：评估与漏报 ---------------- */
const MISS_KINDS = { missed: ['漏报', 'bad'], no_event_interval: ['负样本区间', 'info'] };

function fillEvalSelects() {
  const camEl = $('missCam'), ruleEl = $('missRule');
  if (camEl) {
    const cur = camEl.value;
    camEl.innerHTML = S.cameras.length
      ? S.cameras.map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join('')
      : '<option value="">请先添加摄像头</option>';
    camEl.value = cur && S.cameras.some(c => c.id === cur) ? cur : (S.cameras[0] ? S.cameras[0].id : '');
  }
  if (ruleEl) {
    const cur = ruleEl.value;
    ruleEl.innerHTML = '<option value="">未指定</option>' + S.rules.map(r => `<option value="${esc(r.id)}">${esc(r.name)}（${esc(r.id)}）</option>`).join('');
    ruleEl.value = cur;
  }
}
function evalRangeParams() {
  const p = new URLSearchParams();
  if ($('evalFrom').value) p.set('from', dtInputToIso($('evalFrom').value));
  if ($('evalTo').value) p.set('to', dtInputToIso($('evalTo').value));
  return p;
}
function groupKeyLabel(key) {
  if (!key) return '（未指定）';
  if ($('evalGroup').value === 'camera') {
    const c = S.cameras.find(x => x.id === key);
    return c ? c.name : key;
  }
  const r = S.rules.find(x => x.id === key);
  return r ? `${r.name}（${key}）` : key;
}
function evalCardHtml(label, value, tip) {
  return `<span title="${esc(tip || '')}">${esc(label)} <b>${esc(String(value))}</b></span>`;
}
function fmtRate(v) { return v == null ? '—' : (Number(v) * 100).toFixed(1) + '%'; }
function fmtSec(v) { return v == null ? '—' : Number(v).toFixed(2) + 's'; }
function latPair(st) {
  if (!st || !st.count) return '—';
  return `${fmtSec(st.p50)} / ${fmtSec(st.p95)}（n=${st.count}）`;
}

async function loadEvaluation() {
  fillEvalSelects();
  const params = evalRangeParams();
  params.set('group_by', $('evalGroup').value);
  try {
    const [sum, reports] = await Promise.all([
      api('/api/evaluation/summary?' + params.toString()),
      api('/api/evaluation/miss-reports'),
    ]);
    renderEvaluationSummary(sum);
    renderMissReports(reports || []);
  } catch (e) {
    $('evalBody').className = 'empty';
    $('evalBody').textContent = '评估指标加载失败：' + e.message;
  }
}

function renderEvaluationSummary(sum) {
  const t = (sum && sum.totals) || {};
  $('evalCards').innerHTML = [
    evalCardHtml('事件', t.events ?? 0, '时间范围内事件数'),
    evalCardHtml('人工确认', t.confirmed ?? 0, '标注为已确认的事件数'),
    evalCardHtml('误报', t.false_positive ?? 0, '标注为误报的事件数'),
    evalCardHtml('漏报', t.missed ?? 0, '来自「漏报」区间记录（框选时间段）'),
    evalCardHtml('召回', fmtRate(t.recall), '确认 / (确认 + 漏报)；分母为 0 时显示 —'),
    evalCardHtml('误报率', fmtRate(t.false_positive_rate), '误报 / (确认 + 误报)'),
    evalCardHtml('误报/天', t.false_positive_per_day == null ? '—' : Number(t.false_positive_per_day).toFixed(2), '误报数 / 统计天数'),
    evalCardHtml('统计天数', (sum.range && sum.range.days) ?? '—'),
  ].join('');
  const groups = (sum && sum.groups) || [];
  if (!groups.length) {
    $('evalBody').className = 'empty';
    $('evalBody').textContent = '该时间范围内暂无事件或漏报记录。';
  } else {
    $('evalBody').className = '';
    $('evalBody').innerHTML = `<table><thead><tr>
      <th>分组</th><th>事件</th><th>确认</th><th>误报</th><th>漏报</th>
      <th title="确认 / (确认 + 漏报)">召回</th><th title="误报 / (确认 + 误报)">误报率</th>
      <th title="误报数 / 统计天数">误报/天</th>
      <th title="事发到落库端到端延迟 P50 / P95">端到端 P50/P95</th>
      <th title="VLM 排队等待 P50 / P95">排队 P50/P95</th>
      <th title="VLM 推理 P50 / P95">推理 P50/P95</th>
    </tr></thead><tbody>${groups.map(g => {
      const lat = g.latency || {};
      const extra = `忽略 ${g.ignored} · 待复核 ${g.needs_review} · 未标注 ${g.unreviewed} · 候选 ${g.is_candidate} · 复核失败 ${g.review_failed}`;
      return `<tr>
        <td><b>${esc(groupKeyLabel(g.key))}</b><div class="muted" style="font-size:11px">${esc(extra)}</div></td>
        <td class="mono num">${g.events}</td>
        <td class="mono num">${g.confirmed}</td>
        <td class="mono num">${g.false_positive}</td>
        <td class="mono num">${g.missed}</td>
        <td class="mono num">${fmtRate(g.recall)}</td>
        <td class="mono num">${fmtRate(g.false_positive_rate)}</td>
        <td class="mono num">${g.false_positive_per_day == null ? '—' : Number(g.false_positive_per_day).toFixed(2)}</td>
        <td class="mono">${latPair(lat.analysis_delay_s)}</td>
        <td class="mono">${latPair(lat.vlm_queue_wait_s)}</td>
        <td class="mono">${latPair(lat.vlm_inference_s)}</td>
      </tr>`;
    }).join('')}</tbody></table>`;
  }
  const rt = (sum && sum.runtime) || {};
  const parts = [];
  const cams = rt.cameras || [];
  if (cams.length) {
    parts.push(`<div style="margin-top:6px"><b>运行态</b>（${esc(rt.note || '进程启动以来累计')}）</div>`);
    parts.push(`<table><thead><tr><th>摄像头</th><th>VLM 调用</th><th>失败率</th><th>重试</th><th>硬失败</th><th>候选</th><th>复核完成</th><th>复核误报</th><th>事件</th></tr></thead><tbody>${
      cams.map(c => `<tr><td>${esc(c.camera_name || c.camera_id)}</td><td class="mono num">${c.vlm_calls}</td>
        <td class="mono num">${fmtRate(c.vlm_error_rate)}</td><td class="mono num">${c.vlm_retries}</td>
        <td class="mono num">${c.vlm_hard_failures}</td><td class="mono num">${c.candidates_sent}</td>
        <td class="mono num">${c.reviews_done}</td><td class="mono num">${c.false_positives}</td>
        <td class="mono num">${c.incidents}</td></tr>`).join('')
    }</tbody></table>`);
  }
  const q = rt.vlm_queue;
  if (q && q.enabled !== false) {
    parts.push(`<div style="margin-top:4px">VLM 队列：等待 ${q.queued ?? 0}/${q.queue_max ?? 0} · 在途 ${q.inflight ?? 0}/${q.max_concurrency ?? 0}${q.backlog_alert ? ' · <span class="tag bad">积压</span>' : ''}</div>`);
  } else if (q) {
    parts.push('<div style="margin-top:4px">VLM 队列：未启用</div>');
  }
  $('evalRuntime').innerHTML = parts.join('');
}

function renderMissReports(list) {
  const el = $('missList');
  if (!list.length) {
    el.className = 'empty';
    el.textContent = '还没有漏报/负样本区间记录。';
    return;
  }
  el.className = '';
  const camName = Object.fromEntries(S.cameras.map(c => [c.id, c.name]));
  const ruleName = Object.fromEntries(S.rules.map(r => [r.id, r.name]));
  el.innerHTML = `<table><thead><tr><th>时间区间</th><th>摄像头</th><th>规则</th><th>类型</th><th>说明</th><th>记录人</th><th>操作</th></tr></thead><tbody>${
    list.map(r => {
      const [txt, cls] = MISS_KINDS[r.kind] || [r.kind, ''];
      const span = `${esc((r.start_ts || '').slice(0, 16).replace('T', ' '))} ~ ${esc((r.end_ts || '').slice(0, 16).replace('T', ' '))}`;
      return `<tr><td class="mono">${span}</td>
        <td>${esc(camName[r.camera_id] || r.camera_id)}</td>
        <td>${r.rule_id ? esc(ruleName[r.rule_id] || r.rule_id) : '<span class="muted">未指定</span>'}</td>
        <td><span class="tag ${cls}">${esc(txt)}</span></td>
        <td>${esc(r.reason || '—')}</td>
        <td>${esc(r.created_by || '—')}</td>
        <td><button class="btn sm danger" onclick="deleteMissReport('${r.id}')">删除</button></td></tr>`;
    }).join('')
  }</tbody></table>`;
}

async function createMissReport() {
  const camera_id = $('missCam').value;
  if (!camera_id) { toast('请先添加并选择摄像头', true); return; }
  const start = $('missStart').value, end = $('missEnd').value;
  if (!start || !end) { toast('请填写开始与结束时间', true); return; }
  try {
    await api('/api/evaluation/miss-reports', {
      method: 'POST',
      body: JSON.stringify({
        camera_id,
        rule_id: $('missRule').value,
        start_ts: dtInputToIso(start),
        end_ts: dtInputToIso(end),
        kind: $('missKind').value,
        reason: $('missReason').value.trim(),
        created_by: $('missBy').value.trim(),
      }),
    });
    $('missReason').value = '';
    toast('已保存漏报区间');
    loadEvaluation();
  } catch (e) { toast(e.message, true); }
}

async function deleteMissReport(id) {
  if (!confirm('删除这条漏报/负样本区间记录？')) return;
  try {
    await api(`/api/evaluation/miss-reports/${id}`, { method: 'DELETE' });
    toast('已删除'); loadEvaluation();
  } catch (e) { toast(e.message, true); }
}

async function exportEvaluation(fmt) {
  try {
    const p = evalRangeParams();
    p.set('format', fmt);
    const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, '');
    const headers = await downloadWithAuth('/api/evaluation/export?' + p.toString(), `camwatch-eval-${stamp}.${fmt}`);
    toast(headers.get('X-Export-Truncated') === '1'
      ? '已导出前 5000 条事件（超出上限，请缩小时间范围）'
      : `评估集 ${String(fmt).toUpperCase()} 已导出`);
  } catch (e) { toast(e.message, true); }
}

/* ---------------- boot ---------------- */
async function reloadAll() {
  try {
    const h = await api('/api/health');
    S.stub = h.stub;
    S.onvifNetwork = h.onvif_network || '';
    S.timezone = h.timezone || '';
    S.preview = h.preview || { mode: 'snapshot', hls_base_url: '' };
    $('tzTag').textContent = '时区 ' + (h.timezone || '未知');
    $('modeTag').className = 'tag ' + (h.stub ? 'warn' : 'ok');
    $('modeTag').textContent = h.stub ? '演示模式 (stub)' : '真实模式';
    $('queueTag').outerHTML = queueTagHtml(h.vlm_queue);
  } catch (e) { $('modeTag').textContent = '后端未就绪'; }
  [S.spaces, S.cameras, S.rules] = await Promise.all([
    api('/api/spaces'), api('/api/cameras'), api('/api/rules'), loadRuleDefaults(),
  ]);
  fillSpaceSelect();
  loadView();
}

reloadAll();
