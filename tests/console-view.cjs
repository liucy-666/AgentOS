// Unit-test the presentation logic against in-memory elements, without a
// browser, network, user data or assumptions about font and pixel metrics.
"use strict";
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const assert=require("node:assert/strict");
const {createHash}=require("node:crypto");
const root=path.join(__dirname,"..");
const read=name=>fs.readFileSync(path.join(root,name),"utf8").replace(/\r\n/g,"\n");
const index=read("console/index.html");
const ids=new Map();
for (const [,id] of index.matchAll(/\bid="([^"]+)"/g)) {
    ids.set(id,{
        clientWidth:880,children:[],options:[],value:"",innerHTML:"",
        setAttribute(){},add(v){this.options.push(v);},
        closest(){return {};},querySelector(q){return q==="button"?{}:null;}
    });
}
const el=id=>{assert(ids.has(id),"missing element "+id);return ids.get(id);};
const context=vm.createContext({
    document:{getElementById:el,querySelectorAll(){return [];},addEventListener(){}},
    window:{addEventListener(){}},
    Option:function(title,value){this.value=value;this.text=title;},clearInterval(){}
});
const html=read("build/RelayOS-Console.html");
assert(!/<script [^>]*src=|<link [^>]*stylesheet/.test(html));
const files=["runtime.js","demo.js","app.js"];
const scripts=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)];
assert.equal(scripts.length,files.length);
for (let i=0;i<files.length;i++) {
    const source=read("console/"+files[i]);
    assert.equal(scripts[i][1],source);
    const hash=createHash("sha256").update(source).digest("base64");
    assert(html.includes("'sha256-"+hash+"'"));
    vm.runInContext(source,context,{filename:files[i]});
}
assert(!el("comparison").hidden);
assert.match(el("title").textContent,/多前缀/);
assert.match(el("compareTitle").textContent,/KV/);
assert.match(el("metrics").innerHTML,/未上报/);
assert.equal((el("schedules").innerHTML.match(/class="grant packet/g)||[]).length,21);
assert.equal((el("schedules").innerHTML.match(/packet target/g)||[]).length,8);
const packets=[...el("schedules").innerHTML.matchAll(/data-sample="(\d+)"[\s\S]*?data-jump="(\d+)"/g)];
assert.equal(packets.length,3);
for (const [,sample,jump] of packets) {
    const button={dataset:{jump},closest(){return {dataset:{sample}};}};
    el("schedules").onclick({target:{closest(){return button;}}});
    assert.match(el("detail").innerHTML,/C2/);
    assert.match(el("decision").innerHTML,/KV 预留/);
    assert.match(el("decision").innerHTML,sample==="8"?/相同前缀改变了路由/:/按负载选择后端/);
    assert(!/undefined|NaN/.test(el("decision").innerHTML));
}
el("demo").onchange({target:{value:"5"}});
assert.match(el("title").textContent,/开启继承/);
assert.match(el("schedules").innerHTML,/取数前插入 <b>3<\/b>/);
assert.match(el("schedules").innerHTML,/取数前插入 <b>0<\/b>/);
assert.equal((el("schedules").innerHTML.match(/class="grant /g)||[]).length,16);
assert(!el("schedules").innerHTML.includes("NaN"));
const lanes=[...el("schedules").innerHTML.matchAll(/data-sample="(\d+)"[\s\S]*?class="grant target" data-jump="(\d+)"/g)];
assert.equal(lanes.length,2);
for (const [,sample,jump] of lanes) {
    const button={dataset:{jump},closest(){return {dataset:{sample}};}};
    el("schedules").onclick({target:{closest(){return button;}}});
    assert.equal(el("demo").value,sample);
    assert.equal(Number(el("position").value)+1,Number(jump));
    assert.match(el("detail").innerHTML,/fetch/);
    assert.match(el("decision").innerHTML,sample===lanes[0][1]?/3 次调度/:/从 -10 提升到 10/);
    assert(!el("decision").innerHTML.includes("approved"));
}
el("demo").onchange({target:{value:"0"}});
assert(el("comparison").hidden);
el("focus").onclick();
assert.match(el("decision").innerHTML,/沿依赖链让位/);
console.log("PASS offline bundle integrity, KV routing, comparison jumps, decision text and scenario switching");
