/* 媒体交互：证据/录像/实时监控弹窗与 HLS/快照回退逻辑。 */
import { $, S, api, authHeaders, lazyLoadImages, toast, handleUnauthorized } from './core.js';
import { loadLiveControls, unloadLiveControls } from './camera_control.js';

/* 证据图也走鉴权接口：用 fetch+blob，避免把令牌拼进 URL 泄漏到日志 */
export function fillEvidenceImages() {
  /* 缩略图进入视口才拉取（鉴权 fetch+blob，令牌不进 URL） */
  lazyLoadImages('img[data-frame]', img => img.dataset.frame);
}

/* 证据大图同样走鉴权接口，不在 URL 中暴露令牌。 */
export async function showEvidenceModal(id) {
  const item = S.incidents.find(i => i.id === id);
  if (!item) return;
  const modal = $('evidenceModal');
  const img = $('evidencePreview');
  $('evidenceTitle').textContent = `${item.title || '事件证据'} · ${(item.ts || '').slice(0, 19).replace('T', ' ')}`;
  img.removeAttribute('src');
  modal.classList.add('on');
  try {
    const res = await fetch(`/api/incidents/${id}/frame`, { headers: authHeaders(), credentials: 'same-origin' });
    if (res.status === 401) { handleUnauthorized(false); closeEvidenceModal(); return; }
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

export function closeEvidenceModal() {
  $('evidenceModal').classList.remove('on');
  const img = $('evidencePreview');
  img.removeAttribute('src');
  if (img._objectUrl) { URL.revokeObjectURL(img._objectUrl); img._objectUrl = null; }
}

/* ---------------- 事件录像回放（D2） ---------------- */
export function closeClipMedia() {
  const video = $('clipVideo');
  if (video) {
    try { video.pause(); } catch (e) {}
    video.removeAttribute('src');
    try { video.load(); } catch (e) {}
    video.style.display = 'none';
  }
  if (S.clipObjectUrl) { URL.revokeObjectURL(S.clipObjectUrl); S.clipObjectUrl = null; }
}

export function closeClipModal() {
  $('clipModal').classList.remove('on');
  closeClipMedia();
}

export async function openClipModal(id) {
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
      headers: authHeaders(), cache: 'no-store', credentials: 'same-origin',
    });
    if (res.status === 401) { handleUnauthorized(false); closeClipModal(); return; }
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
export const LIVE_INTERVAL_MS = 200;

export function previewMode() {
  return (S.preview && S.preview.mode) || 'snapshot';
}

export function cameraHlsUrl(cam) {
  if (!cam || previewMode() === 'snapshot') return null;
  if (cam.source_type !== 'mediamtx' || !cam.ingest_path) return null;
  const base = (S.preview.hls_base_url || `${location.protocol}//${location.hostname}:8888`).replace(/\/+$/, '');
  return `${base}/${encodeURIComponent(cam.ingest_path)}/index.m3u8`;
}

export function attachHls(video, url, onFail) {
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

export function liveStatus(text, bad) {
  const el = $('liveStatus');
  if (!el) return;
  el.textContent = text;
  el.className = 'tag ' + (bad ? 'bad' : 'ok');
}

export async function pollLiveFrame() {
  if (!S.liveCameraId || S.liveBusy) return;
  S.liveBusy = true;
  const cid = S.liveCameraId;
  try {
    const res = await fetch(`/api/cameras/${encodeURIComponent(cid)}/snapshot`, {
      headers: authHeaders(), cache: 'no-store', credentials: 'same-origin',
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
      handleUnauthorized(false);
      liveStatus('需要登录', true);
    } else {
      liveStatus('取帧失败 ' + res.status, true);
    }
  } catch (e) {
    if (cid === S.liveCameraId) liveStatus('连接失败：' + e.message, true);
  } finally {
    S.liveBusy = false;
  }
}

export function stopLiveHls() {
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

export function startLiveSnapshot(cameraId) {
  if (cameraId !== S.liveCameraId) return;
  const video = $('liveVideo');
  if (video) { video.style.display = 'none'; video.removeAttribute('src'); try { video.load(); } catch (e) {} }
  clearInterval(S.liveTimer);
  pollLiveFrame();
  S.liveTimer = setInterval(pollLiveFrame, LIVE_INTERVAL_MS);
}

export function openLiveStream(cameraId) {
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
  loadLiveControls(cameraId);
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

export function closeLiveModal() {
  unloadLiveControls();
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
