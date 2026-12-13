const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
for(const file of ['webui/templates/index.html','webui/templates/index_legacy.html']) {
  const html=fs.readFileSync(file,'utf8');
  const context=vm.createContext({fmt:v=>v==null?'':String(v),_promoSummaries:()=>[]});
  const esc=html.match(/^function esc\([^\n]+$/m)[0];
  vm.runInContext(esc,context);
  const start=html.indexOf('function _planCell('), end=html.indexOf('\nfunction _planAction(',start);
  vm.runInContext(html.slice(start,end),context);
  const bad='\"><img src=x onerror=alert(1)>';
  for(const [route,field] of [['proxy','plan_check_proxy_used'],['direct_fallback','plan_check_proxy_fallback_reason']]) {
    context.row={plan_type:'free',plan_check_network_route:route,[field]:bad};
    const result=vm.runInContext('_planCell(row)',context);
    assert.ok(!result.includes('<img'),file+' unescaped route metadata in title');
    assert.ok(result.includes('&quot;&gt;&lt;img'),file+' metadata must be escaped as attribute text');
  }
  const elements=new Map();
  context.URL=URL;context.window={location:{href:'https://console.example/'}};
  context.$=key=>{if(!elements.has(key))elements.set(key,{classList:{remove(){}}});return elements.get(key);};
  context.showToast=()=>{};context.updateModalScrollLock=()=>{};
  const qrStart=html.indexOf('function openQrModal('),qrEnd=html.indexOf('\nfunction closeQrModal(',qrStart);
  vm.runInContext(html.slice(qrStart,qrEnd),context);
  for(const value of ['javascript:alert(1)','data:text/html,test','file:///tmp/test']){
    context.value=value;vm.runInContext('openQrModal(value)',context);
    assert.equal(elements.size,0,file+' blocked QR URL must not enter DOM');
  }
  context.value='https://images.example/qr.png';vm.runInContext('openQrModal(value)',context);
  assert.equal(elements.get('#qrOpenLink').href,context.value);
  console.log(file+': plan tooltip route/proxy metadata attribute escaping PASS');
}
