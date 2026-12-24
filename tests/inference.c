#include "agentos.h"
#include <assert.h>

static const char *pair="http://one.invalid,http://two.invalid";
static J *backend(Pool *p,int i) {
    J *s=inference_status(p);
    J *out=copy(at(get(s,"backends"),i));
    drop(s); return out;
}
static void settings(void) {
    Pool p;
    pool_init(&p,3,512,3);
    assert(inference_configure(&p,NULL,NULL,NULL) && p.backend_count==1 && !backend_url(&p,0));
    J *b=backend(&p,0);
    assert(number(b,"slots",0)==3 && cJSON_IsNull(get(b,"kv_capacity")));
    drop(b);
    assert(inference_configure(&p," http://one.invalid/ , https://two.invalid/ ",NULL,"last"));
    assert(EQ(backend_url(&p,1),"https://two.invalid") && !backend_url(&p,-1));
    assert(!inference_configure(&p,"http://x,",NULL,NULL));
    assert(!inference_configure(&p,"http://x/,http://x",NULL,NULL));
    assert(!inference_configure(&p,"http://user@x",NULL,NULL));
    assert(!inference_configure(&p,pair,NULL,"bogus"));
    const char *bad[]={"[]","{}","[{}]","[{},null]","[{\"slots\":0},{}]","[{\"slots\":1.2},{}]",
        "[{},{\"kv_tokens\":-1}]","[{}, {\"kv_tokens\":0}]","[{\"url\":\"untrusted\"},{}]",NULL};
    for (int i=0;bad[i];i++) assert(!inference_configure(&p,pair,bad[i],NULL));
    assert(p.history==1 && p.backend_count==2 && EQ(backend_url(&p,0),"http://one.invalid"));
    pool_free(&p);
}
static void paired(const char *mode,const char *order,int hits,int changes) {
    Pool p; Run r; Error e={0};
    pool_init(&p,1,512,1);
    assert(inference_configure(&p,pair,"[{\"kv_tokens\":512},{\"kv_tokens\":512}]",mode));
    J *wf=load("examples/inference_review.json"),*opts=D("policy",S("adaptive"),"durable",B(true));
    assert(init_run(&r,&p,wf,opts,NULL,e));
    while (!tick(&r)) { assert(now()-r.started<10 && p.models<=1); delay_ms(1); }
    int k=0,matched=0,affinity=0;
    EACH(ev,r.pending) {
        assert(!EQ(str(ev,"event"),"model_usage"));
        if (!EQ(str(ev,"event"),"dispatch")) continue;
        J *info=get(ev,"inference");
        assert(k<7 && number(info,"backend",-1)==order[k++]-'0');
        assert(number(info,"kv_estimate",0)==number(info,"kv_reserved",-1));
        assert(number(info,"kv_reserved",0)<=512 && number(info,"active",0)==1);
        matched+=number(info,"prefix_bytes",0)>0; affinity+=flag(info,"affinity");
        assert(EQ(str(info,"routing"),mode));
    }
    assert(k==7 && matched==hits && affinity==changes && !p.busy && !p.models);
    J *status=inference_status(&p);
    EACH(b,get(status,"backends")) {
        assert(!number(b,"active",1) && !number(b,"kv_reserved",1));
        assert(cJSON_IsNull(get(b,"cache_hit_ratio")));
    }
    char *raw=encode(status);
    assert(!strstr(raw,"invalid") && !strstr(raw,"hash"));
    free(raw); drop(status);
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
}
static void admission(void) {
    Pool p; Run r; Error e={0};
    pool_init(&p,4,512,4);
    assert(inference_configure(&p,NULL,"[{\"slots\":3,\"kv_tokens\":256}]",NULL));
    J *wf=parse("{\"tasks\":[{\"op\":\"read_context\",\"id\":\"a\",\"resource\":\"model\"},"
        "{\"op\":\"read_context\",\"id\":\"b\",\"resource\":\"model\"},"
        "{\"op\":\"read_context\",\"id\":\"c\",\"resource\":\"model\"},"
        "{\"op\":\"model\",\"id\":\"huge\",\"args\":{\"goal\":\"x\"},\"retries\":3}]}");
    J *opts=OBJ();
    assert(init_run(&r,&p,wf,opts,NULL,e));
    Task *a=r.tasks[0],*b=r.tasks[1],*c=r.tasks[2];
    assert(route(&r,a,true) && !route(&r,a,true) && route(&r,b,true));
    assert(EQ(blocked_by(&r,c,NULL),"kv_capacity") && !route(&r,c,true));
    for (int i=0;i<50;i++) assert(admits(&r,c,a) && !admits(&r,c,NULL));
    J *row=backend(&p,0);
    assert(number(row,"kv_reserved",0)==256 && number(row,"active",0)==2);
    drop(row);
    assert(route(&r,a,false) && route(&r,a,false) && route(&r,b,false));
    assert(!tick(&r) && r.tasks[3]->state==FAILED && !r.tasks[3]->attempts);
    assert(strstr(r.tasks[3]->error,"KV budget"));
    while (!tick(&r)) { assert(now()-r.started<8); delay_ms(1); }
    assert(a->state==SUCCEEDED && b->state==SUCCEEDED && c->state==SUCCEEDED);
    free_run(&r);
    put(get(at(get(wf,"tasks"),3),"args"),"max_output_tokens",N(0));
    assert(!init_run(&r,&p,wf,opts,NULL,e));
    put(get(at(get(wf,"tasks"),3),"args"),"max_output_tokens",N(32));
    assert(init_run(&r,&p,wf,opts,NULL,e) && inference_prepare(&p,r.tasks[3]));
    free_run(&r); pool_free(&p); drop(opts); drop(wf);
}
static void history(void) {
    Pool p; Run r; Error e={0};
    pool_init(&p,4,512,4);
    J *wf=parse("{\"context\":[\"shared text\"],\"tasks\":["
        "{\"id\":\"a\",\"op\":\"model\",\"args\":{\"goal\":\"first\"}},"
        "{\"id\":\"b\",\"op\":\"model\",\"args\":{\"goal\":\"second\"}},"
        "{\"id\":\"window\",\"op\":\"model\",\"context_windows\":{\"0\":[1,4]},\"args\":{\"goal\":\"different\"}},"
        "{\"id\":\"summary\",\"op\":\"context_summary\",\"args\":{\"goal\":\"another template\"}}]}");
    J *opts=OBJ();
    assert(inference_configure(&p,pair,"[{\"slots\":2},{\"slots\":2}]",NULL));
    assert(init_run(&r,&p,wf,opts,NULL,e));
    Task *a=r.tasks[0],*b=r.tasks[1],*w=r.tasks[2],*s=r.tasks[3];
    assert(route(&r,a,true) && !a->prefix_bytes && route(&r,a,false)); /* failure */
    assert(route(&r,b,true) && !b->prefix_bytes && b->backend==1);
    b->result=OBJ(); assert(route(&r,b,false));
    assert(route(&r,w,true) && !w->prefix_bytes && route(&r,w,false));
    assert(route(&r,s,true) && !s->prefix_bytes && route(&r,s,false));
    assert(route(&r,a,true) && a->backend==1 && a->prefix_bytes==11 && a->affinity);
    /* Half-loaded warm backend loses to idle backend. */
    assert(route(&r,b,true) && b->backend==0 && !b->prefix_bytes);
    assert(route(&r,b,false) && route(&r,a,false));
    free_run(&r); drop(wf);
    assert(inference_configure(&p,NULL,NULL,NULL));
    wf=load("examples/inference_review.json");
    assert(init_run(&r,&p,wf,opts,NULL,e));
    a=r.tasks[0]; a->result=OBJ();
    assert(route(&r,a,true) && route(&r,a,false));
    for (int i=0;i<8;i++) {
        char k[8]; snprintf(k,sizeof k,"k%d",i);
        J *x=D("context",ARR(),"tasks",ARR());
        add(get(x,"context"),S(k));
        add(get(x,"tasks"),D("op",S("read_context"),"resource",S("model"),"id",S("t")));
        Run other; assert(init_run(&other,&p,x,opts,NULL,e));
        Task *t=other.tasks[0]; t->result=OBJ();
        assert(route(&other,t,true) && route(&other,t,false));
        free_run(&other); drop(x);
    }
    assert(route(&r,a,true) && !a->prefix_bytes && route(&r,a,false));
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
}
/* Use cooperative peers to hold a model reservation across ticks on
 * every platform, without contacting a model or relying on process timing. */
