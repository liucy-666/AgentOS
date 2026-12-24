"use strict";
// No package installation required. Load the generated records as JSON.
const fs=require("node:fs");
const path=require("node:path");
const assert=require("node:assert/strict");
const Trace=require("../console/runtime.js");
const data=fs.readFileSync(path.join(__dirname,"../console/demo.js"),"utf8");
const demos=JSON.parse(data.slice(data.indexOf("["),data.lastIndexOf("]")+1));
assert.equal(demos.length,9);
const views=demos.map(({events})=>{
    const text=events.map(e=>JSON.stringify(e)).join("\r\n");
    const offline=new Trace.Stream(), live=new Trace.Stream();
    offline.append(text,true);
    for (let i=0;i<text.length;i+=79) live.append(text.slice(i,i+79));
    assert.equal(live.rows.length,events.length-1);
    live.append("\n");
    assert.deepEqual(live.rows,offline.rows);
    live.append(text+"\n");
    assert.deepEqual(live.rows,offline.rows);
    assert.throws(()=>live.push({...events[2],id:"conflict"}), /冲突/);
    const state=Trace.replay(live.rows);
    assert(state.done && !state.busy && !state.reserved);
    const graph=Trace.graph(state);
    assert.equal(graph.columns.flat().length,state.all.length);
    for (const row of live.rows) assert(!("result" in row || "args" in row || "value" in row));
    return state;
});
const [single,blocked,dual,repair,off,on]=views;
assert.deepEqual(views.slice(6).map(v=>v.inference.matches),[1,3,4]);
for (const v of views.slice(6)) {
    assert.equal(v.success,7);
    assert.equal(v.inference.routed,7);
    assert.equal(v.inference.prompt,0);
}
const inf=new Trace.Stream();
inf.push({event:"spawn",id:"x",seq:1});
inf.push({event:"dispatch",id:"x",seq:2,inference:{backend:0,active:1,limit:2,slots:2,
    kv_estimate:128,kv_reserved:128,kv_capacity:512,prefix_bytes:12,affinity:true,routing:"on",url:"secret",hash:"secret"}});
inf.push({event:"model_usage",id:"x",seq:3,cached_tokens:8,prompt_tokens:10,api_key:"secret"});
inf.push({event:"model_usage",id:"x",seq:4,cached_tokens:0,prompt_tokens:30});
inf.push({event:"model_usage",id:"x",seq:5,cached_tokens:31,prompt_tokens:30});
inf.push({event:"model_usage",id:"x",seq:6,prompt_tokens:60});
assert.deepEqual(Trace.replay(inf.rows).inference,{routed:1,matches:1,cached:8,prompt:40});
assert.equal(Trace.replay(inf.rows,1).inference.prompt,0);
assert(!JSON.stringify(inf.rows).includes("secret"));
for (const v of [off,on]) {
    assert.equal(v.success,7);
    assert.equal(v.dispatches,8);
    assert.equal(v.handoffs.length,1);
    assert(Number.isFinite(v.tasks.get("lead").replyMs));
    assert.equal(v.handoffs[0].grant.id,"fetch");
    assert.equal(v.handoffs[0].waiter,"lead");
}
assert.deepEqual([off.handoffs[0].gap,on.handoffs[0].gap],[3,0]);
const pick=on.handoffs[0].grant;
assert.deepEqual(pick.inheritance_path,["lead","reviewer","check","fetch"]);
assert.equal(pick.without_inheritance,"batch-1");
assert.deepEqual([pick.base_priority,pick.effective_priority],[-10,10]);
assert.equal(off.handoffs[0].grant.effective_priority,-10);
assert.equal(on.tasks.get("fetch").priority,-10);
const partial=new Trace.Stream();
for (const e of demos[5].events) if (e.seq<pick.seq) partial.push(e);
assert.equal(Trace.replay(partial.rows).handoffs[0].grant,undefined);
assert(!JSON.stringify(partial.rows).includes("approved"));
assert.deepEqual([single.success,single.dispatches,single.sent,single.received],[4,5,3,3]);
assert.deepEqual(single.decisions[0].path,["reviewer","check","fetch"]);
assert.deepEqual(single.tasks.get("lead").runs.map(x=>x.attempt),[1,1]);
assert.deepEqual(Trace.graph(single).columns.map(c=>c[0].id),["fetch","check","reviewer","lead"]);
assert.deepEqual([blocked.failed,blocked.success,blocked.decisions.length],[2,2,0]);
assert.deepEqual([dual.success,dual.dispatches,dual.decisions.length],[4,4,0]);
assert.equal(repair.success,9);
assert.equal(repair.tasks.get("audit").attempt,2);
assert.equal(repair.retries,1);
const s=new Trace.Stream();
s.push({seq:1,event:"run",workflow_id:"abc"});
s.push({seq:2,event:"spawn",id:"a",elapsed_ms:8,workflow_id:"abc",args:{api_key:"secret"}});
s.push({seq:3,event:"state",id:"a",elapsed_ms:11,state:"RUNNING",result:"secret"});
s.push({seq:4,event:"recovered",segment:1,elapsed_ms:2,workflow_id:"abc"});
assert.equal(s.rows.at(-1).time,13);
assert(!JSON.stringify(s.rows).includes("secret"));
assert.throws(()=>s.push({seq:6,event:"complete"}),/不连续/);
assert.throws(()=>s.push({seq:5,workflow_id:"other",event:"complete"}),/其他工作流/);
assert.throws(()=>new Trace.Stream().append("not json",true),/解析/);
const old=new Trace.Stream();
old.append('{"event":"run","seq":1}\n{"event":"spawn","id":"test","seq":2}\n'+
    '{"event":"state","seq":3,"id":"test","state":"SUCCEEDED"}\n{"event":"complete","seq":4}',true);
assert.equal(Trace.replay(old.rows).success,1);
console.log("PASS console: nine C traces, KV telemetry, priority comparison, split lines, resume, redaction, legacy format and replay");
