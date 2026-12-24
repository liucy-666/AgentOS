#include "agentos.h"
#include <assert.h>

static J *options(void) {
    return D("policy",S("adaptive"),"workers",N(1),"memory_pressure",N(100),"durable",B(true));
}
static void replay(bool enabled,bool reverse) {
    Pool p; Run r; Error e={0};
    pool_init(&p,1,192,1);
    J *wf=load("examples/priority_review.json"), *opts=options(), *tasks=get(wf,"tasks");
    if (!enabled) put(opts,"priority_inheritance",B(false));
    if (reverse) {
        J *backwards=ARR();
        while (len(tasks)) add(backwards,cJSON_DetachItemFromArray(tasks,len(tasks)-1));
        put(wf,"tasks",backwards);
    }
    assert(init_run(&r,&p,wf,opts,NULL,e) && r.inherit==enabled);
    while (!tick(&r)) {
        assert(now()-r.started<8 && p.busy<=1 && p.reserved<=96);
        delay_ms(1);
    }
    int n=0,boosts=0,yields=0,sent=0,received=0;
    const char *order[]={"lead","fetch","check","reviewer","lead"};
    EACH(row,r.pending) {
        const char *kind=str(row,"event");
        if (EQ(kind,"peer_yield")) { assert(EQ(str(row,"target"),"fetch")); yields++; }
        if (EQ(kind,"peer_send")) sent++;
        if (EQ(kind,"peer_recv")) received++;
        if (!EQ(kind,"dispatch")) continue;
        const char *id=str(row,"id");
        if (enabled && n<5) assert(EQ(id,order[n]));
        if (!enabled && n>0 && n<4) assert(!strncmp(id,"batch-",6));
        if (!enabled && n==4) assert(EQ(id,"fetch"));
        J *path=get(row,"inheritance_path");
        if (path) {
            assert(enabled && n>=1 && n<=3 && len(path)==5-n);
            assert(EQ(text(at(path,0)),"lead") && EQ(text(at(path,len(path)-1)),id));
            assert(number(row,"base_priority",0)==-10 && number(row,"effective_priority",0)==10);
            assert(!strncmp(str(row,"without_inheritance"),"batch-",6));
            boosts++;
        } else assert(number(row,"base_priority",99)==number(row,"effective_priority",-99));
        n++;
    }
    for (int i=0;i<r.count;i++) assert(r.tasks[i]->state==SUCCEEDED && r.tasks[i]->attempts==1);
    assert(n==8 && yields==1 && sent==3 && received==3 && boosts==(enabled?3:0));
    assert(!p.busy && !p.reserved && !p.models && !len(r.mail));
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
}

static void donation_lifetime(void) {
    Pool p; Run r; Choice c; Error e={0};
    pool_init(&p,2,192,1);
    J *wf=load("examples/priority_review.json"), *opts=options();
    put(at(get(wf,"tasks"),3),"memory_mib",N(160));
    assert(init_run(&r,&p,wf,opts,NULL,e) && !tick(&r));
    Task *lead=lookup(&r,"lead"), *fetch=lookup(&r,"fetch"), *batch=lookup(&r,"batch-1");
    assert(lead->state==WAITING_MESSAGE && !p.busy);
    int seq=r.seq;
    choose_ready(&r,&c);
    assert(c.next==fetch && c.effective==10 && c.baseline==batch && r.seq==seq);
    /* Capacity belongs to a different workflow. Inheritance cannot take it. */
    p.busy=1; p.reserved=64;
    choose_ready(&r,&c);
    assert(c.next==batch && p.busy==1 && p.reserved==64 && !r.active && r.seq==seq);
    p.busy=p.reserved=0;
    assert(control(&r,lead,"pause",0,e));
    choose_ready(&r,&c); assert(c.next==batch);
    assert(control(&r,lead,"resume",0,e) && control(&r,lead,"reprioritize",-10,e));
    choose_ready(&r,&c); assert(c.next==batch);
    assert(control(&r,lead,"reprioritize",9,e));
    choose_ready(&r,&c); assert(c.next==fetch && c.effective==9);
    assert(number(fetch->spec,"priority",0)==-10);
    Task *reviewer=lookup(&r,"reviewer");
    assert(control(&r,reviewer,"pause",0,e));
    choose_ready(&r,&c); assert(c.next==batch);
    assert(control(&r,reviewer,"resume",0,e));
    /* The oldest continuously ready task outranks a fresh handoff. */
    batch->ready=now()-2;
    lookup(&r,"batch-2")->ready=now()-3;
    choose_ready(&r,&c); assert(c.aged && EQ(c.next->id,"batch-2"));
    J *snap=snapshot(&r);
    free_run(&r);
    assert(init_run(&r,&p,wf,opts,NULL,e) && restore_run(&r,snap,e));
    choose_ready(&r,&c); assert(c.aged && EQ(c.next->id,"batch-2"));
    lookup(&r,"batch-1")->ready=lookup(&r,"batch-2")->ready=now();
    lead=lookup(&r,"lead"); fetch=lookup(&r,"fetch");
    choose_ready(&r,&c);
    assert(c.next==fetch && c.effective==9 && number(fetch->spec,"priority",0)==-10);
    assert(control(&r,lead,"kill",0,e));
    choose_ready(&r,&c); assert(c.next!=fetch && !c.via[fetch->index]);
    free_run(&r); pool_free(&p); drop(wf); drop(opts); drop(snap);
}

