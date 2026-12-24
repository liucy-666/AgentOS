/* One ordered event stream powers both the live view and the replay player. */
"use strict";
const Trace = (() => {
    const limit = 100000;
    const strings = ("event workflow_id id state previous op parent policy peer_wait reason sender recipient " +
        "channel blocked_by target model_request_id resource without_inheritance").split(" ");
    const numbers = ("schema segment seq elapsed_ms attempt dispatch_seq local_active local_reserved_mib workers memory_mib model_slots pid active_after " +
        "busy_before busy_after reserved_mib reserved_before_mib reserved_after_mib model_slots_used limit " +
        "returncode waited_ms bytes workflow_tokens priority base_priority effective_priority " +
        "http_status backend backend_limit cooldown_ms prompt_tokens cached_tokens ttft_ms request_ms").split(" ");

    // Copy an allowlist only. A state event can also contain an entire task result.
    function clean(e) {
        if (!e || !Number.isSafeInteger(e.seq) || e.seq < 1 || typeof e.event !== "string" ||
            !/^[a-z_]{1,64}$/.test(e.event)) throw Error("缺少有效的事件序号或事件名");
        const row = {};
        for (const k of strings) if (typeof e[k] === "string") row[k] = e[k].slice(0, 256);
        for (const k of numbers) if (Number.isFinite(e[k])) row[k] = e[k];
        const r=e.inference;
        if (e.event==="dispatch" && r && ["off","last","on"].includes(r.routing)) {
            const keys=["backend","active","limit","slots","kv_estimate","kv_reserved","prefix_bytes"];
            if (keys.every(k=>Number.isSafeInteger(r[k]) && r[k]>=0)) {
                row.inference={routing:r.routing,affinity:r.affinity===true};
                for (const k of keys) row.inference[k]=r[k];
                if (Number.isSafeInteger(r.kv_capacity) && r.kv_capacity>0) row.inference.kv_capacity=r.kv_capacity;
            }
        }
        if (!Number.isSafeInteger(row.prompt_tokens) || row.prompt_tokens<=0 ||
            !Number.isSafeInteger(row.cached_tokens) || row.cached_tokens<0 ||
            row.cached_tokens>row.prompt_tokens) delete row.cached_tokens;
        for (const k of ["priority_inheritance","oldest_ready"]) if (typeof e[k]==="boolean") row[k]=e[k];
        for (const k of ["deps","path","inheritance_path"]) {
            if (Array.isArray(e[k])) row[k] = e[k].filter(v=>typeof v==="string").slice(0,1024).map(v=>v.slice(0,256));
        }
        if (e.event==="spawn" && !row.id) throw Error("任务注册事件缺少标识");
        if (e.cgroup === true || (e.cgroup && typeof e.cgroup === "object")) row.cgroup = true;
        if (Number.isFinite(e.memoryLimit)) row.memoryLimit=e.memoryLimit;
        if (Number.isFinite(e.limits?.address_space_bytes)) row.memoryLimit = e.limits.address_space_bytes / 1048576;
        return row;
    }
    class Stream {
        constructor() {
            this.rows = [];
            this.offset = 0;
            this.tail = "";
            this.workflow = "";
        }
        append(chunk, final=false) {
            const parts = (this.tail+chunk).split("\n");
            this.tail = final ? "" : parts.pop();
            for (const line of parts) {
                if (!line.trim()) continue;
                let raw;
                try { raw=JSON.parse(line); } catch { throw Error("事件行无法解析，请使用完整的 JSONL 日志"); }
                this.push(raw);
            }
            if (final && !this.rows.length) throw Error("文件中没有事件");
        }
        push(raw) {
            const row=clean(raw);
            if (row.workflow_id && this.workflow && row.workflow_id!==this.workflow)
                throw Error("文件混入了其他工作流，请每个工作流使用一个文件");
            if (row.workflow_id) this.workflow=row.workflow_id;
            const last=this.rows.at(-1);
            if (last && row.seq<=last.seq) {
                const prev=this.rows[row.seq-this.rows[0].seq];
                if (prev && JSON.stringify({...prev,time:undefined})===JSON.stringify(row)) return;
                throw Error("事件序号冲突，请重新选择日志");
            }
            if (row.seq !== (last?.seq||0)+1) throw Error("事件不连续，需要从序号 1 开始的完整日志");
            if (this.rows.length>=limit) throw Error("此视图最多可查看 100,000 条事件");
            if (row.event==="spawn") {
                this.size=(this.size||0)+1;
                if (this.size>1024) throw Error("任务数超过 1024 个");
            }
            const elapsed=Math.max(0,row.elapsed_ms||0);
            if (last && ((row.segment??0)!==(last.segment??0) ||
                (row.segment==null && elapsed<(last.elapsed_ms||0)))) this.offset=last.time;
            row.time=Math.max(last?.time||0, this.offset+elapsed);
            this.rows.push(row);
        }
    }

    // Group task spans by event index as well as elapsed time. On coarse clocks
    // several real dispatches may have exactly the same millisecond timestamp.
    function replay(rows, end=rows.length-1) {
        const tasks=new Map(), links=new Map(), decisions=[];
        const handoffs=[], pending=new Map();
        let dispatches=0, sent=0, received=0, busy=0, reserved=0, retries=0, models=0, cap=rows[0]?.workers;
        const inference={routed:0,matches:0,cached:0,prompt:0};
        let segment=0, done=false;
        function transition(t, state, event, index) {
            const label = t.reason || state;
            if (t.spans.at(-1)?.label!==label) t.spans.push({label,index,time:event.time});
            t.state=state;
        }
        function connect(from,to) {
            if (from && to && from!==to) links.set(JSON.stringify([from,to]),[from,to]);
        }
        for (let i=0;i<=end;i++) {
            const e=rows[i];
            if (segment!==(e.segment||0)) {
                segment=e.segment||0; busy=reserved=models=0; pending.clear();
                for (const t of tasks.values()) t.pid=null;
            }
            if (e.event==="complete") done=true;
            if (e.event==="admission") cap=e.limit;
            if (e.event==="spawn") {
                tasks.set(e.id,{id:e.id,op:e.op,priority:e.priority,deps:e.deps||[],spans:[],runs:[],attempt:0,
                    state:"WAITING",count:0,reason:"",blocker:"",pid:null,wait:0});
            }
            const t=tasks.get(e.id);
            if (!t) continue;
            if (e.attempt!=null) t.attempt=e.attempt;
            if (e.model_request_id) t.request=e.model_request_id;
            switch (e.event) {
            case "priority": t.priority=e.priority; break;
            case "spawn":
            case "state":
                if (e.state!=="WAITING_MESSAGE") pending.delete(e.id);
                if (e.state==="FAILED" || e.state==="CANCELLED" || e.state==="SUCCEEDED") t.pid=null;
                transition(t,e.state,e,i); break;
            case "wait_begin": case "wait_change": case "wait_end":
                t.wait+=Math.max(0,e.waited_ms||0);
                t.reason=e.event==="wait_end"?"":e.reason;
                t.blocker=e.blocked_by||"";
                transition(t,t.state,e,i);
                break;
            case "model_usage":
                if (e.cached_tokens!=null) {
                    inference.cached+=e.cached_tokens;
                    inference.prompt+=e.prompt_tokens;
                }
                t.usage=e;
                break;
            case "dispatch":
                t.route=e.inference; t.usage=null;
                if (t.route) {
                    inference.routed++;
                    if (t.route.prefix_bytes) inference.matches++;
                }
                if (t.runs.length && e.attempt>t.runs.at(-1).attempt) retries++;
                for (const [waiter,h] of pending) if (h.target===e.id) {
                    h.grant=e; h.gap=dispatches-h.start;
                    pending.delete(waiter);
                }
                t.runs.push({seq:e.seq,attempt:e.attempt,time:e.time,base:e.base_priority,effective:e.effective_priority});
                t.count++; dispatches++;
                reserved=e.local_reserved_mib??e.reserved_mib; busy=e.local_active??e.active_after??(busy+1); models=e.model_slots_used;
                break;
            case "slot_release":
                reserved=e.local_reserved_mib??e.reserved_mib; busy=e.local_active??e.active_after; models=e.model_slots_used; break;
            case "worker_start": t.pid=t.lastPid=e.pid; break;
            case "worker_limits": t.cgroup=e.cgroup; t.limit=e.memoryLimit; break;
            case "worker_exit": t.pid=null; t.exit=e.returncode; break;
            case "peer_wait_start":
                t.waitStart=e; connect(e.sender,e.id); break;
            case "peer_yield":
                decisions.push(e); connect(e.sender,e.id);
                if (e.target) {
                    const h={waiter:e.id,target:e.target,seq:e.seq,start:dispatches};
                    handoffs.push(h); pending.set(e.id,h);
                }
                break;
            case "peer_send": sent++; connect(e.sender,e.recipient); break;
            case "peer_recv":
                if (t.waitStart && t.waitStart.attempt===e.attempt && t.waitStart.segment===e.segment)
                    t.replyMs=e.time-t.waitStart.time;
                t.waitStart=null; received++; break;
            }
        }
        const all=[...tasks.values()];
        const success=all.filter(t=>t.state==="SUCCEEDED").length;
        const failed=all.filter(t=>["FAILED","CANCELLED","SKIPPED"].includes(t.state)).length;
        return {tasks,all,links:[...links.values()],decisions,handoffs,dispatches,sent,received,retries,
                success,failed,done,busy,reserved,cap,models,segment,inference};
    }

    function graph(view) {
        const edges=[], children=new Map(), incoming=new Map(), depth=new Map();
        for (const t of view.all) { children.set(t.id,[]); incoming.set(t.id,0); depth.set(t.id,0); }
        function link(from,to,type) {
            if (!children.has(from)||!children.has(to)) return;
            children.get(from).push(to); incoming.set(to,incoming.get(to)+1);
            edges.push({from,to,type});
        }
        for (const t of view.all) for (const dep of t.deps) link(dep,t.id,"dep");
        // Message waits are a separate relation, never add them to the DAG.
        const queue=[...incoming.keys()].filter(k=>!incoming.get(k));
        for (let i=0;i<queue.length;i++) {
            const key=queue[i];
            for (const next of children.get(key)) {
                depth.set(next,Math.max(depth.get(next),depth.get(key)+1));
                incoming.set(next,incoming.get(next)-1);
                if (!incoming.get(next)) queue.push(next);
            }
        }
        const extras=new Set();
        for (const [from,to] of view.links) {
            if (!view.tasks.has(from)||!view.tasks.has(to)) continue;
            if (!children.get(to).length && !view.tasks.get(to).deps.length && !extras.has(from)) {
                depth.set(to,Math.max(depth.get(to),depth.get(from)+1)); extras.add(to);
            }
            edges.push({from,to,type:"message"});
        }
        const columns=[];
        for (const t of view.all) (columns[depth.get(t.id)]??=[]).push(t);
        return {edges,columns:columns.filter(Boolean)};
    }
    return {Stream,replay,graph};
})();
if (typeof module!=="undefined") module.exports=Trace;
