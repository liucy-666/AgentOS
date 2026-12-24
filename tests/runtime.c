#include "agentos.h"
#include <assert.h>
#include <math.h>

static J *drive(J *wf,J *opts,FILE *log) {
    Run r; Pool p; Error e={0};
    pool_init(&p,(int)number(opts,"workers",3),(int)number(opts,"memory_mib",288),1);
    bool ok=init_run(&r,&p,wf,opts,log,e);
    if (!ok) fprintf(stderr,"unexpected rejection: %s\n",e);
    assert(ok);
    while (!tick(&r)) { assert(now()-r.started<12); delay_ms(1); }
    J *out=summary(&r);
    assert(!p.busy && !p.reserved && !p.models && !r.blocks);
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
    return out;
}
static void rejects(const char *json) {
    Pool p; Run r; Error e={0};
    J *wf=parse(json), *o=OBJ();
    pool_init(&p,2,192,1);
    assert(!init_run(&r,&p,wf,o,NULL,e) && *e);
    pool_free(&p); drop(wf); drop(o);
}
static void validation(void) {
    rejects("{}");
    rejects("{\"tasks\":[{\"id\":\"a\",\"op\":\"spawn\"}]}");
    rejects("{\"tasks\":[{\"id\":\"a\",\"op\":\"sleep\",\"deps\":[\"a\"]}]}");
    rejects("{\"tasks\":[{\"id\":\"a\",\"op\":\"sleep\",\"memory_mib\":193}]}");
    rejects("{\"tasks\":[{\"id\":\"a\",\"op\":\"sleep\",\"timeout\":false}]}");
    rejects("{\"tasks\":[{\"id\":\"a\",\"op\":\"read_context\",\"context_indices\":[0]}]}");
    rejects("{\"tasks\":[{\"id\":\"a\",\"op\":\"peer_exchange\",\"args\":{\"steps\":[{\"action\":\"recv\",\"channel\":\"bad\"}]}}]}");
    rejects("{\"tasks\":[{\"id\":\"a\",\"op\":\"tool\",\"args\":{\"workspace\":\".\",\"argv\":[\"x\"]}}]}");
    assert(!parse("{\"a\":1,\"a\":2}") && !parse("\"\\u0000\"") && !parse("{} garbage"));
    J *wf=parse("{\"tasks\":[{\"id\":\"parent\",\"op\":\"spawn\",\"args\":{\"children\":["
        "{\"id\":\"a\",\"op\":\"sleep\",\"deps\":[\"b\"]},{\"id\":\"b\",\"op\":\"sleep\",\"deps\":[\"a\"]}]}}]}");
    J *out=drive(wf,OBJ(),NULL);
    assert(len(get(out,"states"))==1 && number(get(out,"counts"),"FAILED",0)==1);
    drop(out);
}
static void scenarios(void) {
    J *report=drive(load("examples/unicode_repair.json"),D("policy",S("aware")),NULL);
    J *states=get(report,"states");
    assert(number(get(report,"counts"),"SUCCEEDED",0)==9);
    assert(number(get(states,"audit"),"attempts",0)==2);
    assert(!flag(get(get(states,"verify"),"result"),"passed"));
    assert(flag(get(get(states,"verify-repair"),"result"),"passed"));
    assert(strstr(str(get(get(states,"integrate"),"result"),"patch"),"fold(value, true)"));
    drop(report);
#ifndef _WIN32
    report=drive(load("examples/failure_isolation.json"),OBJ(),NULL);
    J *counts=get(report,"counts");
    assert(number(counts,"SUCCEEDED",0)==4 && number(counts,"FAILED",0)==3 && number(counts,"SKIPPED",0)==1);
    states=get(report,"states");
    assert(strstr(str(get(states,"deadline"),"error"),"timed out"));
    assert(flag(get(get(states,"memory-probe"),"result"),"allocation_denied"));
    assert(strstr(str(get(states,"cpu-probe"),"error"),"-9"));
    drop(report);
    report=drive(parse("{\"tasks\":[{\"id\":\"tool\",\"op\":\"sandbox\","
        "\"args\":{\"workspace\":\"examples\",\"argv\":[\"true\"]}}]}"),OBJ(),NULL);
    assert(strstr(str(get(get(report,"states"),"tool"),"error"),"requires delegated cgroup"));
    drop(report);
#endif
}
static void peers(void) {
    const char *modes[]={"always","on-demand",NULL};
    for (int i=0;modes[i];i++) {
        J *r=drive(load("examples/peer_review.json"),D("workers",N(1),"memory_mib",N(96),"peer_wait",S(modes[i])),NULL);
        assert(number(get(r,"counts"),"SUCCEEDED",0)==2);
        assert(number(get(get(r,"states"),"coder"),"attempts",0)==1);
        drop(r);
    }
    J *r=drive(load("examples/team_review.json"),D("workers",N(1),"policy",S("adaptive")),NULL);
    J *messages=get(get(get(get(r,"states"),"lead"),"result"),"received");
    assert(len(messages)==2 && EQ(str(at(messages,0),"sender"),"reviewer") && EQ(str(at(messages,1),"sender"),"tester"));
    drop(r);
    J *wf=load("examples/peer_review.json");
    put(at(get(get(at(get(wf,"tasks"),0),"args"),"steps"),1),"timeout",N(.06));
    put(at(get(get(at(get(wf,"tasks"),1),"args"),"steps"),2),"timeout",N(.06));
    r=drive(wf,D("workers",N(1),"peer_wait",S("block")),NULL);
    assert(number(get(r,"counts"),"FAILED",0)>0);
    drop(r);
    const char *policies[]={"adaptive","aware",NULL};
    for (int i=0;policies[i];i++) {
        r=drive(load("examples/peer_review.json"),D("workers",N(2),"memory_mib",N(192),
            "policy",S(policies[i]),"memory_pressure",N(0),"peer_wait",S("on-demand")),NULL);
        assert(number(get(r,"counts"),"SUCCEEDED",0)==2);
        drop(r);
    }
}
static void checkpoint(void) {
    Pool p; Run r; Error e={0};
    pool_init(&p,1,96,1);
    J *wf=load("examples/peer_review.json");
    J *opts=D("policy",S("adaptive"),"durable",B(true),"wall_seconds",N(10));
    assert(init_run(&r,&p,wf,opts,NULL,e));
    assert(!tick(&r) && len(r.mail)==1 && p.busy==1);
    Task *coder=lookup(&r,"coder");
    assert(coder->step==1 && coder->attempts==1);
    double wall=r.wall,deadline=coder->deadline;
    J *snap=snapshot(&r);
    char *data=encode(snap); drop(snap);
    free_run(&r);
    assert(!p.busy && !p.reserved);
    delay_ms(40);
    snap=parse(data); free(data);
    assert(init_run(&r,&p,wf,opts,NULL,e));
    assert(restore_run(&r,snap,e)); drop(snap);
    coder=lookup(&r,"coder");
    assert(fabs(r.wall-wall)<.015 && fabs(coder->deadline-deadline)<.015);
    while (!tick(&r)) { assert(now()-r.started<5); delay_ms(1); }
    Task *reviewer=lookup(&r,"reviewer");
    assert(coder->state==SUCCEEDED && reviewer->state==SUCCEEDED);
    assert(coder->attempts==1 && reviewer->attempts==1 && !len(r.mail));
    assert(len(coder->received)==1 && len(reviewer->received)==2);
    int sends=0;
    EACH(row,r.pending) if (EQ(str(row,"event"),"peer_send")) sends++;
    assert(sends==2 && !p.busy && !p.reserved);
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
}
static void context(void) {
    J *wf=parse("{\"context\":[\"0123456789\"],\"tasks\":[{\"id\":\"root\",\"op\":\"spawn\","
        "\"context_windows\":{\"0\":[2,7]},\"args\":{\"children\":[{\"id\":\"child\",\"op\":\"read_context\","
        "\"context_windows\":{\"0\":[1,3]}}]}}]}");
    J *out=drive(wf,OBJ(),NULL);
    char h[65]; assert(digest("34",2,h));
    J *hashes=get(get(get(get(out,"states"),"child"),"result"),"sha256");
    assert(EQ(text(at(hashes,0)),h)); drop(out);
    char *buf=malloc(200001); memset(buf,'x',200000); buf[200000]=0;
    wf=parse("{\"tasks\":[{\"id\":\"parent\",\"op\":\"spawn\",\"args\":{\"children\":[{\"id\":\"child\",\"op\":\"read_context\"}]}}]}");
    J *child=at(get(get(at(get(wf,"tasks"),0),"args"),"children"),0), *extra=ARR();
    add(extra,S(buf)); put(child,"append",extra); free(buf);
    out=drive(wf,OBJ(),NULL);
    assert(number(get(out,"counts"),"SUCCEEDED",0)==2);
    assert(number(get(out,"peak_context"),"stored_payload_bytes",200000)<200000);
    drop(out);
}
static void prefix_routing(void) {
    Pool p; Run r; Error e={0};
    pool_init(&p,2,192,2);
    drop(p.backends);
    p.backends=parse("[{\"url\":\"first\",\"prefix\":[]},{\"url\":\"second\",\"prefix\":[]}]");
    J *wf=parse("{\"context\":[\"shared\",\"special\"],\"tasks\":["
        "{\"id\":\"short\",\"op\":\"read_context\",\"resource\":\"model\",\"context_indices\":[0]},"
        "{\"id\":\"long\",\"op\":\"read_context\",\"resource\":\"model\"}]}");
    J *opts=OBJ();
    assert(init_run(&r,&p,wf,opts,NULL,e));
    Task *shorter=lookup(&r,"short"), *longer=lookup(&r,"long");
    route(&r,shorter,true); route(&r,longer,true);
    assert(shorter->backend==0 && longer->backend==1);
    shorter->result=OBJ(); longer->result=OBJ();
    route(&r,shorter,false); route(&r,longer,false);
    route(&r,longer,true);
    assert(longer->backend==1);
    route(&r,shorter,true);
    assert(shorter->backend==0 && !admits(&r,shorter,NULL));
    route(&r,shorter,false); route(&r,longer,false);
    assert(admits(&r,shorter,NULL));
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
}
static void plans(void) {
    Task t={.id="p",.spec=parse("{\"args\":{\"goal\":\"original\",\"tools\":{\"review\":{\"workspace\":\"/tmp\",\"argv\":[\"review\"]}}}}")};
    J *bad=parse("{\"branches\":[{\"tool\":\"review\",\"deps\":[],\"argv\":[\"other\"]}]}");
    J *reply=plan_reply(&t,bad,1);
    assert(get(reply,"error")); drop(bad); drop(reply);
    J *good=parse("{\"branches\":[{\"tool\":\"review\",\"deps\":[]},{\"goal\":\"follow up\",\"context\":[0],\"deps\":[0]}]}");
    reply=plan_reply(&t,good,1);
    assert(len(get(reply,"spawn"))==3);
    assert(EQ(str(at(get(reply,"spawn"),0),"op"),"tool"));
    drop(reply); drop(good); drop(t.spec);
}
int main(void) {
    validation(); scenarios(); peers(); checkpoint(); context(); prefix_routing(); plans();
    puts("PASS validation, atomic spawn, retries, limits, pressure, peer order, checkpoint recovery, context, prefix routing, planner authorization");
    return 0;
}
