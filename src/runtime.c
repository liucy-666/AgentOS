#include "agentos.h"

static const char *names[]={"WAITING","READY","RUNNING","WAITING_MESSAGE","SUSPENDED",
                             "SUCCEEDED","FAILED","SKIPPED","CANCELLED"};
const char *state_name(State s) { return names[s]; }
void event(Run *r,Task *t,const char *kind,J *row) {
    if (!row) row=OBJ();
    r->dirty=true;
    put(row,"seq",N(++r->seq));
    put(row,"elapsed_ms",N((now()-r->started)*1000));
    put(row,"event",S(kind));
    if (t) { put(row,"id",S(t->id)); put(row,"attempt",N(t->attempts)); }
    if (r->log) print_json(r->log,row);
    if (r->live) print_json(stderr,row);
    if (r->pending) add(r->pending,row); else drop(row);
}
void change(Run *r,Task *t,State s,const char *why) {
    J *row=D("previous",S(names[t->state]),"state",S(names[s]));
    if (why && *why) {
        snprintf(t->error,sizeof t->error,"%s",why);
        put(row,"error",S(t->error));
    }
    t->state=s;
    if (s==READY) t->ready=now();
    if (s>=SUCCEEDED) {
        if (t->result) put(row,"result",copy(t->result));
        r->finished++;
        context_free(r,&t->ctx);
        for (int i=len(r->mail)-1;i>=0;i--)
            if (EQ(str(at(r->mail,i),"to"),t->id)) cJSON_DeleteItemFromArray(r->mail,i);
    }
    event(r,t,"state",row);
}
void release(Run *r,Task *t) {
    if (!t->held) return;
    route(r,t,false);
    int mem=(int)number(t->spec,"memory_mib",96);
    r->pool->busy--; r->active--;
    r->reserved-=mem; r->pool->reserved-=mem;
    if (t->model) { r->models--; r->pool->models--; }
    t->held=false;
}
void fail_task(Run *r,Task *t,const char *why) {
    stop_worker(r,t);
    release(r,t);
    t->resumed=false; t->receive_until=0; t->blocked=false;
    change(r,t,t->attempts<=number(t->spec,"retries",0)?READY:FAILED,why);
}
void cancel_run(Run *r,const char *why) {
    r->cancelled=true;
    for (int i=0;i<r->count;i++) {
        Task *t=r->tasks[i];
        if (t->state>=SUCCEEDED) continue;
        stop_worker(r,t); release(r,t); change(r,t,CANCELLED,why);
    }
}
bool control(Run *r,Task *t,const char *op,int priority,char *e) {
    if (!t || t->state>=SUCCEEDED) return reject(e,"no active task");
    if (EQ(op,"kill")) {
        stop_worker(r,t); release(r,t); change(r,t,CANCELLED,"killed by client");
    } else if (EQ(op,"reprioritize") && priority>=-10 && priority<=10) {
        put(t->spec,"priority",N(priority)); event(r,t,"priority",D("priority",N(priority)));
    } else if (EQ(op,"pause") && t->state!=SUSPENDED) {
        t->previous=t->state; t->paused=now();
        worker_signal(t,true); change(r,t,SUSPENDED,NULL);
    } else if (EQ(op,"resume") && t->state==SUSPENDED) {
        double elapsed=now()-t->paused;
        t->deadline+=elapsed;
        if (t->receive_until) t->receive_until+=elapsed;
        worker_signal(t,false); change(r,t,t->previous,NULL);
    } else return reject(e,"invalid operation or task state");
    return true;
}

