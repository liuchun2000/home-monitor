/* 评估与漏报：指标汇总卡片、漏报/负样本区间、评估集导出。 */
import { $, S, api, esc, toast, uiConfirm } from './core.js';
import { downloadWithAuth, dtInputToIso } from './incidents.js';

/* ---------------- H 组：评估与漏报 ---------------- */
export const MISS_KINDS = { missed: ['漏报', 'bad'], no_event_interval: ['负样本区间', 'info'] };

export function fillEvalSelects() {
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
export function evalRangeParams() {
  const p = new URLSearchParams();
  if ($('evalFrom').value) p.set('from', dtInputToIso($('evalFrom').value));
  if ($('evalTo').value) p.set('to', dtInputToIso($('evalTo').value));
  return p;
}
export function groupKeyLabel(key) {
  if (!key) return '（未指定）';
  if ($('evalGroup').value === 'camera') {
    const c = S.cameras.find(x => x.id === key);
    return c ? c.name : key;
  }
  const r = S.rules.find(x => x.id === key);
  return r ? `${r.name}（${key}）` : key;
}
export function evalCardHtml(label, value, tip) {
  return `<span title="${esc(tip || '')}">${esc(label)} <b>${esc(String(value))}</b></span>`;
}
export function fmtRate(v) { return v == null ? '—' : (Number(v) * 100).toFixed(1) + '%'; }
export function fmtSec(v) { return v == null ? '—' : Number(v).toFixed(2) + 's'; }
export function latPair(st) {
  if (!st || !st.count) return '—';
  return `${fmtSec(st.p50)} / ${fmtSec(st.p95)}（n=${st.count}）`;
}

export async function loadEvaluation() {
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

export function renderEvaluationSummary(sum) {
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

export function renderMissReports(list) {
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

export async function createMissReport() {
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

export async function deleteMissReport(id) {
  if (!(await uiConfirm('删除这条漏报/负样本区间记录？', { title: '删除记录', okText: '删除', danger: true }))) return;
  try {
    await api(`/api/evaluation/miss-reports/${id}`, { method: 'DELETE' });
    toast('已删除'); loadEvaluation();
  } catch (e) { toast(e.message, true); }
}

export async function exportEvaluation(fmt) {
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
