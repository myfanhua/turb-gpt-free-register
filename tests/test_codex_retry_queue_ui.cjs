// Execute the real new/legacy bulk-submission code with fake network and timers.
const fs = require('fs'), vm = require('vm'), assert = require('assert');
(async () => {
  for (const template of ['index.html', 'index_legacy.html']) {
    const source = fs.readFileSync(`webui/templates/${template}`, 'utf8');
    const start = source.indexOf('let codexBulkSubmitting = false;');
    const functionStart = source.indexOf('async function retrySelectedCodex()', start);
    const end = source.indexOf('\n}', functionStart) + 2;
    const intervals = new Map(), deadlines = new Map();
    let sequence = 0, calls = 0, complete, fail, lastInterval;
    const context = vm.createContext({
      ACCOUNT_SELECTED: new Set([1]), ACCOUNTS: [{id:1}], getCodexBulkWorkers: () => 4,
      $: () => ({value:4, disabled:false}), confirm: () => true, showToast() {}, loadAccounts() {},
      openRetryLog() {}, updateAccountSelectionUi() {},
      api: () => { calls++; return new Promise((resolve, reject) => { complete = resolve; fail = reject; }); },
      setInterval: callback => { lastInterval = ++sequence; intervals.set(lastInterval, callback); return lastInterval; },
      clearInterval: id => intervals.delete(id),
      setTimeout: callback => { const id = ++sequence; deadlines.set(id, callback); return id; },
      clearTimeout: id => deadlines.delete(id),
    });
    vm.runInContext(source.slice(start, end), context);
    const reply = {started_count:1, started:[{email:'review@example.test'}]};
    const first = context.retrySelectedCodex();
    await context.retrySelectedCodex();
    assert.equal(calls, 1, `${template}: duplicate in-flight submission`);
    complete(reply); await first;
    const firstInterval = lastInterval;
    const second = context.retrySelectedCodex(); complete(reply); await second;
    assert.equal(intervals.size, 1, `${template}: polling intervals accumulated`);
    assert.equal(deadlines.size, 1);
    assert(!intervals.has(firstInterval));
    const third = context.retrySelectedCodex(); fail(new Error('offline')); await third;
    assert.equal(vm.runInContext('codexBulkSubmitting', context), false);
    assert.equal(intervals.size, 1);
    const fourth = context.retrySelectedCodex(); complete(reply); await fourth;
    assert.equal(calls, 4);
    [...deadlines.values()][0]();
    assert.equal(intervals.size, 0);
    console.log(`${template}: duplicate submit blocked; one poller; failure recovery; timeout cleanup PASS`);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