bool admits(Run *r,Task *t,Task *yield) {
    Pool *p=r->pool;
    int d=yield?1:0,m=yield?(int)number(yield->spec,"memory_mib",96):0;
    int slot=yield && yield->model;
    if (r->active-d>=r->max_workers || p->busy-d>=p->workers ||
        p->reserved-m+number(t->spec,"memory_mib",96)>p->memory ||
        (t->model && (p->models-slot>=p->slots || r->models-slot>=r->max_models))) return false;
    if (t->model && len(p->backends)) {
        EACH(b,p->backends) if (!flag(b,"busy")) return true;
        return false;
    }
    return true;
}
static double rank_task(Run *r,Task *t) {
    double age=now()-t->ready;
    if (EQ(r->policy,"fifo")) return -t->ready;
    double score=number(t->spec,"priority",0)*10+age*4-t->depth*.1;
    if (t->resumed) score+=50;
    if (EQ(r->policy,"adaptive")) {
        if (age>=1) score+=200;
        for (int i=0;i<r->count && t->peer;i++) {
            Task *other=r->tasks[i];
            if (other->state!=WAITING_MESSAGE && !other->blocked) continue;
            J *step=at(get(get(other->spec,"args"),"steps"),other->step);
            if (EQ(str(step,"from"),t->id) || (!get(step,"from") &&
                index_of(get(r->channels,str(step,"channel")),t->id)>=0)) score+=120;
        }
    }
    return score;
}
static bool refresh(Run *r) {
    bool changed=false;
    for (int i=0;i<r->count;i++) {
        Task *t=r->tasks[i];
        if (t->state==RUNNING || t->state==WAITING_MESSAGE || (t->state==READY && t->resumed)) {
            if (now()>=t->deadline) { fail_task(r,t,"worker timed out"); changed=true; continue; }
            if (t->receive_until && now()>=t->receive_until) {
                fail_task(r,t,"peer receive timed out"); changed=true; continue;
            }
            if (t->state==RUNNING) {
                if (t->pid) work_poll(r,t);
                else if (t->peer) peer_step(r,t);
            } else if (t->state==WAITING_MESSAGE && peer_ready(r,t)) {
                change(r,t,READY,NULL); changed=true;
            }
        }
        if (t->state!=WAITING) continue;
        bool ready=true;
        EACH(id,get(t->spec,"deps")) {
            State s=lookup(r,text(id))->state;
            if (s>SUCCEEDED) { change(r,t,SKIPPED,"dependency failed"); changed=true; ready=false; break; }
            if (s!=SUCCEEDED) ready=false;
        }
        if (ready) { change(r,t,READY,NULL); changed=true; }
    }
    return changed;
}
/* Advance at most one dispatch. The daemon interleaves active runs on one
 * event loop, so admission and reservation always share the same snapshot. */
bool tick(Run *r) {
    if (r->finished==r->count) return true;
    if (r->wall && now()>=r->wall) cancel_run(r,"workflow wall-clock budget reached");
    refresh(r);
    if (r->finished==r->count) return true;
    /* Polling a completed model can spend the last token and unlock work
     * on the same tick. Check before reserving its successor. */
    if (get(r->opts,"token_budget") && r->tokens>=number(r->opts,"token_budget",0)) {
        cancel_run(r,"workflow token budget reached");
        return true;
    }
    Pool *p=r->pool;
    if (!EQ(r->policy,"fifo")) sample_pool(p,r->root);
    Task *next=NULL;
    double best=0;
    for (int i=0;i<r->count;i++) {
        Task *t=r->tasks[i];
        if (t->state!=READY || !admits(r,t,NULL)) continue;
        double score=rank_task(r,t);
        if (!next || score>best) { best=score; next=t; }
    }
    if (next && p->busy<allowance(r,next)) dispatch(r,next);
    return r->finished==r->count;
}
static J *describe(Task *t) {
    return D("id",S(t->id),"parent",S(t->parent?t->parent->id:NULL),"op",S(t->op),
        "deps",copy(get(t->spec,"deps")),"state",S(names[t->state]),"attempts",N(t->attempts),
        "pid",t->pid?N(t->pid):NIL(),"error",*t->error?S(t->error):NIL(),"result",copy(t->result));
}
J *summary(Run *r) {
    J *counts=OBJ(), *states=OBJ();
    for (int i=0;i<r->count;i++) {
        Task *t=r->tasks[i];
        const char *key=names[t->state];
        put(counts,key,N(number(counts,key,0)+1));
        put(states,t->id,describe(t));
    }
    return D("counts",counts,"states",states,"peak_context",copy(r->peak),"tokens",N((double)r->tokens),
             "elapsed_ms",N((now()-r->started)*1000));
}
/* Convert monotonic deadlines to real time only at the persistence boundary.
 * Rounding to a second here loses short receive timeouts across restarts. */
