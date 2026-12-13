// Execute the real export page with DOM, timers, cancellation and response fixtures.
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync('webui/templates/account_export.html','utf8');
for(const home of ['index.html','index_legacy.html']) {
  const html=fs.readFileSync('webui/templates/'+home,'utf8');
  assert(html.includes('href="/exports"'));assert(!html.includes('exportAccountsFromSubJson'));
}
function harness() {
  const elements=new Map(),blobs=[],downloads=[],revoked=[],timers=new Map(),requests=[];
  let timerId=0,alerts=0,mode='',unlock;
  let reply={lines:['user@example.test----pw----TOTP----https://mail.example/code'],missing:[],invalid:[],incomplete:[]};
  const element=id=>{
    if(!elements.has(id)) elements.set(id,{hidden:true,disabled:false,open:false,dataset:{},attributes:{},
      get textContent(){return this.text||'';},set textContent(value){this.text=String(value);},
      setAttribute(name,value){this.attributes[name]=value;}});
    return elements.get(id);
  };
  function wait(signal) {
    return new Promise((resolve,reject)=>{
      const abort=()=>{unlock=null;reject(new DOMException('Aborted','AbortError'));};
      unlock=()=>{signal.removeEventListener('abort',abort);resolve();};
      signal.addEventListener('abort',abort,{once:true});
    });
  }
  const context=vm.createContext({Blob,JSON,AbortController,
    fetch:async(url,options)=>{
      assert.equal(url,'/api/accounts/sub-json-export');
      const body=JSON.parse(options.body);requests.push({options,body});
      assert(body.accounts.every(row=>Object.keys(row).join()==='credentials' && Object.keys(row.credentials).join()==='email'));
      assert(!options.body.includes('TOKEN_MUST_NOT_UPLOAD'));
      if(mode==='fetch') await wait(options.signal);
      return {ok:mode!=='http',status:mode==='http'?500:200,json:async()=>{
        if(mode==='body') await wait(options.signal);
        if(mode==='json') throw new SyntaxError('truncated JSON');
        return mode==='http'?{error:'offline'}:{ok:true,...reply};
      }};
    },
    URL:{createObjectURL(blob){blobs.push(blob);return 'blob:'+blobs.length;},revokeObjectURL(url){revoked.push(url);}},
    document:{getElementById:element,createElement(){return {click(){downloads.push(this.download);},remove(){}};},body:{appendChild(){}}},
    alert(){alerts++;throw new Error('blocking alert must not be used');},
    setTimeout(fn,ms){const id=++timerId;timers.set(id,{fn,ms});return id;},clearTimeout(id){timers.delete(id);},
  });
  vm.runInContext(source.match(/<script>([\s\S]*?)<\/script>/)[1],context);
  const payload={accounts:[{name:'unused',credentials:{email:'user@example.test',access_token:'TOKEN_MUST_NOT_UPLOAD'.repeat(400)},extra:{private:'unused'}}],proxies:[{password:'TOKEN_MUST_NOT_UPLOAD'}]};
  const text='\ufeff'+JSON.stringify(payload);
  const input={files:[{name:'sub2api-account.json',size:Buffer.byteLength(text),text:async()=>text}],disabled:false,value:'chosen'};
  return {context,input,element,blobs,downloads,revoked,requests,timers,payload,
    get alerts(){return alerts;},setReply(value){reply=value;},setMode(value){mode=value;},
    finish(){mode='';unlock();},
    fireTimers(ms){for(const [id,timer] of [...timers])if(timer.ms===ms){timers.delete(id);timer.fn();}}};
}
const flush=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
  const h=harness();await h.context.exportAccountsFromSubJson(h.input);
  assert.equal(h.requests.length,1);assert.deepEqual(h.requests[0].body,{accounts:[{credentials:{email:'user@example.test'}}]});
  assert(JSON.stringify(h.requests[0].body).length < JSON.stringify(h.payload).length*.05);
  assert.equal(h.downloads[0],'sub2api-account-accounts.txt');
  assert.equal(Buffer.from(await h.blobs[0].arrayBuffer()).toString('utf8'),'\ufeffuser@example.test----pw----TOTP----https://mail.example/code\n');
  assert.equal(h.element('matchedCount').textContent,'1');assert.equal(h.element('exportResults').hidden,false);
  assert.equal(h.element('exportStatus').dataset.state,'success');assert.equal(h.element('downloadExportButton').disabled,false);
  assert(![...h.timers.values()].some(timer=>timer.ms===30000),'request timeout was not cleared');
  h.context.downloadExport();h.fireTimers(800);assert.equal(h.downloads.length,2);assert.equal(h.revoked.length,2);
  const missing=Array.from({length:125},(_,i)=>`missing-${i}@example.test`);missing.push('<img onerror=bad>@example.test');
  h.setReply({lines:[],missing,invalid:[2],incomplete:[]});await h.context.exportAccountsFromSubJson(h.input);
  assert.equal(h.downloads.length,2);assert.equal(h.alerts,0);assert.equal(h.element('missingCount').textContent,'126');
  assert.equal(h.element('missingDetails').open,true);assert.equal(h.element('missingList').textContent,missing.join('\n'));
  assert.equal(h.element('exportStatus').dataset.state,'warning');assert.equal(h.element('downloadExportButton').disabled,true);
  h.context.downloadExport();assert.equal(h.downloads.length,2,'stale credentials could still be downloaded');
  h.setReply({lines:['user@example.test----pw----TOTP'],missing:[],invalid:[3],incomplete:[{email:'user@example.test',fields:['接码 URL']}]});
  await h.context.exportAccountsFromSubJson(h.input);
  assert.equal(h.element('incompleteCount').textContent,'1');assert.equal(h.element('incompleteDetails').hidden,false);
  assert.equal(h.element('invalidDetails').hidden,false);assert.equal(h.element('missingDetails').hidden,true);
  assert.equal(h.element('exportStatus').dataset.state,'warning');assert.equal(h.alerts,0);
  for(const text of ['{bad JSON','null','{"accounts":[]}',JSON.stringify({accounts:Array(5001).fill({})})]) {
    h.input.files[0].text=async()=>text;await h.context.exportAccountsFromSubJson(h.input);
    assert.equal(h.requests.length,3);assert.equal(h.input.disabled,false);assert.equal(h.input.value,'');
    assert.equal(h.element('exportResults').hidden,true);assert.equal(h.element('exportStatus').dataset.state,'error');
  }
  h.input.files[0].size=10*1024*1024+1;await h.context.exportAccountsFromSubJson(h.input);assert.equal(h.requests.length,3);
  assert.equal(h.element('downloadExportButton').disabled,true);
  const busy=harness();busy.setMode('fetch');const first=busy.context.exportAccountsFromSubJson(busy.input);
  await flush();await busy.context.exportAccountsFromSubJson(busy.input);
  assert.equal(busy.requests.length,1);assert.equal(busy.element('chooseJsonButton').disabled,true);
  busy.finish();await first;assert.equal(busy.input.disabled,false);assert.equal(busy.element('chooseJsonButton').disabled,false);
  for(const mode of ['fetch','body']) {
    const timeout=harness();timeout.setMode(mode);const task=timeout.context.exportAccountsFromSubJson(timeout.input);
    await flush();timeout.fireTimers(30000);await task;
    assert.equal(timeout.element('exportStatus').dataset.state,'error');assert(timeout.element('exportStatus').textContent.includes('30 秒'));
    assert.equal(timeout.input.disabled,false);assert.equal(timeout.element('chooseJsonButton').disabled,false);
    assert.equal(timeout.element('uploadCard').attributes['aria-busy'],'false');assert.equal(timeout.downloads.length,0);
    assert.equal(timeout.timers.size,0);timeout.setMode('');await timeout.context.exportAccountsFromSubJson(timeout.input);
    assert.equal(timeout.downloads.length,1,'retry after timeout failed');
  }
  for(const mode of ['http','json','schema']) {
    const failed=harness();failed.setMode(mode);if(mode==='schema')failed.setReply({});
    await failed.context.exportAccountsFromSubJson(failed.input);
    assert.equal(failed.input.disabled,false);assert.equal(failed.element('exportResults').hidden,true);
    assert.equal(failed.element('exportStatus').dataset.state,'error');assert.equal(failed.downloads.length,0);
    assert.equal(failed.timers.size,0);
  }
  const invalid=harness();invalid.input.files[0].text=async()=>JSON.stringify({accounts:[null,{credentials:{email:12}},{credentials:{email:'user@example.test',refresh_token:'TOKEN_MUST_NOT_UPLOAD'}}]});
  await invalid.context.exportAccountsFromSubJson(invalid.input);
  assert.deepEqual(invalid.requests[0].body,{accounts:[{credentials:{email:null}},{credentials:{email:null}},{credentials:{email:'user@example.test'}}]});
  const counts=harness();
  counts.setReply({input_count:638,unique_count:623,
    lines:Array.from({length:623},(_,i)=>`u${i}@example.test----pw----totp`),missing:[],invalid:[],
    incomplete:Array.from({length:6},(_,i)=>({email:`u${i}@example.test`,fields:['2FA']})),
    duplicate_count:15,duplicates:Array.from({length:15},(_,i)=>({email:`u${i}@example.test`,index:624+i,first_index:1+i}))});
  await counts.context.exportAccountsFromSubJson(counts.input);
  assert.equal(counts.element('inputCount').textContent,'638');
  assert.equal(counts.element('matchedCount').textContent,'623');
  assert.equal(counts.element('duplicateCount').textContent,'15');
  assert.equal(counts.element('incompleteCount').textContent,'6');
  assert.equal(counts.element('duplicateDetails').hidden,false);
  assert(counts.element('duplicateList').textContent.includes('JSON 第 624 项重复，首次出现在第 1 项'));
  assert(counts.element('duplicateList').textContent.includes('JSON 第 638 项重复，首次出现在第 15 项'));
  assert(counts.element('resultHint').textContent.includes('原始 638 项 = 导出 623 个'));
  assert(counts.element('resultHint').textContent.includes('已包含在导出数量内'));
  assert(counts.element('exportStatus').textContent.includes('已合并 15 项重复邮箱'));
  assert.equal((await counts.blobs[0].text()).trim().split('\n').length,623);
  counts.setReply({lines:[],missing:['absent@example.test'],invalid:[],incomplete:[]});
  await counts.context.exportAccountsFromSubJson(counts.input);
  assert.equal(counts.element('duplicateDetails').hidden,true);
  assert.equal(counts.element('duplicateList').textContent,'');
  if(process.argv[2]) {
    const bytes=fs.readFileSync(process.argv[2]);const sample=JSON.parse(bytes.toString('utf8'));
    const actual=harness();actual.input.files[0].size=bytes.length;actual.input.files[0].text=async()=>bytes.toString('utf8');
    await actual.context.exportAccountsFromSubJson(actual.input);
    assert.equal(actual.requests.length,1);
    const body=actual.requests[0].body;
    assert.deepEqual(body.accounts.map(row=>row.credentials.email),sample.accounts.map(row=>row.credentials.email));
    const before=Buffer.byteLength(JSON.stringify(sample)),after=Buffer.byteLength(JSON.stringify(body));
    console.log(JSON.stringify({source_sha256:require('crypto').createHash('sha256').update(bytes).digest('hex'),
      accounts:body.accounts.length,before_bytes:before,after_bytes:after,reduction_percent:Number(((1-after/before)*100).toFixed(1))}));
  }
  console.log('PASS: email-only transfer, invalid-index preservation, fetch/body timeouts, retry recovery, strict JSON/schema errors, exact TXT, full inline details, no modal or stale download');
})().catch(error=>{console.error(error);process.exitCode=1;});
