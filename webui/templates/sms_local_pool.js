// 仅列表展示脱敏数据；完整接码链接只在用户显式导出时下载。
let LOCAL_SMS_PAGE = 0;
let LOCAL_SMS_SEQUENCE = 0;
let LOCAL_SMS_BUSY = false;
let LOCAL_SMS_LOADING = false;
let LOCAL_SMS_ITEMS = [];
let LOCAL_SMS_COUNTS = {unused:0, used:0, error:0};
let LOCAL_SMS_TOTAL = 0;
const LOCAL_SMS_SELECTED = new Set();
function renderLocalSmsPoolTools() {
  return `<div class="pool-stats" aria-label="号池概览">
    ${[['all','全部号码'],['unused','未使用'],['used','已使用'],['error','异常号码']].map(([key,label]) => `<div class="stat-card stat-${key}"><span>${label}</span><strong id="localSmsCount-${key}">—</strong><small>${key === 'all' ? '本地号码库存' : key === 'unused' ? '等待任务分配' : key === 'used' ? '含正在验证的号码' : '查看失败原因'}</small></div>`).join('')}
  </div>
  <div class="pool-workspace">
    <section class="import-card" aria-labelledby="importTitle">
      <div class="section-kicker">IMPORT</div><h2 id="importTitle">导入号码</h2>
      <p class="hint">粘贴号码列表，或读取 TXT 文件。每行一条，重复号码自动跳过。</p>
      <label for="localSmsImportText" class="field-label">号码与接码链接</label>
      <textarea id="localSmsImportText" rows="9" spellcheck="false" placeholder="15000000001|https://example.com/sms?token=…&#10;15000000002----https://example.com/sms?token=…"></textarea>
      <label class="file-picker">读取 TXT 文件 <input type="file" accept=".txt,text/plain" aria-label="读取号码列表文件" onchange="readLocalSmsFile(this)"><span>UTF-8 · 最大 2MB</span></label>
      <button type="button" id="localSmsImportButton" class="btn primary full-width" onclick="importLocalSmsNumbers(this)">导入到号池</button>
      <div class="import-notes"><strong>使用说明</strong><p>支持 <code>|</code> 或 <code>----</code> 分隔。大陆 11 位手机号自动补 86，其它号码请带国家码。</p><p>请在控制台配置中选择“本地号码池”。号码分配即记已使用，异常号不会自动复用。</p></div>
    </section>
    <section class="list-card" aria-labelledby="poolTitle">
      <div class="section-heading"><div><div class="section-kicker">NUMBER POOL</div><h2 id="poolTitle">号码管理</h2></div><button type="button" id="localSmsRefresh" class="btn" onclick="loadLocalSmsPool(LOCAL_SMS_PAGE)">↻ 刷新</button></div>
      <div class="pool-toolbar"><label class="filter-label">状态筛选 <select id="localSmsStatus" onchange="loadLocalSmsPool(0)"><option value="">全部状态</option><option value="unused">未使用</option><option value="used">已使用</option><option value="error">异常</option></select></label><button type="button" id="localSmsExport" class="btn" onclick="exportLocalSmsPool(this)">↓ 导出筛选结果</button></div>
      <div class="selection-toolbar"><span id="localSmsSelection">已选 0 项（当前页）</span><div><button type="button" id="localSmsDelete" class="btn danger-quiet" disabled onclick="deleteLocalSmsNumbers(this)">删除选中</button><button type="button" id="localSmsClear" class="btn danger-quiet" onclick="clearLocalSmsPool(this)">清空号池</button></div></div>
      <p id="localSmsMessage" role="status" aria-live="polite" hidden></p>
      <div id="localSmsPoolRows" class="pool-table-wrap" aria-busy="true"></div>
      <footer class="pool-pagination"><span id="localSmsSummary">正在读取号码…</span><div><button type="button" class="btn" id="localSmsPrevious" disabled onclick="loadLocalSmsPool(Math.max(0,LOCAL_SMS_PAGE-1))">上一页</button><button type="button" class="btn" id="localSmsNext" disabled onclick="loadLocalSmsPool(LOCAL_SMS_PAGE+1)">下一页</button></div></footer>
      <p class="security-note">导出为 <code>号码|接码URL</code> TXT，包含当前状态筛选的全部结果，不限当前页。文件含接码凭据，请妥善保管。</p>
    </section>
  </div>`;
}
function localSmsMessage(text, tone = 'info') {
  const node = document.getElementById('localSmsMessage');
  node.textContent = text; node.hidden = !text; node.dataset.tone = tone;
}
function syncLocalSmsActions() {
  const locked = LOCAL_SMS_BUSY || LOCAL_SMS_LOADING;
  document.getElementById('localSmsSelection').textContent = `已选 ${LOCAL_SMS_SELECTED.size} 项（当前页）`;
  document.getElementById('localSmsDelete').disabled = locked || !LOCAL_SMS_SELECTED.size;
  document.getElementById('localSmsClear').disabled = locked || !Object.values(LOCAL_SMS_COUNTS).some(Boolean);
  document.getElementById('localSmsExport').disabled = locked || !LOCAL_SMS_TOTAL;
  ['localSmsImportButton','localSmsRefresh','localSmsStatus'].forEach(id => { document.getElementById(id).disabled = locked; });
  document.querySelectorAll('[data-local-sms-select], #localSmsSelectAll').forEach(node => { node.disabled = locked; });
  document.getElementById('localSmsPrevious').disabled = locked || LOCAL_SMS_PAGE === 0;
  document.getElementById('localSmsNext').disabled = locked || (LOCAL_SMS_PAGE+1)*100 >= LOCAL_SMS_TOTAL;
}
function selectLocalSmsNumber(id, checked) {
  if (LOCAL_SMS_BUSY || LOCAL_SMS_LOADING || !LOCAL_SMS_ITEMS.some(item => item.id === id)) return;
  if (checked) LOCAL_SMS_SELECTED.add(id); else LOCAL_SMS_SELECTED.delete(id);
  document.getElementById('localSmsSelectAll').checked = LOCAL_SMS_ITEMS.length > 0 && LOCAL_SMS_SELECTED.size === LOCAL_SMS_ITEMS.length;
  document.getElementById('localSmsSelectAll').indeterminate = LOCAL_SMS_SELECTED.size > 0 && LOCAL_SMS_SELECTED.size < LOCAL_SMS_ITEMS.length;
  syncLocalSmsActions();
}
function selectAllLocalSmsNumbers(checked) {
  if (LOCAL_SMS_BUSY || LOCAL_SMS_LOADING) return;
  LOCAL_SMS_SELECTED.clear();
  if (checked) LOCAL_SMS_ITEMS.forEach(item => LOCAL_SMS_SELECTED.add(item.id));
  document.querySelectorAll('[data-local-sms-select]').forEach(node => { node.checked = checked; });
  document.getElementById('localSmsSelectAll').indeterminate = false;
  syncLocalSmsActions();
}
async function readLocalSmsFile(input) {
  const file = input.files[0];
  if (!file) return;
  if (file.size > 2 * 1024 * 1024) { localSmsMessage('文件不得超过 2MB', 'error'); return; }
  try { document.getElementById('localSmsImportText').value = await file.text(); localSmsMessage(`已读取 ${file.name || 'TXT 文件'}，点击“导入到号池”完成导入。`); }
  catch (_) { localSmsMessage('读取文件失败', 'error'); }
}
async function importLocalSmsNumbers(button) {
  if (LOCAL_SMS_BUSY || LOCAL_SMS_LOADING) return;
  LOCAL_SMS_BUSY = true; button.disabled = true; syncLocalSmsActions();
  try {
    const text = document.getElementById('localSmsImportText').value;
    const result = await api('/api/sms/local/import', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({text})});
    await loadLocalSmsPool(0);
    localSmsMessage(`新增 ${result.added}，重复 ${result.duplicates}，无效 ${result.errors.length}` + result.errors.map(item => `\n第 ${item.line} 行：${item.reason}`).join(''), result.errors.length ? 'info' : 'success');
    const input = document.getElementById('localSmsImportText');
    if (!result.errors.length && input.value === text) input.value = '';
  } catch (error) { localSmsMessage(error.message, 'error'); }
  finally { LOCAL_SMS_BUSY = false; button.disabled = false; syncLocalSmsActions(); }
}
async function loadLocalSmsPool(page = 0) {
  const root = document.getElementById('localSmsPoolRows');
  if (!root) return;
  const seq = ++LOCAL_SMS_SEQUENCE;
  const status = document.getElementById('localSmsStatus').value;
  LOCAL_SMS_LOADING = true; LOCAL_SMS_SELECTED.clear(); syncLocalSmsActions();
  root.setAttribute('aria-busy', 'true');
  localSmsMessage('');
  try {
    const result = await api(`/api/sms/local/pool?status=${encodeURIComponent(status)}&limit=100&offset=${page*100}`);
    if (seq !== LOCAL_SMS_SEQUENCE || !root.isConnected) return;
    if (page > 0 && !result.items.length) return await loadLocalSmsPool(Math.max(0, Math.ceil(result.total/100)-1));
    LOCAL_SMS_PAGE = page; LOCAL_SMS_ITEMS = result.items; LOCAL_SMS_COUNTS = result.counts; LOCAL_SMS_TOTAL = result.total;
    Object.entries({...result.counts, all:Object.values(result.counts).reduce((a,b) => a+b,0)}).forEach(([key,count]) => { document.getElementById(`localSmsCount-${key}`).textContent = count; });
    document.getElementById('localSmsSummary').textContent = `共 ${result.total} 条 · 第 ${page+1} / ${Math.max(1,Math.ceil(result.total/100))} 页`;
    const labels = {unused:'未使用', used:'已使用', error:'异常'};
    root.innerHTML = '<table><thead><tr><th class="check-cell"><input id="localSmsSelectAll" type="checkbox" aria-label="全选当前页" onchange="selectAllLocalSmsNumbers(this.checked)"></th><th>号码 / 国家码</th><th>状态</th><th>失败原因</th><th>分配时间</th></tr></thead><tbody>'
      + result.items.map(item => `<tr><td class="check-cell"><input type="checkbox" data-local-sms-select aria-label="选择号码 ${esc(item.phone)}" onchange="selectLocalSmsNumber(${item.id},this.checked)"></td><td class="phone-cell">+${esc(item.phone)}</td><td><span class="status-badge status-${esc(item.status)}">${esc(labels[item.status] || item.status)}</span></td><td class="reason-cell">${esc(item.failure_reason || '—')}</td><td class="time-cell">${esc((item.used_at || '').replace('T',' ') || '—')}</td></tr>`).join('')
      + '</tbody></table>' + (!result.items.length ? '<div class="empty-state"><span>◎</span><strong>暂无符合条件的号码</strong><p>可以导入号码列表，或切换状态筛选。</p></div>' : '');
  } catch (error) {
    if (seq === LOCAL_SMS_SEQUENCE) { LOCAL_SMS_ITEMS = []; LOCAL_SMS_TOTAL = 0; root.innerHTML = '<div class="empty-state">加载失败，请刷新重试。</div>'; localSmsMessage(error.message, 'error'); }
  } finally {
    if (seq === LOCAL_SMS_SEQUENCE) { LOCAL_SMS_LOADING = false; root.setAttribute('aria-busy','false'); syncLocalSmsActions(); }
  }
}
async function exportLocalSmsPool(button) {
  if (LOCAL_SMS_BUSY || LOCAL_SMS_LOADING || !LOCAL_SMS_TOTAL) return;
  const status = document.getElementById('localSmsStatus').value;
  LOCAL_SMS_BUSY = true; button.disabled = true; syncLocalSmsActions();
  try {
    const url = '/api/sms/local/export?status=' + encodeURIComponent(status);
    // HEAD 只检查鉴权和参数，数据交给浏览器原生下载，不转成整份 Blob。
    const response = await fetch(url, {method:'HEAD', credentials:'same-origin'});
    if (!response.ok) throw new Error(`无法开始导出：HTTP ${response.status}，请检查登录状态后重试`);
    const link = document.createElement('a'); link.href = url; link.download = `sms-pool-${status || 'all'}.txt`;
    document.body.appendChild(link); link.click(); link.remove();
    localSmsMessage('已开始下载当前筛选的全部号码（含接码链接），请在浏览器下载列表查看结果。','success');
  } catch (error) { localSmsMessage(error.message,'error'); }
  finally { LOCAL_SMS_BUSY = false; button.disabled = false; syncLocalSmsActions(); }
}
async function deleteLocalSmsNumbers(button) {
  if (LOCAL_SMS_BUSY || LOCAL_SMS_LOADING || !LOCAL_SMS_SELECTED.size) return;
  const ids = [...LOCAL_SMS_SELECTED];
  if (!confirm(`确定永久删除选中的 ${ids.length} 个号码？\n删除后不可恢复，请先停止正在接码的任务，必要时先导出备份。`)) return;
  await mutateLocalSmsPool('/api/sms/local/delete', {ids, confirm:true}, button);
}
async function clearLocalSmsPool(button) {
  if (LOCAL_SMS_BUSY || LOCAL_SMS_LOADING) return;
  if (prompt('将永久清空整个号池（包括其它筛选状态），不可恢复。\n请先停止接码任务并按需导出备份。输入“清空号池”确认：') !== '清空号池') return;
  await mutateLocalSmsPool('/api/sms/local/clear', {confirm:'清空号池'}, button);
}
async function mutateLocalSmsPool(url, data, button) {
  LOCAL_SMS_BUSY = true; button.disabled = true; syncLocalSmsActions();
  try {
    const result = await api(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
    await loadLocalSmsPool(0);
    localSmsMessage(`已永久删除 ${result.deleted} 个号码。`, 'success');
  } catch (error) { localSmsMessage(error.message,'error'); }
  finally { LOCAL_SMS_BUSY = false; button.disabled = false; syncLocalSmsActions(); }
}
