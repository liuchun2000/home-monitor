/* 家人库：照片列表、上传/追加/改名/删除、索引重建。 */
import { $, S, api, authHeaders, esc, lazyLoadImages, toast, uiConfirm, uiPrompt, handleUnauthorized } from './core.js';
import { closeEvidenceModal } from './media.js';

/* ---------------- faces ---------------- */
export async function loadFaces() {
  S.faces = await api('/api/faces');
  $('faceDir').textContent = S.faces.dir;
  /* library_capable=false：人脸组件只实现识别（FaceRecognizer），未实现家人库管理
     （FaceLibrary）。隐藏增删改入口，只读展示；后端写接口会返回 501 并带明确提示。 */
  const libOk = S.faces.library_capable !== false;
  if (!libOk) {
    ['faceName', 'faceFile', 'btnUploadFace'].forEach(id => { const el = $(id); if (el) el.disabled = true; });
  }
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
        const addBtn = libOk ? `<button class="face-add" title="给「${esc(n)}」追加照片（可多选）" onclick="appendFacePhotos('${esc(n)}')">+</button>` : '';
        const ops = libOk ? `<button class="btn sm ghost" title="修改姓名" onclick="renameFace('${esc(n)}')">改名</button><button class="btn sm danger" title="删除此人所有照片" onclick="deleteFacePerson('${esc(n)}')">删除此人</button>` : '';
        return `<div class="card" style="margin:0"><div style="display:flex;align-items:center;gap:8px"><b>${esc(n)}</b>${ops}</div><div class="muted" style="font-size:12px">${c} 张有效人脸${c < 3 ? '<span style="color:var(--warn)"> · 建议补到 3~5 张不同角度</span>' : ''}</div><div class="face-thumbs">${imgs}${addBtn}</div></div>`;
      }).join('')
    : `<div class="empty">家人库为空。陌生人规则的「家人库空时见到人即陌生人」开关开启时，检出人脸即触发事件；关掉则库空跳过（宁可放过，也不误报）。</div>`;
  if (!S.faces.enabled) $('faceBody').innerHTML += `<div class="empty" style="color:var(--warn)">当前未启用人脸比对（CAMWATCH_FACE_ENABLED=0 或演示模式）。</div>`;
  if (S.faces.enabled && !libOk) $('faceBody').innerHTML += `<div class="empty" style="color:var(--warn)">当前人脸组件（${esc(S.faces.backend || '未知')}）只实现了识别（FaceRecognizer），未实现家人库管理接口（FaceLibrary），无法录入/改名/删除家人；请改用内置 insightface 实现，或为插件实现 camwatch.plugins.FaceLibrary。</div>`;
  if (S.faces.fallback) $('faceBody').innerHTML += `<div class="empty" style="color:var(--warn)">${esc(S.faces.message || '人脸比对不可用，陌生人规则已退回纯 VLM 判断')}</div>`;
  fillFaceImages();
}

/* 家人照片走鉴权接口加载（fetch+blob，令牌不进 URL），与证据图同一机制 */
export function fillFaceImages() {
  /* 阶段4：照片进入视口才拉取（仍是鉴权 fetch+blob，令牌不进 URL） */
  lazyLoadImages('img[data-face-src]', img => img.dataset.faceSrc);
}

/* 复用证据大图弹窗查看家人照片 */
export async function showFacePhoto(img) {
  const modal = $('evidenceModal');
  const preview = $('evidencePreview');
  $('evidenceTitle').textContent = `家人照片 · ${img.dataset.faceTitle || ''}`;
  preview.removeAttribute('src');
  modal.classList.add('on');
  try {
    const res = await fetch(img.dataset.faceSrc, { headers: authHeaders(), credentials: 'same-origin' });
    if (res.status === 401) { handleUnauthorized(false); closeEvidenceModal(); return; }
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

export async function deleteFacePhoto(name, filename) {
  if (!(await uiConfirm(`确定删除「${name}」的这张照片（${filename}）吗？\n删除后会自动重建家人库索引。`, { title: '删除照片', okText: '删除', danger: true }))) return;
  try {
    const url = `/api/faces/photo/${encodeURIComponent(name)}/${encodeURIComponent(filename)}`;
    await api(url, { method: 'DELETE' });
    toast('已删除并重建索引');
    loadFaces();
  } catch (e) { toast(e.message, true); }
}

/* 把一组 File 读成 data URL 数组（含 data:image/... 前缀） */
export function filesToB64(files) {
  return Promise.all([...files].map(file => new Promise((res, rej) => {
    const fr = new FileReader();
    fr.onload = () => res(fr.result);
    fr.onerror = rej;
    fr.readAsDataURL(file);
  })));
}

/* 给已有家人追加照片：复用录入接口，姓名不变即追加到同一目录/索引 */
export function appendFacePhotos(name) {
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

export async function renameFace(oldName) {
  const newName = ((await uiPrompt(`把「${oldName}」改名为：`, oldName, { title: '家人改名', placeholder: '新姓名' })) || '').trim();
  if (!newName || newName === oldName) return;
  if (!(await uiConfirm(`确定把家人「${oldName}」改名为「${newName}」吗？\n照片和人脸索引会一并迁移，已产生的历史事件不受影响。`, { title: '确认改名', okText: '改名' }))) return;
  try {
    await api('/api/faces/rename', {
      method: 'PUT',
      body: JSON.stringify({ old_name: oldName, new_name: newName }),
    });
    toast('已改名'); loadFaces();
  } catch (e) { toast(e.message, true); }
}

export async function deleteFacePerson(name) {
  if (!(await uiConfirm(`确定删除家人「${name}」的全部照片吗？\n该姓名下所有照片和人脸索引都会被清除，操作不可恢复。已产生的历史事件不受影响。`, { title: '删除家人', okText: '全部删除', danger: true }))) return;
  try {
    const r = await api(`/api/faces/person/${encodeURIComponent(name)}`, { method: 'DELETE' });
    toast(`已删除「${name}」的 ${r.deleted ?? 0} 张照片`); loadFaces();
  } catch (e) { toast(e.message, true); }
}

export async function uploadFace() {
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

export async function reloadFaces() {
  try { const r = await api('/api/faces/reload', { method: 'POST' }); toast('已重建：' + Object.keys(r.people || {}).length + ' 人'); loadFaces(); }
  catch (e) { toast(e.message, true); }
}