/* Two donors share a producer. Recompute the strongest live path after
 * each change, without accumulating bonus points per incoming edge. */
static void diamond(void) {
    Pool p; Run r; Choice c; Error e={0};
    pool_init(&p,1,192,1);
    J *wf=parse("{\"tasks\":["
        "{\"id\":\"a\",\"op\":\"sleep\",\"priority\":10,\"deps\":[\"x\",\"y\"]},"
        "{\"id\":\"b\",\"op\":\"sleep\",\"priority\":8,\"deps\":[\"y\"]},"
        "{\"id\":\"x\",\"op\":\"sleep\",\"priority\":-10,\"deps\":[\"work\"]},"
        "{\"id\":\"y\",\"op\":\"sleep\",\"priority\":-10,\"deps\":[\"work\"]},"
        "{\"id\":\"work\",\"op\":\"sleep\",\"priority\":-9},"
        "{\"id\":\"other\",\"op\":\"sleep\",\"priority\":5}]}"), *opts=options();
    assert(init_run(&r,&p,wf,opts,NULL,e));
    Task *work=lookup(&r,"work"), *other=lookup(&r,"other");
    change(&r,work,READY,NULL); change(&r,other,READY,NULL);
    choose_ready(&r,&c);
    assert(c.next==work && c.effective==10 && c.baseline==other);
    assert(control(&r,lookup(&r,"a"),"kill",0,e));
    choose_ready(&r,&c); assert(c.next==work && c.effective==8);
    assert(control(&r,lookup(&r,"b"),"kill",0,e));
    choose_ready(&r,&c); assert(c.next==other && !c.via[work->index]);
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
}

static void messages(void) {
    Pool p; Run r; Choice c; Error e={0};
    pool_init(&p,1,192,1);
    J *wf=load("examples/priority_review.json"), *opts=options();
    J *recv=at(get(get(at(get(wf,"tasks"),0),"args"),"steps"),0);
    cJSON_DeleteItemFromObjectCaseSensitive(recv,"from");
    /* Without a sender filter the other members still only send to reviewer. */
    assert(init_run(&r,&p,wf,opts,NULL,e) && !tick(&r));
    Task *lead=lookup(&r,"lead"), *sources[16];
    assert(peer_sources(&r,lead,sources)==1 && EQ(sources[0]->id,"reviewer"));
    choose_ready(&r,&c); assert(EQ(c.next->id,"fetch") && c.effective==10);
    add(r.mail,D("channel",S("audit"),"to",S("lead"),"sender",S("reviewer"),"value",S("approved")));
    choose_ready(&r,&c); assert(EQ(c.next->id,"batch-1"));
    free_run(&r); drop(wf);
    /* A receive cycle with two valid future sends cannot donate outside the
     * cycle, invent a message or cause a busy loop. */
    wf=load("examples/peer_review.json");
    J *tasks=get(wf,"tasks");
    cJSON_DeleteItemFromArray(get(get(at(tasks,0),"args"),"steps"),0);
    put(at(tasks,0),"priority",N(10)); put(at(tasks,1),"priority",N(8));
    add(tasks,D("id",S("independent"),"op",S("sleep")));
    put(opts,"peer_wait",S("always"));
    assert(init_run(&r,&p,wf,opts,NULL,e) && !tick(&r) && !tick(&r));
    assert(!p.busy && !len(r.mail));
    choose_ready(&r,&c); assert(EQ(c.next->id,"independent") && c.effective==0);
    assert(!c.via[0] && c.via[1]==r.tasks[0]);
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
}

static void full_chain(void) {
    Pool p; Run r; Choice c; Error e={0};
    pool_init(&p,1,192,1);
    J *tasks=ARR(), *wf=D("tasks",tasks), *opts=options();
    char previous[32]={0};
    for (int i=0;i<MAX_TASKS;i++) {
        J *deps=ARR();
        if (i) add(deps,S(previous));
        snprintf(previous,sizeof previous,"step-%d",i);
        add(tasks,D("id",S(previous),"op",S("sleep"),"deps",deps,"priority",N(i==MAX_TASKS-1?10:-10)));
    }
    assert(init_run(&r,&p,wf,opts,NULL,e));
    change(&r,r.tasks[0],READY,NULL); choose_ready(&r,&c);
    J *row=OBJ(); explain_choice(&c,row);
    assert(c.next==r.tasks[0] && c.effective==10 && len(get(row,"inheritance_path"))==MAX_TASKS);
    drop(row); free_run(&r); pool_free(&p); drop(wf); drop(opts);
}
int main(void) {
    for (int i=0;i<4;i++) replay(i&1,i&2);
    donation_lifetime(); diamond(); messages(); full_chain();
    puts("PASS priority inheritance, reordered inputs, capacity, aging, recovery, cycles and 1024-task path");
}