static double realtime_now(void) {
    struct timespec ts;
    if (timespec_get(&ts,TIME_UTC)!=TIME_UTC) return (double)time(NULL);
    return (double)ts.tv_sec+ts.tv_nsec*1e-9;
}
J *snapshot(Run *r) {
    double offset=realtime_now()-now();
    J *rows=ARR();
    for (int i=0;i<r->count;i++) {
        Task *t=r->tasks[i];
        J *j=describe(t);
        put(j,"spec",copy(t->spec)); put(j,"previous",N(t->previous));
        put(j,"recoveries",N(t->recoveries)); put(j,"step",N(t->step));
        put(j,"received",copy(t->received)); put(j,"tool",copy(t->tool));
        put(j,"resumed",B(t->resumed));
        if (t->state==SUSPENDED) put(j,"paused",N(t->paused+offset));
        if (t->receive_until) put(j,"receive_until",N(t->receive_until+offset));
        if (t->deadline) put(j,"deadline",N(t->deadline+offset));
        add(rows,j);
    }
    return D("tasks",rows,"mail",copy(r->mail),"seq",N(r->seq),"tokens",N((double)r->tokens),
             "peak",copy(r->peak),"wall",N(r->wall?r->wall+offset:0));
}
bool restore_run(Run *r,J *snap,char *e) {
    J *rows=get(snap,"tasks");
    if (!isarr(rows) || len(rows)<r->count) return reject(e,"invalid checkpoint");
    /* Rebuild nested views while all of their parent blocks still exist. */
    for (int i=r->count;i<len(rows);i++) {
        J *row=at(rows,i), *batch=ARR();
        Task *parent=lookup(r,str(row,"parent"));
        if (!parent) { drop(batch); return reject(e,"bad checkpoint parent"); }
        int last=i;
        for (int k=i;k<len(rows) && EQ(str(at(rows,k),"parent"),parent->id);k++) {
            add(batch,copy(get(at(rows,k),"spec"))); last=k;
        }
        bool ok=register_tasks(r,parent,batch,&parent->ctx,e);
        drop(batch);
        if (!ok) return false;
        i=last;
    }
    drop(r->pending); r->pending=ARR();
    r->seq=(int)number(snap,"seq",0); r->tokens=(long long)number(snap,"tokens",0);
    drop(r->mail); r->mail=copy(get(snap,"mail"));
    drop(r->peak); r->peak=copy(get(snap,"peak"));
    double offset=now()-realtime_now();
    if (number(snap,"wall",0)>0) r->wall=number(snap,"wall",0)+offset;
    for (int i=0;i<r->count;i++) {
        Task *t=r->tasks[i];
        J *j=at(rows,i);
        if (!EQ(str(j,"id"),t->id)) return reject(e,"invalid checkpoint order");
        for (int k=0;k<=CANCELLED;k++) if (EQ(str(j,"state"),names[k])) t->state=(State)k;
        t->attempts=(int)number(j,"attempts",0); t->recoveries=(int)number(j,"recoveries",0);
        t->previous=(State)number(j,"previous",0);
        put(t->spec,"priority",N(number(get(j,"spec"),"priority",0)));
        if (!cJSON_IsNull(get(j,"result"))) t->result=copy(get(j,"result"));
        snprintf(t->error,sizeof t->error,"%s",str(j,"error"));
        if (t->state>=SUCCEEDED) { r->finished++; context_free(r,&t->ctx); continue; }
        t->ready=now(); t->paused=get(j,"paused")?number(j,"paused",0)+offset:now();
        if (t->peer && t->attempts) {
            State active=t->state==SUSPENDED?t->previous:t->state;
            t->resumed=active==RUNNING || active==WAITING_MESSAGE ||
                       (get(j,"resumed")?flag(j,"resumed"):!*t->error);
            t->step=(int)number(j,"step",0);
            drop(t->received); t->received=copy(get(j,"received"));
            if (!cJSON_IsNull(get(j,"tool"))) t->tool=copy(get(j,"tool"));
            t->deadline=number(j,"deadline",0)+offset;
            if (get(j,"receive_until")) t->receive_until=number(j,"receive_until",0)+offset;
            event(r,t,"peer_restored",D("step",N(t->step)));
        }
        if (t->state==RUNNING) {
            if (!t->peer && t->recoveries++>number(t->spec,"retries",0))
                change(r,t,FAILED,"restart recovery budget exhausted");
            else change(r,t,READY,NULL);
        } else if (t->state==SUSPENDED && t->previous==RUNNING) t->previous=READY;
    }
    return true;
}
