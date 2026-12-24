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
static bool needs_slot(Run *r,Task *sender,Task *waiter) {
    if (!sender || sender->state!=READY || !admits(r,sender,waiter)) return false;
    if (!admits(r,sender,NULL)) return true;
    /* Reuse the adaptive limit. Recomputing it here would also advance its
     * recovery timer and log a dispatch that never happened. */
    int limit=EQ(r->policy,"adaptive")?r->pool->limit:allowance(r,sender);
    return r->pool->busy>=limit;
}
static bool should_yield(Run *r,Task *t,J *step) {
    if (!EQ(r->wait,"on-demand")) return EQ(r->wait,"always");
    J *members=get(r->channels,str(step,"channel"));
    if (!get(step,"from") && len(members)!=2 && !EQ(r->policy,"adaptive")) return false;
    EACH(x,members) {
        if (EQ(text(x),t->id) || (get(step,"from") && !EQ(text(x),str(step,"from")))) continue;
        Task *sender=lookup(r,text(x));
        if (needs_slot(r,sender,t)) return true;
        if (sender && sender->state==WAITING && EQ(r->policy,"adaptive")) {
            EACH(d,get(sender->spec,"deps")) {
                Task *dep=lookup(r,text(d));
                if (needs_slot(r,dep,t)) return true;
            }
        }
    }
    return false;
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
                event(r,t,"peer_wait_start",D("channel",S(channel),"step",N(t->step)));
            }
            t->blocked=true;
            if (should_yield(r,t,step)) {
                t->resumed=true; release(r,t);
                event(r,t,"peer_yield",D("policy",S(r->wait),"channel",S(channel),"sender",copy(get(step,"from"))));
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
        t->receive_until=0; t->blocked=false;
    }
    event(r,t,EQ(act,"send")?"peer_send":"peer_recv",
          D("channel",S(channel),"sender",S(src),"recipient",S(dst),"bytes",N(bytes),"step",N(t->step)));
    t->step++;
}
