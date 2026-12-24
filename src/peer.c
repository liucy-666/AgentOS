#include "agentos.h"

/* Peer mail belongs to a workflow. Only its scheduler mutates the queue, so
 * the cursor and inbox can be persisted together after each completed step. */
static J *current(Task *t) { return at(get(get(t->spec,"args"),"steps"),t->step); }
static int find_message(Run *r,Task *t,J *step) {
    int i=0;
    EACH(msg,r->mail) {
        if (EQ(str(msg,"channel"),str(step,"channel")) && EQ(str(msg,"to"),t->id) &&
            (!get(step,"from") || EQ(str(step,"from"),str(msg,"sender")))) return i;
        i++;
    }
    return -1;
}
bool peer_ready(Run *r,Task *t) { return find_message(r,t,current(t))>=0; }
/* Only a remaining send addressed to this inbox can satisfy a receive.
 * Channel validation bounds the list to 16 distinct members. */
int peer_sources(Run *r,Task *waiter,Task **out) {
    J *step=current(waiter);
    if (!EQ(str(step,"action"),"recv")) return 0;
    const char *channel=str(step,"channel");
    int n=0;
    EACH(member,get(r->channels,channel)) {
        const char *id=text(member);
        if (EQ(id,waiter->id) || (get(step,"from") && !EQ(id,str(step,"from")))) continue;
        Task *t=lookup(r,id);
        if (!t || !t->peer || t->state==SUSPENDED || t->state>=SUCCEEDED || t->terminate_at) continue;
        for (J *s=current(t);s;s=s->next) {
            if (EQ(str(s,"action"),"send") && EQ(str(s,"to"),waiter->id) && EQ(str(s,"channel"),channel)) {
                out[n++]=t;
                break;
            }
        }
    }
    return n;
}
/* Breadth-first search across eligible senders. Keep one predecessor per
 * node, even when many branches share it. Only traverse unfulfilled DAG
 * edges, never speculate about a running peer's next message. */
static J *yield_decision(Run *r,Task *waiter,J *step) {
    const char *channel=str(step,"channel");
    if (EQ(r->wait,"block")) return NULL;
    if (EQ(r->wait,"always"))
        return D("policy",S(r->wait),"channel",S(channel),"sender",copy(get(step,"from")),"reason",S("always"));
    J *members=get(r->channels,channel);
    if (!get(step,"from") && len(members)!=2 && !EQ(r->policy,"adaptive")) return NULL;
    Task *queue[MAX_TASKS], *parent[MAX_TASKS]={0};
    int tail=peer_sources(r,waiter,queue);
    for (int i=0;i<tail;i++) parent[queue[i]->index]=waiter;
    for (int i=0;i<tail;i++) {
        Task *candidate=queue[i];
        if (candidate->state==WAITING) {
            for (int k=0;k<candidate->ndeps;k++) {
                Task *dep=candidate->deps[k];
                if (dep==waiter || dep->state>=SUCCEEDED || parent[dep->index]) continue;
                parent[dep->index]=candidate;
                queue[tail++]=dep;
            }
        }
        if (candidate->state!=READY) continue;
        const char *reason=blocked_by(r,candidate,NULL);
        if (!reason || blocked_by(r,candidate,waiter)) continue;
        Task *root=candidate;
        int n=0;
        for (Task *node=candidate;node!=waiter;node=parent[node->index]) {
            root=node;
            queue[n++]=node;
        }
        J *path=ARR();
        while (n) add(path,S(queue[--n]->id));
        waiter->wake_target=candidate;
        Pool *p=r->pool;
        int mem=(int)number(waiter->spec,"memory_mib",96);
        return D("policy",S(r->wait),"channel",S(channel),"sender",S(root->id),
                 "target",S(candidate->id),"path",path,"reason",S(reason),
                 "busy_before",N(p->busy),"busy_after",N(p->busy-1),
                 "reserved_before_mib",N(p->reserved),"reserved_after_mib",N(p->reserved-mem));
    }
    return NULL;
}
static J *send_value(Task *t,J *step) {
    if (!get(step,"from_tool")) return copy(get(step,"value"));
    J *obj=OBJ();
    EACH(k,get(step,"from_tool")) {
        if (!get(t->tool,text(k))) { drop(obj); return NULL; }
        put(obj,text(k),copy(get(t->tool,text(k))));
    }
    return obj;
}
void peer_step(Run *r,Task *t) {
    J *step=current(t);
    if (!step) {
        t->result=D("received",copy(t->received));
        release(r,t); change(r,t,SUCCEEDED,NULL);
        return;
    }
    const char *act=str(step,"action"), *channel=str(step,"channel");
    if (one_of(act,"tool sandbox")) { launch_worker(r,t); return; }
    const char *src=t->id,*dst=str(step,"to");
    size_t bytes=0;
    if (EQ(act,"send")) {
        Task *target=lookup(r,dst);
        if (!target || target->state>=SUCCEEDED) { fail_task(r,t,"peer recipient unavailable"); return; }
        int inbox=0;
        EACH(m,r->mail) if (EQ(str(m,"channel"),channel) && EQ(str(m,"to"),dst)) inbox++;
        if (inbox>=8 || len(r->mail)>=64) { fail_task(r,t,"mailbox full"); return; }
        J *v=send_value(t,step);
        if (!v) { fail_task(r,t,"missing peer field"); return; }
        char *buf=encode(v);
        bytes=buf?strlen(buf):SIZE_MAX;
        free(buf);
        if (bytes>32768) { drop(v); fail_task(r,t,"peer message exceeds 32 KiB"); return; }
        add(r->mail,D("to",S(dst),"channel",S(channel),"sender",S(src),"value",v));
    } else {
        int i=find_message(r,t,step);
        if (i<0) {
            if (!t->receive_until) {
                t->receive_until=now()+number(step,"timeout",2);
                event(r,t,"peer_wait_start",D("channel",S(channel),"step",N(t->step),"sender",copy(get(step,"from"))));
            }
            wait_reason(r,t,"message",str(step,"from"));
            J *decision=yield_decision(r,t,step);
            if (decision) {
                t->resumed=true; release(r,t);
                event(r,t,"peer_yield",decision);
                change(r,t,WAITING_MESSAGE,NULL);
            }
            return;
        }
        J *m=cJSON_DetachItemFromArray(r->mail,i);
        J *v=D("sender",S(str(m,"sender")),"value",copy(get(m,"value")));
        drop(m);
        if (get(step,"expect") && !cJSON_Compare(v,get(step,"expect"),1)) {
            drop(v); fail_task(r,t,"unexpected message from peer"); return;
        }
        src=str(v,"sender"); dst=t->id;
        char *buf=encode(get(v,"value")); bytes=buf?strlen(buf):0; free(buf);
        add(t->received,v);
        wait_reason(r,t,"","");
        t->receive_until=0;
    }
    event(r,t,EQ(act,"send")?"peer_send":"peer_recv",
          D("channel",S(channel),"sender",S(src),"recipient",S(dst),"bytes",N(bytes),"step",N(t->step)));
    t->step++;
}
