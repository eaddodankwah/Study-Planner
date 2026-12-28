(() => {
  const root = document.getElementById('drive-resources');
  if (!root) return;
  const cfg = window.__DRIVE_CONFIG__ || {};
  const courseCode = root.dataset.driveCourse || '';
  const courseId = root.dataset.driveCourseId || '';
  const term = root.dataset.driveTerm || 'General';
  const listEl = document.getElementById('drive-resource-list');
  const emptyEl = document.getElementById('drive-empty');
  const statusEl = document.getElementById('drive-status');
  const progressEl = document.getElementById('drive-progress');
  const fileEl = document.getElementById('drive-file');
  const uploadBtn = document.getElementById('drive-upload-btn');
  const importBtn = document.getElementById('drive-import-btn');
  const syncBtn = document.getElementById('drive-sync-btn');
  const searchEl = document.getElementById('drive-search');
  const catFilterEl = document.getElementById('drive-filter-category');
  const semFilterEl = document.getElementById('drive-filter-semester');
  const categoryEl = document.getElementById('drive-category');
  const yearEl = document.getElementById('drive-academic-year');
  const semEl = document.getElementById('drive-semester');
  const descEl = document.getElementById('drive-description');
  const previewPanel = document.getElementById('drive-preview');
  const previewTitle = document.getElementById('drive-preview-title');
  const previewBody = document.getElementById('drive-preview-body');
  const previewOpen = document.getElementById('drive-preview-open');
  const previewDownload = document.getElementById('drive-preview-download');
  const previewClose = document.getElementById('drive-preview-close');
  let previewObjectUrl = null;
  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || '';

  function setStatus(msg, isError) {
    if (!statusEl) return;
    statusEl.textContent = msg || '';
    statusEl.style.color = isError ? '#b42318' : '';
  }
  function esc(s){ return (s||'').replace(/[&<>"']/g, c=>({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c])); }
  function fmtBytes(n){ if(n===null||n===undefined||n==='') return ''; const x=Number(n); if(!isFinite(x)) return ''; const u=['B','KB','MB','GB']; let i=0,v=x; while(v>=1024&&i<u.length-1){v/=1024;i++;} return `${v.toFixed(v>=10||i===0?0:1)} ${u[i]}`; }

  async function api(url, opts={}){
    const headers = {'Accept':'application/json', ...(opts.headers||{})};
    if (!['GET', 'HEAD', 'OPTIONS'].includes((opts.method || 'GET').toUpperCase())) {
      headers['X-CSRF-Token'] = csrfToken;
    }
    const res = await fetch(url, {...opts, headers, credentials:'same-origin'});
    const data = await res.json().catch(()=>({ok:false,error:'Unexpected server response.'}));
    if(!res.ok || data.ok===false){ const err = new Error(data.error || 'Request failed.'); err.reauth = data.reauth; throw err; }
    return data;
  }

  function render(items){
    if(!listEl) return;
    listEl.innerHTML = '';
    const q = (searchEl?.value || '').trim().toLowerCase();
    const cat = (catFilterEl?.value || '').trim();
    const sem = (semFilterEl?.value || '').trim();
    const filtered = items.filter(it => {
      if(cat && (it.category||'') !== cat) return false;
      if(sem && (it.semester||'') !== sem) return false;
      if(q){
        const hay = `${it.title||''} ${it.description||''} ${it.course_code||''} ${it.category||''}`.toLowerCase();
        if(!hay.includes(q)) return false;
      }
      return true;
    });
    // populate semester filter options
    if (semFilterEl) {
      const existing = new Set(Array.from(semFilterEl.options).map(o=>o.value));
      items.forEach(it => { const v=(it.semester||'').trim(); if(v && !existing.has(v)){ const o=document.createElement('option'); o.value=v; o.textContent=v; semFilterEl.appendChild(o); existing.add(v);} });
    }
    if (emptyEl) emptyEl.style.display = filtered.length ? 'none' : '';
    filtered.forEach(it => {
      const li = document.createElement('div');
      li.className = 'material-list__item';
      li.style.alignItems = 'flex-start';
      const meta = [it.category, it.semester, it.academic_year, fmtBytes(it.file_size), it.status].filter(Boolean).join(' • ');
      li.innerHTML = `
        <div style="flex:1;min-width:0;">
          <div class="material-list__name">${esc(it.title || 'Untitled')}</div>
          <div class="material-list__meta">${esc(meta)}</div>
          ${it.description ? `<div class="text-muted" style="font-size:.85rem;margin-top:.2rem;">${esc(it.description)}</div>` : ''}
          ${it.status && it.status !== 'active' ? `<div class="text-muted" style="font-size:.8rem;margin-top:.2rem;">Status: ${esc(it.status)}${it.status==='deleted' ? ' (file missing/deleted in Drive)' : ''}</div>` : ''}
        </div>
        <div style="display:flex;gap:.4rem;flex-wrap:wrap;justify-content:flex-end;">
          <button class="button button--small button--ghost" data-action="preview">Preview</button>
          <a class="button button--small button--ghost" href="/api/drive/resources/${encodeURIComponent(it.id)}/download">Download</a>
          <button class="button button--small button--ghost" data-action="rename">Rename</button>
          <button class="button button--small button--ghost" data-action="move">Move</button>
          <button class="button button--small button--ghost" data-action="remove">Remove ref</button>
          <button class="button button--small button--ghost" data-action="delete" style="color:#b42318;">Delete Drive file</button>
        </div>`;
      li.querySelector('[data-action="preview"]').addEventListener('click', ()=>preview(it));
      li.querySelector('[data-action="rename"]').addEventListener('click', ()=>rename(it));
      li.querySelector('[data-action="move"]').addEventListener('click', ()=>move(it));
      li.querySelector('[data-action="remove"]').addEventListener('click', ()=>removeRef(it));
      li.querySelector('[data-action="delete"]').addEventListener('click', ()=>deleteFile(it));
      listEl.appendChild(li);
    });
  }

  let items = [];
  async function load(){
    try {
      setStatus('Loading resources…');
      const data = await api(`/api/drive/resources?course_code=${encodeURIComponent(courseCode)}`);
      items = data.resources || [];
      render(items);
      setStatus(`${items.length} resource(s).`);
    } catch (e) {
      setStatus(e.message || 'Could not load Drive resources.', true);
      if (e.reauth) setStatus('Google Drive needs reconnection. Open Settings > Storage & Integrations.', true);
    }
  }

  async function upload(){
    const f = fileEl && fileEl.files && fileEl.files[0];
    if(!f){ setStatus('Choose a file to upload.', true); return; }
    const maxBytes = Number(cfg.maxUploadBytes || 25 * 1024 * 1024);
    if(!f.size){ setStatus('The selected file is empty (0 bytes).', true); return; }
    if(maxBytes && f.size > maxBytes){
      setStatus(`File is too large (${fmtBytes(f.size)}). Maximum upload size is ${fmtBytes(maxBytes)}.`, true);
      return;
    }
    const fd = new FormData();
    fd.append('file', f);
    fd.append('course_code', courseCode);
    fd.append('category', categoryEl?.value || 'Other Resources');
    fd.append('description', descEl?.value || '');
    fd.append('academic_year', yearEl?.value || term || 'General');
    fd.append('semester', semEl?.value || 'General');
    uploadBtn.disabled = true; if(progressEl) progressEl.style.display='block';
    setStatus(`Uploading "${f.name}" (${fmtBytes(f.size)}) to your Google Drive…`);
    try {
      let res;
      try {
        res = await fetch('/api/drive/upload', {method:'POST', body:fd, credentials:'same-origin', headers:{'X-CSRF-Token':csrfToken}});
      } catch (netErr) {
        throw new Error('Network error while uploading. Check your internet connection and try again.');
      }
      const ct = (res.headers.get('content-type') || '').toLowerCase();
      const data = ct.includes('application/json') ? await res.json().catch(()=>({})) : {};
      if (res.status === 413) throw new Error(data.error || `File is too large. Maximum upload size is ${fmtBytes(maxBytes)}.`);
      if (res.status === 502 || res.status === 503 || res.status === 504) {
        throw new Error(data.error || 'The server took too long to respond or is restarting. Please try the upload again.');
      }
      if(!res.ok || data.ok===false){
        const err = new Error(data.error || `Upload failed (HTTP ${res.status}). Please try again.`);
        err.reauth = !!data.reauth;
        throw err;
      }
      if(fileEl) fileEl.value=''; if(descEl) descEl.value='';
      setStatus('Uploaded to Google Drive.');
      await load();
    } catch(e){
      if(e && e.reauth) setStatus(e.message || 'Google Drive needs reconnection. Open Settings > Storage & Integrations.', true);
      else setStatus(e.message || 'Upload failed.', true);
    }
    finally { uploadBtn.disabled=false; if(progressEl) progressEl.style.display='none'; }
  }

  async function ensurePicker(){
    if (window.google && google.picker) return;
    await new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = 'https://apis.google.com/js/api.js';
      s.onload = resolve; s.onerror = () => reject(new Error('Could not load Google Picker.'));
      document.head.appendChild(s);
    });
    await new Promise((resolve) => gapi.load('picker', {callback: resolve}));
  }

  async function importFromDrive(){
    try {
      if (!cfg.pickerApiKey) {
        setStatus('Google Picker is not configured yet. Add GOOGLE_PICKER_API_KEY to the server environment.', true);
        return;
      }
      setStatus('Opening Google Picker…');
      await ensurePicker();
      const tok = await api('/api/drive/picker-token');
      const oauthToken = tok.access_token;
      const view = new google.picker.DocsView().setIncludeFolders(false).setSelectFolderEnabled(false);
      const picker = new google.picker.PickerBuilder()
        .setDeveloperKey(cfg.pickerApiKey)
        .setAppId(cfg.appId || '')
        .setOrigin(window.location.origin)
        .setOAuthToken(oauthToken)
        .addView(view)
        .addView(new google.picker.DocsUploadView())
        .setCallback(async (data) => {
          if (data.action !== google.picker.Action.PICKED) { setStatus(''); return; }
          const doc = (data.docs || [])[0];
          if (!doc) return;
          try {
            setStatus('Importing selected file…');
            await api('/api/drive/import', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({
              google_file_id: doc.id,
              course_code: courseCode,
              category: categoryEl?.value || 'Other Resources',
              description: descEl?.value || '',
              academic_year: yearEl?.value || term || 'General',
              semester: semEl?.value || 'General'
            })});
            setStatus('Imported from Google Drive.');
            await load();
          } catch(e){ setStatus(e.message || 'Import failed.', true); }
        })
        .build();
      picker.setVisible(true);
    } catch(e){ setStatus(e.message || 'Could not open Google Picker.', true); }
  }

  function clearPreviewObjectUrl(){
    if (previewObjectUrl) { URL.revokeObjectURL(previewObjectUrl); previewObjectUrl = null; }
  }

  function closePreview(){
    clearPreviewObjectUrl();
    if (previewBody) previewBody.innerHTML = '';
    if (previewPanel) previewPanel.style.display = 'none';
    if (previewOpen) { previewOpen.style.display = 'none'; previewOpen.removeAttribute('href'); }
    setStatus('');
  }

  function openPreviewPanel(it, openUrl){
    if (!previewPanel || !previewBody) return;
    clearPreviewObjectUrl();
    previewBody.innerHTML = '';
    if (previewTitle) previewTitle.textContent = it.title || 'Document preview';
    if (previewDownload) previewDownload.href = `/api/drive/resources/${encodeURIComponent(it.id)}/download`;
    if (previewOpen) {
      if (openUrl) { previewOpen.href = openUrl; previewOpen.style.display = ''; }
      else { previewOpen.style.display = 'none'; previewOpen.removeAttribute('href'); }
    }
    previewPanel.style.display = 'grid';
    if (previewPanel.scrollIntoView) previewPanel.scrollIntoView({behavior:'smooth', block:'nearest'});
  }

  function previewMessage(text){
    if (!previewBody) return;
    const p = document.createElement('p');
    p.className = 'text-muted';
    p.style.margin = '0';
    p.textContent = text;
    previewBody.appendChild(p);
  }

  function previewFrame(src, title){
    const frame = document.createElement('iframe');
    frame.className = 'material-viewer__frame';
    frame.src = src;
    frame.title = `Preview of ${title || 'document'}`;
    frame.setAttribute('allow', 'autoplay');
    previewBody.appendChild(frame);
  }

  async function preview(it){
    try {
      setStatus('Opening preview…');
      const res = await fetch(`/api/drive/resources/${encodeURIComponent(it.id)}/preview`, {credentials:'same-origin'});
      const ct = (res.headers.get('content-type') || '').toLowerCase();
      const fileId = it.google_file_id || '';
      const driveViewUrl = fileId ? `https://drive.google.com/file/d/${encodeURIComponent(fileId)}/view` : '';
      const driveEmbedUrl = fileId ? `https://drive.google.com/file/d/${encodeURIComponent(fileId)}/preview` : '';
      if (ct.includes('application/json')) {
        const data = await res.json();
        if(!res.ok || data.ok===false) throw new Error(data.error || 'Preview failed.');
        if (data.kind === 'link') {
          openPreviewPanel(it, data.url || driveViewUrl);
          if (driveEmbedUrl) previewFrame(driveEmbedUrl, it.title);
          else previewMessage('This Google file can be opened in Google Drive using the button above.');
          setStatus('');
          return;
        }
      }
      if (!res.ok) { const d = await res.json().catch(()=>({})); throw new Error(d.error || 'Preview failed.'); }
      const blob = await res.blob();
      const mime = (blob.type || it.mime_type || '').toLowerCase();
      const name = it.title || 'document';
      const ext = name.includes('.') ? name.split('.').pop().toLowerCase() : '';
      openPreviewPanel(it, driveViewUrl);
      if (mime.startsWith('image/')) {
        previewObjectUrl = URL.createObjectURL(blob);
        const img = document.createElement('img');
        img.className = 'material-viewer__image';
        img.src = previewObjectUrl;
        img.alt = `Preview of ${name}`;
        previewBody.appendChild(img);
      } else if (mime.startsWith('video/')) {
        previewObjectUrl = URL.createObjectURL(blob);
        const video = document.createElement('video');
        video.className = 'material-viewer__media';
        video.controls = true;
        video.src = previewObjectUrl;
        previewBody.appendChild(video);
      } else if (mime.startsWith('audio/')) {
        previewObjectUrl = URL.createObjectURL(blob);
        const audio = document.createElement('audio');
        audio.controls = true;
        audio.src = previewObjectUrl;
        previewBody.appendChild(audio);
      } else if (mime.startsWith('text/') || mime === 'application/json' || ['txt','md','markdown','csv','json'].includes(ext)) {
        const text = await blob.text();
        const pre = document.createElement('pre');
        pre.className = 'material-viewer__text';
        pre.textContent = text;
        previewBody.appendChild(pre);
      } else if (mime === 'application/pdf' || ext === 'pdf') {
        previewObjectUrl = URL.createObjectURL(blob);
        previewFrame(previewObjectUrl, name);
      } else if (['doc','docx','ppt','pptx','xls','xlsx','odt','odp','ods'].includes(ext)) {
        if (driveEmbedUrl) {
          previewFrame(driveEmbedUrl, name);
          previewMessage('If this preview does not load, use “Open in Google Drive” or Download above.');
        } else {
          previewMessage('This file type cannot be previewed in the browser. Use Download instead.');
        }
      } else {
        previewMessage('This file type cannot be previewed in the browser. Use Download or Open in Google Drive instead.');
      }
      setStatus('');
    } catch(e){ setStatus(e.message || 'Preview failed.', true); }
  }

  async function rename(it){
    const title = prompt('Rename resource', it.title || '');
    if(!title) return;
    try { await api(`/api/drive/resources/${encodeURIComponent(it.id)}/rename`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({title})}); setStatus('Renamed.'); await load(); }
    catch(e){ setStatus(e.message || 'Rename failed.', true); }
  }
  async function move(it){
    const category = prompt('Move to category (Lecture Notes, Textbooks, Past Questions, Assignments, Personal Notes, Other Resources):', it.category || 'Other Resources');
    if(!category) return;
    try { await api(`/api/drive/resources/${encodeURIComponent(it.id)}/move`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({course_code: courseCode, category, semester: it.semester || 'General', academic_year: it.academic_year || term || 'General'})}); setStatus('Moved.'); await load(); }
    catch(e){ setStatus(e.message || 'Move failed.', true); }
  }
  async function removeRef(it){
    if(!confirm(`Remove "${it.title}" from Study Planner permanently? Its saved app record will be deleted from the database; the file will remain in your Google Drive.`)) return;
    try { await api(`/api/drive/resources/${encodeURIComponent(it.id)}/remove`, {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'}); setStatus('Removed from Study Planner. File still in Google Drive.'); await load(); }
    catch(e){ setStatus(e.message || 'Remove failed.', true); }
  }
  async function deleteFile(it){
    const conf = prompt(`Permanently delete "${it.title}" from Google Drive? This cannot be undone.\nType DELETE to confirm:`);
    if(conf !== 'DELETE') return;
    try { await api(`/api/drive/resources/${encodeURIComponent(it.id)}/delete`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({confirm:'DELETE'})}); setStatus('Deleted from Google Drive.'); await load(); }
    catch(e){ setStatus(e.message || 'Delete failed.', true); }
  }

  async function syncNow(){
    try { setStatus('Syncing…'); syncBtn.disabled=true; await api('/api/drive/sync', {method:'POST'}); await load(); setStatus('Synced.'); }
    catch(e){ setStatus(e.message || 'Sync failed.', true); }
    finally { syncBtn.disabled=false; }
  }

  if (uploadBtn) uploadBtn.addEventListener('click', upload);
  if (importBtn) importBtn.addEventListener('click', importFromDrive);
  if (syncBtn) syncBtn.addEventListener('click', syncNow);
  if (previewClose) previewClose.addEventListener('click', closePreview);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && previewPanel && previewPanel.style.display !== 'none') closePreview();
  });
  if (searchEl) searchEl.addEventListener('input', ()=>render(items));
  if (catFilterEl) catFilterEl.addEventListener('change', ()=>render(items));
  if (semFilterEl) semFilterEl.addEventListener('change', ()=>render(items));

  if (cfg.connected) load();
})();
