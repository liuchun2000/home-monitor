/* 运行状态页：管道状态、VLM 队列标签、冷却倒计时与重置。 */
import { $, S, api, esc, toast } from './core.js';

/* ---------------- status ---------------- */
export const STATE_TAG = { idle: ['ok', '巡检中'], triggered: ['warn', '加密采样'], vlm: ['info', '智能判定'], cooldown: ['', '冷却'], connecting: ['info', '连接中'], stopped: ['', '已停止'], error: ['bad', '错误'] };

export function cooldownRemaining(untilWall) {
  const remain = Math.max(0, (Number(untilWall) || 0) - Date.now() / 1000);
  return remain > 0 ? Math.ceil(remain) : 0;
}
export function tickCooldowns() {
  document.querySelectorAll('[data-cooldown-until]').forEach(el => {
    const remain = cooldownRemaining(Number(el.dataset.cooldownUntil));
    const label = el.dataset.cooldownLabel || '冷却';
    el.textContent = remain > 0 ? `${label} ${remain}s` : '冷却结束';
  });
}

/* 冷却来源分类：规则命中冷却用于防重复告警，降级探测/失败重试/未命中退避属于短时
   内部退避。后端状态消息带有各自成因，按此分类展示以免把短时退避误读为规则冷却。 */
export function cooldownKind(message) {
  const text = String(message || '');
  if (/降级|探测/.test(text)) return { label: '降级探测', cls: 'bad' };
  if (/瞬态失败|后重试/.test(text)) return { label: '失败重试', cls: 'warn' };
  if (/判定命中|直接告警|冷却\s*[\d.]+s/.test(text)) return { label: '命中冷却', cls: 'warn' };
  if (/退避/.test(text)) return { label: '未命中退避', cls: 'muted' };
  return { label: '冷却', cls: 'warn' };
}

/* 状态消息带 `[规则名]` 前缀，冷却标签的 title 只展示成因正文。 */
export function cooldownReason(message) {
  return String(message || '').replace(/^\[[^\]]*\]\s*/, '') || '该规则仍在冷却';
}

/* P1：把全局 VLM 队列（含积压趋势告警）与流缓冲队列画进运行状态页。 */
export function queueTagHtml(q) {
  if (!q || !q.enabled) return '<span class="tag muted" id="queueTag">队列 未启用</span>';
  const cls = q.backlog_alert ? 'tag bad' : (q.queued > 0 ? 'tag warn' : 'tag');
  const trend = q.depth_trend === 'rising' ? '↑' : q.depth_trend === 'falling' ? '↓' : '→';
  const tip = `等待 ${q.queued}/${q.queue_max} · 在途 ${q.inflight}/${q.max_concurrency} · 最老等待 ${q.oldest_wait_s}s · 连续上升 ${q.rising_streak} 次 · 排队超时 ${q.wait_timeouts} 次`;
  return `<span class="${cls}" id="queueTag" title="${esc(tip)}">队列 ${q.queued}/${q.queue_max} ${trend}${q.backlog_alert ? ' ⚠积压' : ''}</span>`;
}
export function notifyCellHtml(s) {
  const n = s.notify;
  if (!n || (!n.configured && !n.quiet_now && !n.suppressed_today)) return '';
  const parts = [];
  if (n.quiet_now) parts.push('<span style="color:var(--bad)">免打扰中</span>');
  if (n.suppressed_today) parts.push(`今日抑制 ${n.suppressed_today} 条`);
  if (n.dedup_window_s > 0) parts.push(`去重 ${n.dedup_window_s}s`);
  return parts.length ? `<div style="font-size:11px;margin-top:3px">通知策略：${parts.join(' · ')}</div>` : '';
}

export function queueCellHtml(s) {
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

export async function loadStatus() {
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
              const kind = cooling ? cooldownKind(r.message) : null;
              return `<div class="muted" style="font-size:11px">· ${esc(r.rule_name || r.rule_id)}: ${esc(stateLabel)} ${esc((r.message || '').slice(0, 46))}${cooling ? ` <span class="tag ${kind.cls} cooldown-countdown" data-cooldown-until="${until}" data-cooldown-label="${esc(kind.label)}" title="${esc(cooldownReason(r.message))}">${esc(kind.label)} ${remain}s</span>` : ''}</div>`;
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

export async function camAction(id, action) {
  try { await api(`/api/cameras/${id}/${action}`, { method: 'POST' }); toast(action === 'start' ? '已启动' : '已停止'); loadStatus(); }
  catch (e) { toast(e.message, true); }
}

export async function resetCameraCooldown(cameraId) {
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

export async function resetCooldown(cameraId, ruleId) {
  try {
    const r = await api(`/api/cameras/${cameraId}/rules/${ruleId}/reset-cooldown`, { method: 'POST' });
    toast(r.was_cooling ? '冷却已重置，规则恢复巡检' : '当前不在冷却，已清理残留记录');
    if (S.view === 'cameras') {
      const { refreshCameraCooldowns } = await import('./cameras.js');
      await refreshCameraCooldowns();
    } else loadStatus();
  } catch (e) { toast(e.message, true); }
}
