const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const element = id => {
  if (!elements.has(id)) elements.set(id, {value:'', textContent:'', innerHTML:'', isConnected:true, dataset:{}, setAttribute() {}});
  return elements.get(id);
};
const rowCheckbox = {disabled:false};
const allCheckbox = element('localSmsSelectAll');
const requests = [];
let pendingResponse;
const sandbox = vm.createContext({
  document:{body:{appendChild() {}}, getElementById:element, querySelectorAll:selector => selector.includes('#localSmsSelectAll') ? [rowCheckbox,allCheckbox] : [rowCheckbox], createElement:() => ({click() { sandbox.download = {href:this.href, filename:this.download}; }, remove() {}})},
  confirm:() => true, prompt:() => '清空号池',

});
const page = fs.readFileSync('webui/templates/sms_local_pool.html', 'utf8');
const code = page.match(/<script>([\s\S]*?)<\/script>/)[1].replace('{% include "sms_local_pool.js" %}', fs.readFileSync('webui/templates/sms_local_pool.js', 'utf8'));
sandbox.fetch = async (url, options) => {
  sandbox.fetchOptions = options;
  return {ok:true, json:async () => ({ok:true, counts:{unused:0,used:0,error:0}, total:0, items:[]})};
};
vm.runInContext(code, sandbox);
// 独立页自己的 API/转义助手执行后，注入后续交互所需的假接口。
sandbox.api = async (url, options) => {
  requests.push({url, options});
  if (pendingResponse) return pendingResponse;
  if (url.includes('/delete') || url.includes('/clear')) return {ok:true, deleted:1};
  if (options) return {added:1, duplicates:1, errors:[]};
  return {counts:{unused:1,used:2,error:1},total:4,items:[
    {id:1,phone:'8615000000001',status:'error',failure_reason:'<script>bad</script>',used_at:'2026-12-14'}]};
};
const run = code => vm.runInContext(code, sandbox);
(async () => {
  await new Promise(resolve => setImmediate(resolve));
  assert.match(element('localSmsPoolManager').innerHTML, /localSmsImportText/);
  assert.equal(sandbox.fetchOptions.credentials, 'same-origin');
  assert.match(run('renderLocalSmsPoolTools()'), /未使用/);
  assert.match(run('renderLocalSmsPoolTools()'), /已使用/);
  assert.match(run('renderLocalSmsPoolTools()'), /异常/);
  await run('loadLocalSmsPool(0)');
  assert.match(element('localSmsPoolRows').innerHTML, /&lt;script&gt;/);
  assert.doesNotMatch(element('localSmsPoolRows').innerHTML, /<script>/);
  assert.equal(element('localSmsNext').disabled, true);
  element('localSmsStatus').value = 'error';
  await run('loadLocalSmsPool(0)');
  assert.match(requests.at(-1).url, /status=error&limit=100&offset=0/);
  element('localSmsImportText').value = '15000000001|https://example.com/sms';
  sandbox.button = {disabled:false};
  await run('importLocalSmsNumbers(button)');
  const submitted = requests.find(r => r.options);
  assert.equal(submitted.options.headers['Content-Type'], 'application/json');
  assert.equal(JSON.parse(submitted.options.body).text, '15000000001|https://example.com/sms');
  assert.equal(element('localSmsImportText').value, '');
  assert.equal(sandbox.button.disabled, false);
  assert.match(element('localSmsMessage').textContent, /新增 1，重复 1/);
  await run('readLocalSmsFile({files:[{size:2097153}]})');
  assert.match(element('localSmsMessage').textContent, /2MB/);
  sandbox.file = {files:[{size:3,text:async () => 'abc'}]};
  await run('readLocalSmsFile(file)');
  assert.equal(element('localSmsImportText').value, 'abc');
  // 选择仅限当前页，取消确认不能发出删除请求。
  run('selectLocalSmsNumber(1,true)');
  assert.equal(element('localSmsDelete').disabled, false);
  const n = requests.length;
  sandbox.confirm = () => false;
  await run('deleteLocalSmsNumbers(button)');
  assert.equal(requests.length,n);
  sandbox.confirm = () => true;
  await run('deleteLocalSmsNumbers(button)');
  const deleted = requests.find(r => r.url.endsWith('/delete'));
  assert.deepEqual(JSON.parse(deleted.options.body), {ids:[1],confirm:true});
  assert.equal(element('localSmsDelete').disabled, true);
  const afterDelete = requests.length;
  sandbox.prompt = () => 'no';
  await run('clearLocalSmsPool(button)');
  assert.equal(requests.length,afterDelete);
  sandbox.prompt = () => '清空号池';
  await run('clearLocalSmsPool(button)');
  assert.equal(JSON.parse(requests.find(r => r.url.endsWith('/clear')).options.body).confirm, '清空号池');
  let releaseHead;
  sandbox.fetch = (url,options) => {
    sandbox.exportUrl = url; sandbox.exportOptions = options;
    return new Promise(resolve => { releaseHead = resolve; });
  };
  const exporting = run('exportLocalSmsPool(button)');
  assert.equal(rowCheckbox.disabled,true);
  assert.equal(allCheckbox.disabled,true);
  releaseHead({ok:true, blob:() => { throw new Error('must not buffer export'); }});
  await exporting;
  assert.equal(rowCheckbox.disabled,false);
  assert.equal(allCheckbox.disabled,false);
  assert.match(sandbox.exportUrl, /export\?status=error/);
  assert.equal(sandbox.exportOptions.method,'HEAD');
  assert.equal(sandbox.download.filename,'sms-pool-error.txt');
  assert.match(sandbox.download.href,/^\/api\/sms\/local\/export\?status=error$/);
  run('selectAllLocalSmsNumbers(true)');
  assert.equal(run('LOCAL_SMS_SELECTED.size'),1);
  await run('loadLocalSmsPool(0)');
  assert.equal(run('LOCAL_SMS_SELECTED.size'),0);
  sandbox.fetch = async () => ({ok:false, status:403});
  await run('exportLocalSmsPool(button)');
  assert.match(element('localSmsMessage').textContent,/HTTP 403/);
  assert.equal(sandbox.button.disabled,false);
  let completeImport;
  pendingResponse = new Promise(resolve => { completeImport = resolve; });
  element('localSmsImportText').value = 'list A';
  const importing = run('importLocalSmsNumbers(button)');
  element('localSmsImportText').value = 'list B not submitted';
  completeImport({added:1,duplicates:0,errors:[],counts:{unused:1,used:0,error:0},total:1,items:[]});
  await importing;
  assert.equal(element('localSmsImportText').value,'list B not submitted');
  pendingResponse = undefined;
  element('localSmsImportText').value = 'abc';
  pendingResponse = Promise.reject(new Error('导入失败'));
  await run('importLocalSmsNumbers(button)');
  assert.equal(sandbox.button.disabled, false);
  assert.equal(element('localSmsImportText').value, 'abc');
  assert.match(element('localSmsMessage').textContent, /导入失败/);
  console.log('local SMS pool UI checks passed');
})().catch(error => {console.error(error);process.exitCode=1;});
