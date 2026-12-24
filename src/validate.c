#include "agentos.h"
#include <ctype.h>
/* Validate a whole submission, including any dynamically generated siblings,
 * before publishing a single spawn event. */
static bool allowed(J *obj,const char *keys) {
    if (!isobj(obj)) return false;
    EACH(x,obj) if (!one_of(x->string,keys)) return false;
    return true;
}
static bool nonblank(const char *s) { return s[strspn(s," \r\n\t")]!=0; }
static bool unique(J *v) {
    if (!strings(v)) return false;
    int i=0;
    EACH(x,v) if (index_of(v,text(x))!=i++) return false;
    return true;
}
bool valid_tool(J *d) {
    J *a=get(d,"argv");
    return isobj(d) && str(d,"workspace")[0]=='/' && strings(a) && len(a)>0 &&
           len(a)<128 && *text(at(a,0));
}
static bool check_spec(J *s,int memory,char *e) {
    const char *id=str(s,"id"), *op=str(s,"op");
    if (!allowed(s,"id op args deps resource cpu_seconds cpu_percent memory_mib retries timeout priority pids_max io_max append replace context_indices context_windows") ||
        !*id || strlen(id)>100 || strpbrk(id,"\r\n\t")) return reject(e,"invalid task id or task fields");
    if (!one_of(op,"read_context sleep crash_once crash cpu_bound memory_probe spawn peer_exchange tool sandbox plan analyze propose verify integrate model delegate context_summary repository_plan repository_feedback repository_propose repository_verify"))
        return reject(e,"%s: unknown operation",id);
    const struct { const char *key; int lo,hi; } bounds[]={
        {"cpu_seconds",1,600},{"cpu_percent",1,100},{"memory_mib",32,4096},{"retries",0,5},
        {"priority",-10,10},{"pids_max",4,4096}};
    for (unsigned i=0;i<sizeof bounds/sizeof *bounds;i++) {
        J *v=get(s,bounds[i].key);
        if (v && !integer(v,bounds[i].lo,bounds[i].hi)) return reject(e,"%s: invalid %s",id,bounds[i].key);
    }
    double timeout=number(s,"timeout",get(s,"timeout")?-1:5);
    if (timeout<.05 || timeout>600 || number(s,"memory_mib",96)>memory ||
        (get(s,"resource") && !one_of(str(s,"resource"),"model tool")) ||
        (get(s,"io_max") && (!isstr(get(s,"io_max")) || strpbrk(str(s,"io_max"),"\r\n"))))
        return reject(e,"%s: invalid limits or memory budget exceeded",id);
    if (!get(s,"deps")) put(s,"deps",ARR());
    if (!get(s,"args")) put(s,"args",OBJ());
    J *a=get(s,"args");
    if (!unique(get(s,"deps")) || !isobj(a)) return reject(e,"%s: invalid dependencies or args",id);
    if (one_of(op,MODEL_OPS) && get(a,"max_output_tokens") && !integer(get(a,"max_output_tokens"),1,1536))
        return reject(e,"%s: invalid max_output_tokens",id);
    if (one_of(op,"model delegate context_summary")) {
        if (!nonblank(str(a,"goal")) || strlen(str(a,"goal"))>4096 ||
            (EQ(op,"delegate") && strlen(id)>92)) return reject(e,"%s: invalid model goal or id",id);
        J *tools=get(a,"tools");
        if (tools && (!isobj(tools) || !len(tools))) return reject(e,"expected tool manifest");
        EACH(x,tools) if (!nonblank(x->string) || !valid_tool(x) || !nonblank(str(x,"description")) ||
            !allowed(x,"description workspace argv context_indices")) return reject(e,"invalid tool definition");
        put(s,"resource",S("model"));
    } else if (EQ(op,"repository_propose")) put(s,"resource",S("model"));
    else if (EQ(op,"tool")) {
        if (!valid_tool(a)) return reject(e,"%s: tool requires absolute workspace and argv",id);
        put(s,"resource",S("tool"));
    }
    if (!get(s,"resource")) put(s,"resource",S("tool"));
    if (EQ(op,"sleep") && get(a,"seconds") && (number(a,"seconds",-1)<0 || number(a,"seconds",0)>86400))
        return reject(e,"invalid sleep duration");
    if (EQ(op,"memory_probe") && !integer(get(a,"mib"),1,4096)) return reject(e,"invalid probe size");
    if (EQ(op,"spawn") && !isarr(get(a,"children"))) return reject(e,"spawn requires children");
    return true;
}
static bool channel_setup(Run *r,J *list,char *e) {
    if (list && (!isarr(list) || len(list)>16)) return reject(e,"invalid channels");
    EACH(c,list) {
        const char *name=str(c,"name");
        J *members=get(c,"members");
        if (!isobj(c) || len(c)!=2 || !*name || strlen(name)>64 || get(r->channels,name) ||
            !unique(members) || len(members)<2 || len(members)>16)
            return reject(e,"invalid channel name or members");
        put(r->channels,name,copy(members));
    }
    return true;
}
static bool check_peer(Run *r,Task *t,char *e) {
    J *steps=get(get(t->spec,"args"),"steps");
    if (!isarr(steps) || !len(steps) || len(steps)>32) return reject(e,"invalid peer steps");
    bool has_tool=false;
    EACH(step,steps) {
        const char *action=str(step,"action");
        if (one_of(action,"tool sandbox")) {
            if (!isobj(get(step,"args")) || (EQ(action,"tool") && !valid_tool(get(step,"args"))))
                return reject(e,"invalid peer tool");
            has_tool=true;
            continue;
        }
        J *members=get(r->channels,str(step,"channel"));
        bool send=EQ(action,"send");
        if ((!send && !EQ(action,"recv")) || index_of(members,t->id)<0)
            return reject(e,"%s: invalid action or channel membership",t->id);
        const char *key=send?"to":"from", *other=str(step,key);
        if ((send || get(step,key)) && (EQ(t->id,other) || index_of(members,other)<0))
            return reject(e,"peer must be another member");
        if (send) {
            J *fields=get(step,"from_tool");
            if (fields) {
                if (!has_tool || !strings(fields) || !len(fields)) return reject(e,"invalid from_tool");
                EACH(f,fields) if (!*text(f)) return reject(e,"empty field");
            } else if (!get(step,"value")) return reject(e,"missing peer value");
        } else {
            double seconds=number(step,"timeout",get(step,"timeout")?-1:2);
            if (seconds<.05 || seconds>600) return reject(e,"invalid receive timeout");
        }
    }
    return true;
}
Task *lookup(Run *r,const char *id) {
    for (int i=0;i<r->count;i++) if (EQ(id,r->tasks[i]->id)) return r->tasks[i];
    return NULL;
}
static bool visit(Run *r,Task *t,char *e) {
    if (t->depth==-1) return reject(e,"dependency cycle involving %s",t->id);
    if (t->depth) return true;
    t->depth=-1;
    int depth=1, n=len(get(t->spec,"deps"));
    if (n && !(t->deps=calloc(n,sizeof *t->deps))) return reject(e,"out of memory");
    EACH(k,get(t->spec,"deps")) {
        Task *dep=lookup(r,text(k));
        if (!dep) return reject(e,"%s: unknown dependency %s",t->id,text(k));
        if (!visit(r,dep,e)) return false;
        t->deps[t->ndeps++]=dep;
        if (depth<=dep->depth) depth=dep->depth+1;
    }
    t->depth=depth;
    return true;
}
static void discard_task(Run *r,Task *t) {
    stop_worker(r,t);
    release(r,t);
    context_free(r,&t->ctx);
    drop(t->spec); drop(t->result); drop(t->received); drop(t->tool); drop(t->reply);
    free(t->deps); free(t);
}
bool register_tasks(Run *r,Task *parent,J *batch,Context *base,char *e) {
    int before=r->count;
    if (!isarr(batch) || (!parent && !len(batch)) || len(batch)+before>MAX_TASKS)
        return reject(e,"expected 1 to 1024 tasks");
    EACH(raw,batch) {
        J *s=copy(raw);
        if (!check_spec(s,r->memory,e)) { drop(s); goto rollback; }
        const char *id=str(s,"id");
        if (lookup(r,id)) { reject(e,"duplicate task id %s",id); drop(s); goto rollback; }
        Task *t=calloc(1,sizeof *t);
        if (!t) { reject(e,"out of memory"); drop(s); goto rollback; }
        t->index=r->count;
        r->tasks[r->count++]=t;
        t->fd=t->backend=-1;
        t->spec=s; t->id=id; t->op=str(s,"op"); t->parent=parent;
        t->peer=EQ(t->op,"peer_exchange"); t->model=EQ(str(s,"resource"),"model");
        t->received=ARR();
        if (parent && index_of(get(s,"deps"),parent->id)<0) add(get(s,"deps"),S(parent->id));
        if (!context_make(r,&t->ctx,base,s,e)) goto rollback;
    }
    EACH(members,r->channels) EACH(m,members) if (!lookup(r,text(m))) {
        reject(e,"undeclared channel member"); goto rollback;
    }
    for (int i=before;i<r->count;i++) {
        Task *t=r->tasks[i];
        if (!visit(r,t,e) || (t->peer && !check_peer(r,t,e))) goto rollback;
    }
    for (int i=before;i<r->count;i++) {
        Task *t=r->tasks[i];
        event(r,t,"spawn",D("parent",S(parent?parent->id:NULL),"op",S(t->op),
              "priority",N(number(t->spec,"priority",0)),
              "deps",copy(get(t->spec,"deps")),"state",S("WAITING"),"resource",S(str(t->spec,"resource")),
              "context_indices",copy(get(t->spec,"context_indices")),"context_blocks",N(t->ctx.count),
              "budget",D("memory_mib",N(number(t->spec,"memory_mib",96)),
              "cpu_percent",N(number(t->spec,"cpu_percent",100)),"cpu_seconds",N(number(t->spec,"cpu_seconds",2)),"retries",N(number(t->spec,"retries",0)),
              "timeout",N(number(t->spec,"timeout",5)))));
    }
    J *stats=context_stats(r);
    if (!r->peak || number(stats,"logical_bytes_with_independent_copies",0)>
        number(r->peak,"logical_bytes_with_independent_copies",0)) {
        drop(r->peak); r->peak=stats; event(r,NULL,"context",copy(stats));
    } else drop(stats);
    return true;
rollback:
    while (r->count>before) discard_task(r,r->tasks[--r->count]);
    return false;
}
void free_run(Run *r) {
    while (r->count) discard_task(r,r->tasks[--r->count]);
    free(r->tasks);
    drop(r->channels); drop(r->peak); drop(r->mail); drop(r->opts); drop(r->pending);
    *r=(Run){0};
}
bool init_run(Run *r,Pool *pool,J *wf,J *opts,FILE *log,char *e) {
    *r=(Run){.pool=pool,.log=log,.started=now(),.live=flag(opts,"live"),.compress=!flag(opts,"no_compression")};
    struct timespec ts={0};
    timespec_get(&ts,TIME_UTC);
    snprintf(r->workflow_id,sizeof r->workflow_id,"local-%lld-%09ld",(long long)ts.tv_sec,ts.tv_nsec);
    if (!pool->backends) return reject(e,"invalid model backends, AGENTOS_MODEL_CAPACITY or AGENTOS_KV_ROUTING");
    r->tasks=calloc(MAX_TASKS,sizeof(Task *));
    if (flag(opts,"durable")) r->pending=ARR();
    r->mail=ARR(); r->channels=OBJ(); r->opts=copy(opts);
    r->max_workers=(int)number(opts,"workers",pool->workers);
    r->max_models=(int)number(opts,"model_slots",pool->slots);
    r->memory=pool->memory;
    r->root=str(r->opts,"cgroup_root");
    r->policy=get(opts,"policy")?str(r->opts,"policy"):"fifo";
    r->wait=get(opts,"peer_wait")?str(r->opts,"peer_wait"):EQ(r->policy,"adaptive")?"on-demand":"block";
    r->inherit=get(opts,"priority_inheritance")?flag(opts,"priority_inheritance"):EQ(r->policy,"adaptive");
    if (number(opts,"wall_seconds",0)>0) r->wall=r->started+number(opts,"wall_seconds",0);
    Context common={0};
    if ((get(opts,"priority_inheritance") && !cJSON_IsBool(get(opts,"priority_inheritance"))) ||
        (r->inherit && !EQ(r->policy,"adaptive"))) {
        reject(e,"priority_inheritance must be boolean and requires adaptive when enabled"); goto bad;
    }
    if (!r->tasks || !one_of(r->policy,"fifo aware adaptive") || !one_of(r->wait,"always on-demand block") ||
        r->max_workers<1 || r->max_workers>pool->workers || r->max_models<1 || r->max_models>pool->slots ||
        !isobj(wf) || (get(wf,"context") && !strings(get(wf,"context")))) {
        reject(e,"invalid workflow or capacity"); goto bad;
    }
    event(r,NULL,"run",D("schema",N(2),"policy",S(r->policy),"peer_wait",S(r->wait),"workers",N(r->max_workers),
          "priority_inheritance",B(r->inherit),"model_slots",N(r->max_models),"memory_mib",N(r->memory)));
    if (!channel_setup(r,get(wf,"channels"),e)) goto bad;
    J *base=OBJ();
    if (get(wf,"context")) put(base,"append",copy(get(wf,"context")));
    bool ok=context_make(r,&common,NULL,base,e);
    drop(base);
    if (!ok || !register_tasks(r,NULL,get(wf,"tasks"),&common,e)) goto bad;
    context_free(r,&common);
    return true;
bad:
    context_free(r,&common);
    free_run(r);
    return false;
}