static void lifecycle(void) {
    Pool p; Run r,other; Error e={0};
    pool_init(&p,2,256,2);
    assert(inference_configure(&p,NULL,"[{\"slots\":2,\"kv_tokens\":128}]",NULL));
    J *wf=load("examples/peer_review.json"),*opts=D("policy",S("adaptive"),"durable",B(true),"memory_pressure",N(100));
    EACH(spec,get(wf,"tasks")) put(spec,"resource",S("model"));
    assert(init_run(&r,&p,wf,opts,NULL,e) && init_run(&other,&p,wf,opts,NULL,e));
    assert(!tick(&r) && p.models==1 && p.busy==1);
    J *snap=snapshot(&r);
    assert(control(&r,r.tasks[0],"pause",0,e));
    assert(!tick(&other) && !other.active && EQ(other.tasks[0]->wait_reason,"kv_capacity"));
    assert(!inference_configure(&p,pair,NULL,NULL));
    assert(control(&r,r.tasks[0],"kill",0,e) && !p.models);
    assert(!tick(&other) && other.models==1);
    cancel_run(&other,"test cancellation");
    assert(!p.models && !p.busy && !p.reserved);
    J *row=backend(&p,0);
    assert(!number(row,"active",1) && !number(row,"kv_reserved",1));
    drop(row); free_run(&other); free_run(&r); pool_free(&p);
    pool_init(&p,2,256,2);
    assert(inference_configure(&p,NULL,"[{\"slots\":2,\"kv_tokens\":128}]",NULL));
    assert(init_run(&r,&p,wf,opts,NULL,e) && restore_run(&r,snap,e));
    drop(snap);
    assert(!p.models && r.tasks[0]->backend<0 && !r.tasks[0]->kv_estimate);
    while (!tick(&r)) { assert(now()-r.started<4 && p.models<=1); delay_ms(1); }
    assert(!p.models && r.tasks[0]->state==SUCCEEDED && r.tasks[1]->state==SUCCEEDED);
    int yielded=0;
    EACH(ev,r.pending) if (EQ(str(ev,"event"),"peer_yield") && EQ(str(ev,"reason"),"kv_capacity")) yielded++;
    assert(yielded>0);
    free_run(&r); pool_free(&p); drop(opts); drop(wf);
}
static void feedback(void) {
    Pool p; Run r; Error e={0};
    pool_init(&p,4,512,4);
    assert(inference_configure(&p,NULL,NULL,NULL));
    J *wf=load("examples/inference_review.json"), *opts=OBJ();
    assert(init_run(&r,&p,wf,opts,NULL,e));
    Task *a=r.tasks[0],*b=r.tasks[1];
    assert(route(&r,a,true) && route(&r,b,true));
    J *usage=D("http_status",N(429));
    inference_feedback(&r,a,usage); assert(number(usage,"backend_limit",0)==2);
    put(usage,"http_status",N(503)); inference_feedback(&r,b,usage);
    assert(number(usage,"backend_limit",0)==2 && number(usage,"cooldown_ms",0)>0);
    assert(route(&r,a,false) && route(&r,b,false));
    assert(EQ(blocked_by(&r,b,NULL),"backend_cooldown"));
    delay_ms(1100);
    assert(route(&r,a,true));
    drop(usage);
    const char *samples[]={"{\"prompt_tokens\":10,\"prompt_tokens_details\":{\"cached_tokens\":8},\"private\":\"ignore\"}",
        "{\"prompt_tokens\":30,\"prompt_cache_hit_tokens\":0}",
        "{\"prompt_tokens\":40,\"cached_tokens\":80}","{\"prompt_tokens\":50}",NULL};
    for (int i=0;samples[i];i++) {
        J *raw=parse(samples[i]); usage=model_metrics(raw); drop(raw);
        assert(!get(usage,"private") && (i<2?isnum(get(usage,"cached_tokens")):cJSON_IsNull(get(usage,"cached_tokens"))));
        put(usage,"http_status",N(200));
        inference_feedback(&r,a,usage);
        assert(number(usage,"backend_limit",0)==3);
        drop(usage);
    }
    assert(route(&r,a,false));
    J *row=backend(&p,0);
    assert(number(row,"overloads",0)==2 && number(row,"cache_hit_ratio",0)==.2);
    assert(number(row,"measured_prompt_tokens",0)==40 && !number(row,"kv_reserved",1));
    drop(row);
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
}
int main(void) {
    settings(); admission(); history(); lifecycle(); feedback();
    paired("off","0101010",1,0);
    paired("last","0011010",3,1);
    paired("on","0011011",4,2);
    puts("PASS inference capacity, reservations, load, prefix history, backoff, cache accounting and three-way ablation");
    return 0;
}
