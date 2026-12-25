"use strict";
(() => {
const $ = id => document.getElementById(id);
const esc = value => String(value??"").replace(/[&<>"']/g, ch=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[ch]);
const icons = {
    folder:"M3 19V5h7l2 3h9v11z M3 11h18",
    radio:"M5 4a11 11 0 0 0 0 16M19 4a11 11 0 0 1 0 16M8 8a6 6 0 0 0 0 8M16 8a6 6 0 0 1 0 8M14 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0",
    help:"M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M9 9a3 3 0 1 1 4 3c-1 .4-1 1-1 2M12 17h.1",
    locate:"M12 2v4M12 18v4M2 12h4M18 12h4M20 12a8 8 0 1 1-16 0 8 8 0 0 1 16 0M14 12a2 2 0 1 1-4 0 2 2 0 0 1 4 0",
    prev:"M6 5v14M18 5 8 12l10 7z",next:"M18 5v14M6 5l10 7-10 7z",
    close:"M6 6l12 12M6 18 18 6",play:"M7 4l12 8-12 8z",pause:"M8 5v14M16 5v14",
    save:"M12 3v13m-5-5 5 5 5-5M4 16v4h16v-4",
    check:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M8 12l3 3 6-6",
    dispatch:"M3 6h5l3 4m2 4 3 4h5m-4-4 4 4-4 4M3 18h5L16 6h5m-4-4 4 4-4 4",
    mail:"M3 5h18v14H3zM3 6l9 7 9-7",yield:"M4 7h14l-4-4m4 4-4 4M20 17H6l4-4m-4 4 4 4",
    time:"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0M12 6v6l4 2",
    cpu:"M5 5h14v14H5zM9 9h6v6H9zM9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3",
    memory:"M2 6h20v11H2zM6 10v3m4-3v3m4-3v3m4-3v3M6 17v3m6-3v3m6-3v3",
    arrow:"M3 12h18l-6-6m6 6-6 6",fetch:"M4 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0v12a8 3 0 1 0 16 0V6M4 12a8 3 0 0 0 16 0",
    reviewer:"M16 16l5 5M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0M7 11l2 2 4-5",
    lead:"M12 2 3 6l1 9 8 7 8-7 1-9zM8 12l3 3 5-6",task:"M5 3h10l4 4v14H5zM14 3v5h5M9 12h6M9 16h6"
};
function icon(name) {
    return '<svg class="ico" aria-hidden="true" viewBox="0 0 24 24"><path d="'+icons[name]+'"/></svg>';
}
document.querySelectorAll("[data-icon]").forEach(el=>el.insertAdjacentHTML("afterbegin", icon(el.dataset.icon)));
const labels = new Map(Object.entries({lead:"组长","batch-1":"后台 1","batch-2":"后台 2","batch-3":"后台 3",reviewer:"评审",check:"校验",fetch:"取数",coder:"开发",tester:"测试",audit:"审计",
    analyze:"分析",planner:"规划",index:"索引",propose:"提案",verify:"验证",repair:"修复","verify-repair":"二次验证",integrate:"集成"}));
const stateNames = new Map(Object.entries({READY:"就绪",WAITING:"等依赖",WAITING_MESSAGE:"等消息",RUNNING:"执行中",
    SUSPENDED:"已暂停",SUCCEEDED:"已完成",FAILED:"失败",SKIPPED:"已跳过",CANCELLED:"已取消"}));
const reasons = new Map(Object.entries({dependency:"等待前置任务",priority:"按优先级排队",workflow_slots:"工作流槽位已满",worker_slots:"全局槽位已满",
    memory:"内存预算不足",model_slots:"推理槽位已满",backend:"模型后端繁忙",kv_capacity:"KV 预算不足",backend_cooldown:"模型后端限流中",message:"等待回信",memory_pressure:"内存压力限流",
    pressure:"资源压力限流",headroom:"内存余量不足",capacity:"容量允许",recovery:"容量恢复中",always:"等待即让位"}));
const policies = new Map([["on-demand","按需让位"],["block","阻塞等待"],["always","等待即让位"]]);
const name = id => labels.get(id)||id||"—";
const why = reason=>reasons.get(reason)||reason||"—";
const status = state=>stateNames.get(state)||state||"—";
const shade = state=>state==="SUCCEEDED"?"ok":["FAILED","CANCELLED","SKIPPED"].includes(state)?"bad":state==="RUNNING"?"active":"pending";
const ms = n=>Math.round(n*10)/10;
let stream, rows=[], pos=0, chosen="", page=0, timer=null, live=false, sourceVersion=0, full, view, keyRows;
let title="", fileInfo="", isDemo=false, userChoice=false;
const perPage=14, maxSize=32*1024*1024;
function notice(text="") { $("notice").textContent=text; $("notice").hidden=!text; }
function cut(text,len=18) { return text.length>len?text.slice(0,len-1)+"…":text; }
function shortTask(id) { return esc(cut(String(name(id)),16)); }
// Both lanes are actual full runs. Keep this separate from the seekable
// current view and hide it for imported logs, even if task ids coincide.
const samples=demos.flatMap((d,i)=>{
    if (d.source!=="priority_review.json") return [];
    const s=new Trace.Stream();
    d.events.forEach(e=>s.push(e));
    const run=Trace.replay(s.rows), handoff=run.handoffs.find(h=>h.grant);
    if (!handoff) return [];
    return [{i,h:handoff,reply:run.tasks.get(handoff.waiter).replyMs,on:s.rows[0].priority_inheritance,grants:s.rows.filter(e=>e.event==="dispatch")}];
});
const modeNames={off:"负载均衡",last:"上次前缀",on:"多前缀"};
const routes=demos.flatMap((d,i)=>{
    if (d.source!=="inference_review.json") return [];
    const s=new Trace.Stream();
    d.events.forEach(e=>s.push(e));
    const grants=s.rows.filter(e=>e.inference);
    return [{i,grants,mode:grants[0].inference.routing}];
});
function routeLane({i,grants,mode}) {
    const steps=grants.map(({seq,id,inference:r})=>{
        const label=id+" → B"+r.backend+" · "+r.prefix_bytes+" B 相同前缀";
        return '<button class="grant packet'+(r.prefix_bytes?" target":"")+'" data-jump="'+seq+
            '" title="'+esc(label)+'" aria-label="'+esc(modeNames[mode]+" · "+label)+'">'+
            '<strong>'+esc(id)+'</strong><span>B'+r.backend+'</span></button>';
    }).join("");
    const matched=grants.filter(e=>e.inference.prefix_bytes>0).length;
    const bytes=grants.reduce((n,e)=>n+e.inference.prefix_bytes,0);
    return '<div class="schedule" data-sample="'+i+'"><button class="variant" data-jump="'+grants.at(-1).seq+'">'+
        '<i></i>'+modeNames[mode]+'</button><div class="grants">'+steps+'</div>'+
        '<span class="gap">前缀匹配 <b>'+matched+'</b> / '+grants.length+'</span>'+
        '<span class="gap">相同前缀 <b>'+bytes+'</b> B</span></div>';
}
function buildComparison() {
    const here=({i})=>String(i)===$("demo").value;
    const kv=routes.some(here);
    $("comparison").hidden=!isDemo || !(kv || samples.some(here));
    if ($("comparison").hidden) return;
    $("compareTitle").textContent=kv?"KV 前缀路由对照":"单槽调度对照";
    $("compareNote").textContent=kv?"离线模拟 · 绿色表示后端有相同前缀 · 点击 C2 查看选择依据":"两次完整回放 · 点击任务定位到该次调度";
    $("schedules").innerHTML=kv?routes.map(routeLane).join(""):samples.map(({i,h,on,grants,reply})=>{
        const mode=on?"开启继承":"关闭继承";
        const steps=grants.map(e=>{
            const role=e.seq===h.grant.seq?"target":e.seq>h.seq && e.seq<h.grant.seq?"intervening":"";
            const caption=name(e.id)+(e.id===h.waiter && e.seq>h.seq?"续跑":"");
            return '<button class="grant '+role+'" data-jump="'+e.seq+'" aria-label="'+esc(mode+" · "+caption+" · 事件 "+e.seq)+
                '" title="'+esc(caption+" · #"+e.seq)+'">'+esc(caption)+'</button>';
        }).join(icon("arrow"));
        return '<div class="schedule" data-sample="'+i+'"><button class="variant" data-jump="'+h.grant.seq+'">'+
            '<i></i>'+mode+'</button><div class="grants">'+steps+'</div><span class="gap">取数前插入 <b>'+h.gap+'</b> 次调度</span>'+
            '<span class="gap">组长等回信 <b>'+ms(reply)+'</b> ms</span></div>';
    }).join("");
    $("schedules").onclick=e=>{
        const button=e.target.closest("[data-jump]");
        if (!button) return;
        const index=Number(button.closest("[data-sample]").dataset.sample), seq=Number(button.dataset.jump);
        if (String(index)!==$("demo").value) example(index);
        stop(); go(seq-1,rows[seq-1].id);
    };
}
function comparison() {
    if ($("comparison").hidden) return;
    for (const lane of $("schedules").children) {
        const current=lane.dataset.sample===$("demo").value;
        lane.classList.toggle("current",current);
        lane.querySelector(".variant").setAttribute("aria-pressed",String(current));
        for (const el of lane.querySelectorAll(".grant")) {
            el.classList.toggle("here",current && Number(el.dataset.jump)===pos+1);
        }
    }
}
function setSource(s,t,info,demo=false) {
    stop(); notice(); stream=s; rows=s.rows; title=t; fileInfo=info; isDemo=demo;
    $("filter").value="all"; page=0; chosen=""; userChoice=false;
    if (!demo) $("demo").value="";
    buildComparison();
    $("graph").scrollLeft=0;
    rebuild();
}
function rebuild() {
    full=Trace.replay(rows);
    const handoffGrants=new Set(full.handoffs.filter(h=>h.grant && (h.gap || h.grant.without_inheritance)).map(h=>h.grant.seq));
    keyRows=rows.filter(e=>e.inference || (e.event==="model_usage" && (e.cooldown_ms || e.cached_tokens!=null)) ||
        (e.event.startsWith("wait_") && e.event!=="wait_end" && ["kv_capacity","backend_cooldown","backend"].includes(e.reason)) ||
        handoffGrants.has(e.seq) || e.event==="peer_yield" || e.event==="recovered" ||
        (e.event==="state" && e.state==="FAILED") || (e.event==="dispatch" && e.attempt>1));
    if (!keyRows.length) keyRows=rows.filter(e=>e.event==="peer_wait_start");
    if (!keyRows.length) keyRows=rows.filter(e=>e.event==="dispatch");
    $("focus").disabled=!keyRows.length;
    $("position").max=Math.max(0,rows.length-1);
    pos=rows.length-1; draw();
}
function example(index) {
    const d=demos[index], s=new Trace.Stream();
    d.events.forEach(e=>s.push(e));
    stopFollowing();
    $("demo").value=String(index);
    $("axis").value=["priority_review.json","inference_review.json"].includes(d.source)?"event":"time";
    setSource(s,d.title,(d.platform==="win32"?"Windows":"Linux")+" · "+d.source,true);
}
function keyAt() { return keyRows.findLast(e=>e.seq<=pos+1); }
function go(index, id) {
    pos=Math.max(0,Math.min(rows.length-1,index));
    if (id) { chosen=id; userChoice=true; }
    draw();
}
function togglePlayer() {
    if (timer) {stop(); return;}
    if (pos===rows.length-1) {userChoice=false;go(0);}
    timer=setInterval(()=>{ if (pos>=rows.length-1) stop(); else go(pos+1); },1000/Number($("speed").value));
    updateButtons();
}
function stop() { clearInterval(timer); timer=null; updateButtons(); }
function updateButtons() {
    $("play").innerHTML=icon(timer?"pause":"play");
    $("play").setAttribute("aria-label",timer?"暂停":"播放");
    $("play").title=timer?"暂停":"播放";
    $("prev").disabled=pos<=0; $("next").disabled=pos>=rows.length-1;
    $("position").value=pos; $("counter").textContent=(pos+1)+" / "+rows.length;
}
function metrics() {
    const first=rows[0], current=rows[pos];
    $("title").textContent=title;
    $("status").className="badge "+(view.done?(view.failed?"bad":"ok"):"active");
    $("status").textContent=view.done?(view.failed?"存在失败":"已完成"):(live?"运行中":"回放中");
    $("meta").innerHTML=[first.policy||"—",policies.get(first.peer_wait)||first.peer_wait||"—",
        first.policy==="adaptive" && typeof first.priority_inheritance==="boolean"?(first.priority_inheritance?"优先级继承已开":"优先级继承已关"):"",
        (first.workers??"—")+" 个工作槽",(first.memory_mib??"—")+" MiB 预算",
        view.segment?"第 "+(view.segment+1)+" 个计时段":""].filter(Boolean).map(v=>"<span>"+esc(v)+"</span>").join("");
    $("source").textContent=live?"跟随中":isDemo?"示例回放":"本地日志";
    $("source").className=live?"source live":"source";
    $("fileInfo").textContent=fileInfo+" · "+rows.length+" 条事件"+(stream.workflow?" · "+stream.workflow:"");
    const stats=[["check","成功任务",view.success,"/ "+view.all.length],["dispatch","调度次数",view.dispatches,"次"],
        ["mail","已收消息",view.received,"/ "+view.sent],["yield","主动让位",view.decisions.length,"次"],["time","运行耗时",ms(current.time),"ms"]];
    const inf=view.inference;
    if (inf.routed || inf.prompt) {
        stats[2]=["memory","前缀匹配",inf.matches,"/ "+inf.routed];
        stats[3]=["cpu","服务端命中率",inf.prompt?ms(100*inf.cached/inf.prompt):"—",inf.prompt?"%":"未上报"];
    }
    $("metrics").innerHTML=stats.map(([key,label,value,unit])=>'<div class="cell"><div class="tile">'+icon(key)+'</div><div><span>'+label+
        '</span><b>'+value+'</b><small>'+unit+'</small></div></div>').join("");
    const known=current.event==="complete"||current.event==="run"||rows[0].schema===2||isDemo||rows.some(e=>e.event==="slot_release");
    const busy=view.done?0:known?view.busy:"—", mem=view.done?0:known?view.reserved:"—";
    $("capacity").innerHTML='<span>'+icon("cpu")+'工作槽占用 <b>'+busy+' / '+(first.workers??"—")+'</b></span><span>'+icon("memory")+
        '预留内存 <b>'+(mem??"—")+' MiB</b></span><em>当前事件 #'+current.seq+'</em>';
}
function taskInfo(t,i,withStatus=false) {
    const base=["fetch","check","reviewer","lead"].indexOf(t.id);
    if (base>=0) i=base;
    const k=base>=0?t.id:"task";
    return '<div class="taskTop"><span class="avatar tone'+(i%4)+'">'+icon(k)+'</span><div class="clip"><strong>'+esc(name(t.id))+
        '</strong><small>'+esc(labels.has(t.id)?t.id:t.op)+'</small></div>'+(withStatus?nodeStatus(t):"")+'</div>';
}
function nodeStatus(t) {
    return '<span class="nodeStatus '+shade(t.state)+'">'+esc(t.reason==="message"?"等消息":status(t.state))+'</span>';
}
function topology() {
    const box=$("graph");
    if (!view.all.length) {box.innerHTML='<div class="empty">等待任务注册</div>';return;}
    if (view.all.length>80) {
        box.innerHTML='<div class="empty">任务超过 80 个，请使用下方时间线和事件筛选查看各任务。</div>';return;
    }
    const graph=Trace.graph(view), edges=graph.edges;
    const linked=new Set(edges.flatMap(e=>[e.from,e.to]));
    const detached=view.all.filter(t=>!linked.has(t.id));
    const separate=linked.size>1 && detached.length>=2;
    const columns=separate?graph.columns.map(list=>list.filter(t=>linked.has(t.id))).filter(list=>list.length):graph.columns;
    const n=columns.length,levels=Math.max(...columns.map(c=>c.length));
    const vertical=box.clientWidth<620 && levels===1 && n<=4;
    const w=vertical?box.clientWidth:Math.max(box.clientWidth, n*180+12), h=vertical?Math.max(220,n*100+12):222+(levels-1)*112;
    const stride=Math.min(246,(w-12)/n), nw=vertical?165:Math.min(174,stride-44), nh=vertical?77:88;
    const nodes=new Map(), parts=[], wires=[];
    const colors={dep:"#869fb1",message:"#7296cf",lift:"#d48935"};
    const markers=Object.entries(colors).map(([k,c])=>'<marker id="arrow-'+k+'" markerWidth="7" markerHeight="7" refX="6" refY="3.5" orient="auto"><path fill="'+c+'" d="M0 0L7 3.5L0 7Z"/></marker>').join("");
    for (let i=0;i<n;i++) {
        const list=columns[i];
        list.forEach((t,j)=>{
            const x=vertical?Math.round(w/2):Math.round(w/2+(i-(n-1)/2)*stride);
            const y=vertical?Math.round(h/2+(i-(n-1)/2)*100):Math.round(h/2+(j-(list.length-1)/2)*112);
            nodes.set(t.id,{x,y,i});
            parts.push('<button class="vertex '+(chosen===t.id?"selected ":"")+(shade(t.state)==="bad"?"error":"")+
                '" data-node="'+esc(t.id)+'" title="'+esc(t.id)+'" style="left:'+(x-nw/2)+'px;top:'+(y-nh/2)+'px;width:'+nw+'px;height:'+nh+'px">'+
                taskInfo(t,i+j)+'<div class="taskSub">'+nodeStatus(t)+'<span>'+t.count+' 次调度</span></div></button>');
        });
    }
    function wire(d,type) {
        wires.push('<path d="'+d+'" fill="none" stroke="'+colors[type]+'" stroke-width="1.65" '+(type==="dep"?"":'stroke-dasharray="5 4"')+' marker-end="url(#arrow-'+type+')" />');
    }
    const label=(x,y,text,type)=>wires.push('<g transform="translate('+x+' '+y+')"><rect x="-63" y="-12" width="126" height="24" rx="12" fill="'+
        (type==="lift"?"#fff4e0":"#eaf2ff")+'" stroke="'+(type==="lift"?"#efd5a8":"#d1e0f6")+'"/><text y="4" text-anchor="middle" font-size="12" fill="'+
        (type==="lift"?"#95561a":"#416aa8")+'">'+esc(text)+'</text></g>');
    let annotated=false;
    for (const {from,to,type} of edges) {
        const a=nodes.get(from),b=nodes.get(to);
        if (!a||!b) continue;
        if (type==="message" && view.tasks.get(to).deps.includes(from)) continue;
        if (vertical) {
            if (b.i===a.i+1) wire("M"+a.x+" "+(a.y+nh/2)+" V"+(b.y-nh/2-3),type);
            else wire("M"+(a.x-nw/2)+" "+a.y+" C12 "+a.y+" 12 "+b.y+" "+(b.x-nw/2-3)+" "+b.y,type);
        } else if (b.i===a.i+1) {
            const x1=a.x+nw/2,x2=b.x-nw/2-3;
            const mid=(x1+x2)/2;
            wire("M"+x1+" "+a.y+" C"+mid+" "+a.y+" "+mid+" "+b.y+" "+x2+" "+b.y,type);
        } else if (a.i===b.i) {
            wire("M"+(a.x+nw/2)+" "+a.y+" q36 "+((b.y-a.y)/2)+" 2 "+(b.y-a.y),type);
        } else {
            const y1=a.y+nh/2, y2=b.y+nh/2+3;
            wire("M"+a.x+" "+y1+" C"+a.x+" "+(h-1)+" "+b.x+" "+(h-1)+" "+b.x+" "+y2,type);
            if (type==="message" && levels===1 && !annotated) {
                label((a.x+b.x)/2,h-18,"消息 · "+cut(String(name(from)),4)+" → "+cut(String(name(to)),4),type);
                annotated=true;
            }
        }
    }
    const key=view.decisions.at(-1);
    if (key && nodes.has(key.id) && nodes.has(key.target)) {
        const a=nodes.get(key.id), b=nodes.get(key.target);
        if (vertical) {
            wire("M"+(a.x+nw/2)+" "+a.y+" C"+(w-8)+" "+a.y+" "+(w-8)+" "+b.y+" "+(b.x+nw/2+3)+" "+b.y,"lift");
            wires.push('<text x="'+(w-24)+'" y="'+(h/2)+'" font-size="12" fill="#95561a" text-anchor="middle">让位</text>');
        } else {
            wire("M"+a.x+" "+(a.y-nh/2)+" V44 Q"+a.x+" 24 "+(a.x+Math.sign(b.x-a.x)*20)+" 24 H"+(b.x-Math.sign(b.x-a.x)*20)+
                " Q"+b.x+" 24 "+b.x+" 44 V"+(b.y-nh/2-3),"lift");
            label((a.x+b.x)/2,24,"让出工作槽  #"+key.seq,"lift");
        }
    }
    const independent=separate?'<div class="independent"><span>独立任务</span>'+detached.map(t=>
        '<button data-node="'+esc(t.id)+'" class="'+(chosen===t.id?"selected":"")+'">'+shortTask(t.id)+nodeStatus(t)+'</button>').join("")+'</div>':"";
    box.innerHTML='<div class="canvas" style="width:'+w+'px;height:'+h+'px"><svg class="wires" width="'+w+'" height="'+h+'" aria-hidden="true"><defs>'+
        markers+'</defs>'+wires.join("")+'</svg>'+parts.join("")+'</div>'+independent;
}
function timeline() {
    const byTime=$("axis").value==="time" && rows.at(-1).time>0;
    const end=byTime?rows.at(-1).time:Math.max(rows.length-1,1);
    const pct=(time,index)=>Math.min(100,100*(byTime?time:index)/end);
    const cursor=pct(rows[pos].time,pos);
    const ticks=Array.from({length:6},(_,i)=>'<span>'+(byTime?ms(end*i/5):"#"+(1+Math.round(end*i/5)))+'</span>').join("");
    let html='<div class="tickrow"><span>'+(byTime?"时间 / ms":"事件序号")+'</span><div class="ticks">'+ticks+'</div></div>';
    const styles={RUNNING:"run",READY:"queued",WAITING_MESSAGE:"msg",message:"msg",FAILED:"fault",priority:"queued"};
    for (const t of full.all) {
        let blocks="";
        t.spans.forEach((a,i)=>{
            const b=t.spans[i+1];
            if (["SUCCEEDED","CANCELLED","SKIPPED"].includes(a.label)) return;
            const x=pct(a.time,a.index), z=b?pct(b.time,b.index):a.label==="FAILED"?x:100;
            const desc=why(stateNames.get(a.label)||a.label)+" · #"+(a.index+1)+" · "+ms(a.time)+" ms";
            const style=Object.hasOwn(styles,a.label)?styles[a.label]:"wait";
            blocks+='<button class="span '+style+'" title="'+esc(desc)+'" aria-label="'+esc(t.id+" "+desc)+'" data-pos="'+a.index+
                '" style="left:min('+x+'%,calc(100% - 2px));width:'+Math.max(0,z-x)+'%;opacity:'+(a.index>pos ? 0.22 : 1)+'"></button>';
        });
        html+='<div class="lane"><button class="rowname '+(chosen===t.id?"chosen":"")+'" data-node="'+esc(t.id)+'" title="'+esc(t.id)+'">'+esc(t.id)+
            '</button><div class="track">'+blocks+'<i class="cursor" style="left:min('+cursor+'%,calc(100% - 2px))"></i></div></div>';
    }
    $("lanes").innerHTML=html;
}
function explain(e) {
    if (!e) return "";
    const id=String(name(e.id));
    switch (e.event) {
        case "state": return status(e.previous)+" → "+status(e.state);
        case "spawn": return "注册任务 · "+(e.op||"—");
        case "peer_yield": return id+" 让位"+(e.target?"给"+name(e.target):"")+" · "+why(e.reason);
        case "peer_send": case "peer_recv": return name(e.sender)+" → "+name(e.recipient)+" · "+(e.bytes??"—")+" B";
        case "wait_begin": case "wait_change": return why(e.reason)+(e.blocked_by?" · "+name(e.blocked_by):"");
        case "wait_end": return why(e.reason)+"结束 · "+ms(e.waited_ms||0)+" ms";
        case "peer_wait_start": return "等待"+(e.sender?name(e.sender):"通道")+"回复";
        case "priority": return "调整基础优先级为 "+e.priority;
        case "dispatch": return e.inference?"后端 B"+e.inference.backend+" · 预留 "+e.inference.kv_estimate+
            " tokens · 前缀 "+e.inference.prefix_bytes+" B":e.inheritance_path?.length?"继承优先级 "+e.base_priority+" → "+e.effective_priority+
            (e.without_inheritance?" · 原候选 "+name(e.without_inheritance):""):e.oldest_ready?"优先调度等待最久的就绪任务":
            "分配工作槽 · 预留 "+(e.reserved_mib??"—")+" MiB";
        case "slot_release": return "释放工作槽 · 仍占用 "+e.active_after+" 个";
        case "admission": return why(e.reason)+" · 上限 "+e.limit;
        case "worker_start": return "启动进程 "+e.pid;
        case "worker_exit": return "退出码 "+e.returncode;
        case "recovered": return "从检查点恢复";
        case "peer_restored": return "恢复通信进度";
        case "complete": return "工作流结束";
        case "run": return "启动工作流";
        case "model_usage": return e.cooldown_ms?"HTTP "+e.http_status+" · B"+e.backend+" 冷却 "+e.cooldown_ms+" ms":
            (e.cached_tokens!=null?"缓存命中 "+e.cached_tokens+" / "+e.prompt_tokens:"缓存未上报")+" · 累计 "+(e.workflow_tokens??"—")+" tokens";
        default: return "—";
    }
}
function decision() {
    const current=rows[pos], k=current.event==="dispatch" && current.inheritance_path?.length?current:keyAt();
    $("keyIndex").textContent=k?"事件 #"+k.seq:"当前事件";
    let headline="执行进度", text=explain(current), extra="", tone="active";
    const isDispatch=k?.event==="dispatch";
    const handoff=isDispatch && view.handoffs.find(h=>h.grant?.seq===k.seq);
    if (k?.inference) {
        const r=k.inference;
        headline=r.affinity?"相同前缀改变了路由":"按负载选择后端";
        tone=r.prefix_bytes?"ok":"active";
        text=name(k.id)+" 分配到 B"+r.backend+"。"+(r.prefix_bytes?"该后端最近处理过 "+r.prefix_bytes+" 字节的相同前缀。":"近期没有匹配的上下文前缀。")+
            "本次仍按 "+r.kv_estimate+" tokens 预留。"+(isDemo?"离线回放只测路由，未调用模型。":"缓存命中量以服务端计数为准。");
        extra='<div class="compare"><span>并发 <b>'+r.active+' / '+r.limit+'</b></span><span>KV 预留 <b>'+
            r.kv_reserved+' / '+(r.kv_capacity??"—")+'</b></span></div>';
    } else if (k?.event==="model_usage") {
        headline=k.cooldown_ms?"推理后端限流":"服务端缓存计数";
        tone=k.cooldown_ms?"pending":"active";
        text=explain(k)+"。"+(k.cooldown_ms?"冷却期间跳过该后端，当前并发上限为 "+k.backend_limit+"。":"按服务端上报的输入 tokens 加权统计。");
    } else if (k?.event.startsWith("wait_") && k.event!=="peer_wait_start") {
        headline=why(k.reason); tone="pending";
        text=name(k.id)+" 等待可用的推理容量，期间没有为该请求预订新工作槽。";
    } else if (isDispatch && k.inheritance_path?.length) {
        headline="沿等待关系继承优先级"; tone="ok";
        text=name(k.id)+"的优先级在这次调度中从 "+k.base_priority+" 提升到 "+k.effective_priority+"。"+
            (k.without_inheritance?"按同一时刻的基础优先级排序，原本会选"+name(k.without_inheritance)+"。":"");
        extra='<div class="path inherited">'+k.inheritance_path.map(t=>'<b>'+esc(name(t))+'</b>').join(icon("arrow"))+'</div>';
        extra+='<div class="compare"><span>基础优先级 <b>'+k.base_priority+'</b></span><span>有效优先级 <b>'+k.effective_priority+'</b></span></div>';
    } else if (handoff) {
        headline=handoff.gap?"让位后仍需排队":"让位后立即调度";
        text=name(handoff.waiter)+"在事件 #"+handoff.seq+" 释放工作槽。"+name(handoff.target)+"在 #"+k.seq+
            " 获得工作槽，期间其他任务获得了 "+handoff.gap+" 次调度。";
        tone=handoff.gap?"pending":"ok";
    } else if (k?.event==="peer_yield") {
        headline=k.target?"沿依赖链让位":"等待时释放工作槽";
        tone="pending";
        text=k.target?name(k.id)+"等待"+name(k.sender)+"回复。"+why(k.reason)+"，让位后，"+name(k.target)+"任务可以运行。":
            name(k.id)+"释放槽位，收到匹配的消息后恢复进度。";
        if (k.path) extra='<div class="path">'+k.path.map(t=>'<b>'+esc(t)+'</b>').join(icon("arrow"))+'</div>';
        if (k.busy_before!=null) extra+='<div class="compare"><span>占用槽位 <b>'+k.busy_before+' → '+k.busy_after+
            '</b></span><span>预留 MiB <b>'+k.reserved_before_mib+' → '+k.reserved_after_mib+'</b></span></div>';
    } else if (k?.state==="FAILED") {
        headline="任务执行失败";tone="bad";
        text=isDemo && rows[0].peer_wait==="block"?"组长占住唯一的工作槽等待回信。取数任务直到组长超时才获得槽位，评审员回信时接收方已经结束。":
            name(k.id)+"进入失败状态。请检查该任务的等待记录及工作进程退出码。";
    } else if (k?.event==="dispatch" && k.attempt>1) {
        headline="失败后重试"; text=name(k.id)+"开始第 "+k.attempt+" 次尝试，已保留上一次调度记录。";
    } else if (k?.event==="peer_wait_start") {
        headline="等待消息"; text=name(k.id)+"等待回复。"+(view.done && !view.failed?"任务在当前容量下顺利完成，全程无需让位。":"");
    } else if (k?.event==="recovered") {
        headline="检查点恢复";text="事件序号连续，运行时间已切换至新的计时段。";
    }
    $("decision").innerHTML='<div class="khead '+tone+'"><span class="label">'+icon("dispatch")+esc(headline)+'</span>'+
        (k?'<button class="chip" data-pos="'+(k.seq-1)+'">'+ms(k.time)+' ms</button>':"")+'</div><p class="decisionText">'+esc(text)+'</p>'+extra;
}
function inspect() {
    const t=view.tasks.get(chosen);
    if (!t) {$("detail").innerHTML='<div class="empty">选择任务查看详情</div>';return;}
    const pair=(label,v)=>'<dt>'+label+'</dt><dd>'+esc(v)+'</dd>';
    const last=t.runs.at(-1);
    const runs=t.runs.map(x=>'<button data-pos="'+(x.seq-1)+'" title="第 '+x.attempt+' 次尝试">#'+x.seq+'</button>').join(" ");
    const elapsed=t.wait+(t.reason?Math.max(0,rows[pos].time-(t.spans.at(-1)?.time||0)):0);
    $("detail").innerHTML='<h3>任务详情</h3>'+taskInfo(t,view.all.indexOf(t),true)+'<dl>'+
        pair("任务标识",t.id)+pair("操作",t.op)+pair("尝试 / 调度",t.attempt+" / "+t.count)+
        '<dt>调度序号</dt><dd>'+(runs||"—")+'</dd>'+pair("已等待",ms(elapsed)+" ms")+
        (t.reason?pair("等待原因",why(t.reason)+(t.blocker?" · "+t.blocker:"")):"")+
        (t.route?pair("后端 / 策略","B"+t.route.backend+" · "+modeNames[t.route.routing])+
            pair("预计 KV 占用",t.route.kv_estimate+" tokens")+pair("相同前缀",t.route.prefix_bytes+" B"):"")+
        (t.usage?pair("服务端缓存命中",t.usage.cached_tokens!=null?t.usage.cached_tokens+" / "+t.usage.prompt_tokens:"未上报")+
            (t.usage.ttft_ms!=null?pair("首个 token",ms(t.usage.ttft_ms)+" ms"):""):"")+
        (last?.base!=null?pair("上次调度 · 基础 / 有效",last.base+" / "+last.effective):"")+
        (t.priority!=null?pair("基础优先级",t.priority):"")+pair("前置依赖",t.deps.join("、")||"无")+pair(t.pid?"进程 PID":"最近 PID",t.lastPid??"—")+
        (t.exit!=null?pair("退出码",t.exit):"")+(t.cgroup?pair("cgroup","已采集"):"")+
        (t.limit?pair("地址空间上限",t.limit+" MiB"):"")+(t.request?pair("模型调度 ID",t.request):"")+'</dl>';
}
function matches(e) {
    switch ($("filter").value) {
        case "selected":return e.id===chosen;
        case "decisions":return /^(admission|priority|dispatch|wait_|slot_release|peer_yield)/.test(e.event);
        case "mail":return /^peer_/.test(e.event);
        case "worker":return /^(worker_|model_)/.test(e.event);
        case "error":return e.state==="FAILED" || e.attempt>1 || (e.event==="worker_exit" && e.returncode!==0) ||
            ["recovered","peer_restored","invalid_transition"].includes(e.event);
        default:return true;
    }
}
function records(autoPage=true) {
    const data=rows.filter(matches);
    if (autoPage) page=Math.max(0,Math.floor(data.findLastIndex(e=>e.seq<=pos+1)/perPage));
    const count=Math.max(1,Math.ceil(data.length/perPage));
    page=Math.min(page,count-1);
    $("count").textContent="· "+data.length;
    $("records").innerHTML=data.slice(page*perPage,(page+1)*perPage).map(e=>
        '<tr data-pos="'+(e.seq-1)+'" class="'+(e.seq===pos+1?"current":e.seq>pos+1?"later":"")+'"><td><button class="smallLink" data-pos="'+(e.seq-1)+'">#'+e.seq+
        '</button></td><td>'+ms(e.time)+' ms</td><td>'+esc(e.id||"—")+'</td><td>'+esc(e.event)+'</td><td>'+esc(explain(e))+
        '</td><td>'+(e.attempt??"—")+" / "+(e.dispatch_seq?"#"+e.dispatch_seq:"—")+'</td></tr>').join("")||
        '<tr><td colspan="6">没有符合条件的事件</td></tr>';
    $("pages").innerHTML='<button data-page="-1" '+(page?"":"disabled")+'>上一页</button><span>'+(page+1)+' / '+count+
        '</span><button data-page="1" '+(page+1<count?"":"disabled")+'>下一页</button>';
    const scroller=$("records").closest(".rows"), current=$("records").querySelector(".current");
    if (current) scroller.scrollTop=Math.max(0,current.offsetTop-$("records").offsetTop-135);
    else scroller.scrollTop=0;
}
function draw() {
    view=pos===rows.length-1?full:Trace.replay(rows,pos);
    if (!userChoice || !view.tasks.has(chosen)) {
        userChoice=false;
        chosen=rows[pos].id||keyAt()?.id||view.all[0]?.id;
    }
    metrics(); comparison(); topology(); timeline(); decision(); inspect(); records(); updateButtons();
}
function stopFollowing() {
    live=false; sourceVersion++;
    $("follow").innerHTML=icon("radio")+"实时跟随";
    $("source").textContent=isDemo?"示例回放":"本地日志"; $("source").className="source";
}
async function follow(handle) {
    stopFollowing();stop();live=true;notice();
    const version=sourceVersion, s=new Trace.Stream(), decoder=new TextDecoder();
    let offset=0, previousBytes="", initialized=false;
    $("follow").innerHTML=icon("close")+"停止跟随";
    $("source").textContent="跟随中";$("source").className="source live";
    notice("正在等待 "+handle.name+" 写入完整事件。");
    async function poll() {
        if (version!==sourceVersion) return;
        try {
            const file=await handle.getFile();
            if (file.size>maxSize) throw Error("文件超过 32 MiB");
            if (file.size<offset) throw Error("日志已截断，请重新选择文件");
            if (offset) {
                const signature=await file.slice(Math.max(0,offset-128),offset).text();
                if (signature!==previousBytes) throw Error("日志内容已替换，请重新选择文件");
            }
            if (version!==sourceVersion) return;
            if (file.size>offset) {
                const buf=await file.slice(offset).arrayBuffer();
                previousBytes=await file.slice(Math.max(0,file.size-128)).text();
                if (version!==sourceVersion) return;
                offset=file.size;
                const count=s.rows.length;
                s.append(decoder.decode(buf,{stream:true}));
                if (!initialized && s.rows.length) {
                    initialized=true; setSource(s,"实时工作流",file.name);
                } else if (initialized && count!==s.rows.length) rebuild();
                if (s.rows.at(-1)?.event==="complete") {
                    stopFollowing();notice("已收到结束事件，实时跟随已停止。");return;
                }
            }
            setTimeout(poll,500);
        } catch (err) {
            if (version===sourceVersion) {stopFollowing();notice("跟随已停止。"+err.message);}
        }
    }
    poll();
}
$("follow").onclick=async()=>{
    if (live) {stopFollowing();notice("跟随已停止。");return;}
    if (!window.showOpenFilePicker) {notice("当前浏览器不支持跟随。请用桌面版 Edge 或 Chrome，或使用「导入日志」。");return;}
    try {
        const [handle]=await window.showOpenFilePicker({multiple:false});
        await follow(handle);
    } catch(e) {if (e.name!=="AbortError") notice("无法打开日志。"+e.message);}
};
$("import").onclick=()=>$("logFile").click();
$("logFile").onchange=async e=>{
    const file=e.target.files[0]; e.target.value="";
    if (!file) return;
    try {
        if (file.size>maxSize) throw Error("文件超过 32 MiB");
        const s=new Trace.Stream();
        s.append(await file.text(),true);
        stopFollowing();setSource(s,"导入的工作流",file.name);
    } catch(err) {notice("导入失败。"+err.message);}
};
$("download").onclick=()=>{
    const text=rows.map(({time,...e})=>JSON.stringify(e)).join("\n")+"\n";
    const link=document.createElement("a");
    const url=URL.createObjectURL(new Blob([text],{type:"application/x-ndjson"}));
    link.download="relayos-summary.jsonl"; link.href=url;link.click();
    setTimeout(()=>URL.revokeObjectURL(url),2000);
};
$("guide").querySelector("button").title="关闭";
$("help").onclick=()=>$("guide").showModal();
$("demo").add(new Option("选择示例","",false,false)); $("demo").options[0].disabled=true;
demos.forEach((d,i)=>$("demo").add(new Option(d.title,i)));
$("demo").onchange=e=>example(Number(e.target.value));
$("focus").onclick=()=>{
    stop();
    const key=keyRows.find(e=>e.seq>pos+1)||keyRows[0];
    if (key) go(key.seq-1,key.id);
};
$("play").onclick=togglePlayer;
$("speed").onchange=()=>{if(timer){stop();togglePlayer();}};
$("prev").onclick=()=>{stop();userChoice=false;go(pos-1);};
$("next").onclick=()=>{stop();userChoice=false;go(pos+1);};
$("position").oninput=e=>{stop();userChoice=false;go(Number(e.target.value));};
$("axis").onchange=timeline;
$("filter").onchange=()=>records();
document.addEventListener("click",e=>{
    const el=e.target.closest("[data-node],[data-pos],[data-page]");
    if (!el) return;
    if (el.hasAttribute("data-page")) {page+=Number(el.dataset.page);records(false);return;}
    stop();
    if (el.hasAttribute("data-node")) {
        const id=el.dataset.node;
        go(view.tasks.has(id)?pos:rows.findIndex(ev=>ev.id===id),id);
    } else {
        const index=Number(el.dataset.pos);
        go(index,rows[index].id);
    }
});
window.addEventListener("resize",()=>{if (rows.length) topology();});
example(routes.find(d=>d.mode==="on")?.i??samples.find(d=>d.on)?.i??0);
})();
