#include "trace.h"

static J *step(const char *action) { return D("channel",S("handoff"),"action",S(action)); }
J *trace_workflow(J *segments) {
    if (!isarr(segments) || len(segments)<2) return NULL;
    J *wf=parse("{\"channels\":[{\"name\":\"handoff\",\"members\":[\"user\",\"assistant\"]}],\"tasks\":[]}");
    J *steps[]={ARR(),ARR()};
    const char *roles[]={"user","assistant"};
    for (int i=0;i<2;i++) {
        add(get(wf,"tasks"),D("id",S(roles[i]),"op",S("peer_exchange"),
            "args",D("steps",steps[i]),"memory_mib",N(256),"timeout",N(30)));
    }
    int k=0;
    EACH(seg,segments) {
        int i=k%2;
        if (!EQ(str(seg,"role"),roles[i])) { drop(wf); return NULL; }
        if (k) add(steps[i],step("recv"));
        J *args=parse("{\"workspace\":\"/benchmark\",\"argv\":[\"builtin-trace\"]}");
        put(args,"segment",copy(seg)); put(args,"turn",N(k));
        add(steps[i],D("action",S("tool"),"args",args));
        J *send=step("send");
        put(send,"to",S(roles[1-i])); put(send,"from_tool",parse("[\"packet\"]"));
        add(steps[i],send);
        k++;
    }
    add(steps[k%2],step("recv"));
    return wf;
}

J *trace_job(Task *t) {
    J *args=get(at(get(get(t->spec,"args"),"steps"),t->step),"args");
    J *seg=get(args,"segment");
    int turn=(int)number(args,"turn",-1);
    J *prev=get(get(at(t->received,len(t->received)-1),"value"),"packet");
    if ((turn==0 && prev) || (turn>0 && number(prev,"turn",-1)!=turn-1))
        return failure("invalid handoff order");
    J *out=flag(seg,"retail")?store_step(seg,prev):mobile_step(seg,prev);
    if (!out) return failure("unrecognized reference action");
    put(out,"turn",N(turn));
    return D("result",D("packet",out));
}
bool trace_check(Run *r,int *calls,int *checks,int *matches) {
    int turns=0;
    J *last=NULL;
    for (int i=0;i<r->count;i++) {
        Task *t=r->tasks[i];
        if (t->state!=SUCCEEDED) {
            fprintf(stderr,"%s: %s\n",t->id,t->error); return false;
        }
        EACH(msg,t->received) {
            J *p=get(get(msg,"value"),"packet");
            if (!last || number(p,"turn",-1)>number(last,"turn",-1)) last=p;
            turns++;
        }
    }
    if (!last || number(last,"turn",-1)+1!=turns) return false;
    *calls+=(int)number(last,"calls",0);
    if (get(last,"state_match")) {
        *matches+=flag(last,"state_match");
        return true;
    }
    if (!len(get(last,"checks"))) return false;
    EACH(v,get(last,"checks")) { (*checks)++; if (!cJSON_IsTrue(v)) return false; }
    return true;
}
