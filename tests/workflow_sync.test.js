const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createWorkflowDispatcher} = require('../workflow_sync.js');
const workflowUrl = 'https://api.github.com/repos/mhjang-qa/run_all_notion/actions/workflows/run_all_notion.yml';
const token = 'test-one-time-token';
const created = '2026-12-08T03:00:00Z';
const own = {id:101, event:'workflow_dispatch', head_branch:'main', created_at:created};
function make(sequence, extra={}) {
  const events=[], requests=[]; let accepted=0;
  const dispatcher=createWorkflowDispatcher({workflowUrl, now:()=>Date.parse(created), sleep:async()=>{}, maxAttempts:6,
    onAccepted:()=>accepted++, onStatus:e=>events.push(e), fetcher:async(url, options)=>{
      requests.push({url,options});
      assert.equal(new URL(url).origin,'https://api.github.com');
      assert.equal(options.headers.Authorization,'Bearer '+token);
      assert.equal(options.redirect,'error');assert.equal(options.credentials,'omit');
      const next=sequence.shift();assert.ok(next,'unexpected request '+url);
      if(next instanceof Error)throw next;
      return {ok:!next.http,status:next.http||200,json:async()=>next};
    },...extra});
  return {dispatcher,events,requests,accepted:()=>accepted};
}
test('tracks its new run through queue to success, excluding previous and scheduled runs',async()=>{
 const m=make([{workflow_runs:[{...own,id:100}]},{},
  {workflow_runs:[{...own,id:100},{...own,id:999,event:'schedule'}]},
  {workflow_runs:[{...own,id:100},own]}, {status:'queued'}, {status:'in_progress'}, {status:'completed',conclusion:'success'}]);
 const result=await m.dispatcher.dispatch(token);
 assert.equal(result.state,'success');assert.ok(result.runUrl.endsWith('/101'));
 assert.equal(m.accepted(),1);assert.ok(m.events.some(e=>e.phase==='running'));
 assert.equal(m.requests.filter(r=>r.options.method==='POST').length,1);
 assert.equal(m.requests.filter(r=>r.url.includes('/runs/100')).length,0);
 assert.ok(!JSON.stringify(m.events).includes(token));
});
test('accepted request followed by failing job is an immediate failure, not success or indefinite wait',async()=>{
 const m=make([{workflow_runs:[]},{},{workflow_runs:[own]},
  {status:'completed',conclusion:'failure'},{jobs:[{steps:[{name:'Run unified sync',conclusion:'failure'}]}]}]);
 const result=await m.dispatcher.dispatch(token);
 assert.equal(m.accepted(),1);assert.equal(result.state,'failure');
 assert.equal(m.events.at(-1).phase,'error');assert.match(m.events.at(-1).message,/Run unified sync/);
});
test('cancelled jobs do not start publication polling',async()=>{
 const m=make([{workflow_runs:[]},{},{workflow_runs:[own]},{status:'completed',conclusion:'cancelled'},{jobs:[]}]);
 assert.equal((await m.dispatcher.dispatch(token)).state,'failure');assert.match(m.events.at(-1).message,/취소/);
});
test('invalid token is rejected before a duplicate workflow can be dispatched',async()=>{
 const m=make([{http:401}]);await assert.rejects(m.dispatcher.dispatch(token),/토큰/);
 assert.equal(m.accepted(),0);assert.equal(m.requests.length,1);
});
test('network errors cannot reflect credentials into the UI',async()=>{
 const m=make([new Error('request headers: Bearer '+token)]);
 try {await m.dispatcher.dispatch(token);assert.fail('must reject');}
 catch(e){assert.ok(!e.message.includes(token));assert.match(e.message,/GitHub/);}
});
test('run lookup timeout ends visibly and never redispatches',async()=>{
 const m=make([{workflow_runs:[]},{},{workflow_runs:[]},{workflow_runs:[]}],{maxAttempts:2});
 assert.equal((await m.dispatcher.dispatch(token)).state,'timeout');assert.equal(m.events.at(-1).phase,'error');
 assert.equal(m.requests.filter(r=>r.options.method==='POST').length,1);
});
