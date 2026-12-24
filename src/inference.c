#include "agentos.h"
#include <math.h>

#define MAX_BACKENDS 64
#define HISTORY 8
#define TTL_SECONDS 60
#define LOAD_SLACK .25

/* Only metadata survives a request. The backend owns all KV tensors. */
typedef struct { char hash[65]; size_t off,size; } Part;
typedef struct {
    double when;
    int kind,count;
    Part parts[];
} Prefix;
typedef struct Backend {
    char *url;
    int slots,limit,used;
    uint64_t capacity,reserved,grants,affinities,overloads,prompt,cached;
    double cooldown,recover;
    Prefix *recent[HISTORY];
} Backend;

void pool_free(Pool *p) {
    for (int i=0;i<p->backend_count;i++) {
        Backend *b=&p->backends[i];
        for (int j=0;j<HISTORY;j++) free(b->recent[j]);
        free(b->url);
    }
    free(p->backends);
    p->backends=NULL; p->backend_count=0;
}

/* Configuration is owned by the operator. A workflow cannot select an
 * endpoint or override its physical capacity. Commit only after validation. */
bool inference_configure(Pool *p,const char *urls,const char *capacity,const char *mode) {
    if (p->models || (mode && !one_of(mode,"off last on"))) return false;
    for (int i=0;i<p->backend_count;i++) if (p->backends[i].used) return false;
    bool explicit_urls=urls && *urls;
    int n=1;
    if (explicit_urls) for (const char *s=urls;*s;s++) if (*s==',' && ++n>MAX_BACKENDS) return false;
    J *limits=capacity?parse(capacity):NULL;
    if (capacity && (!isarr(limits) || len(limits)!=n)) { drop(limits); return false; }
    Backend *list=calloc((size_t)n,sizeof *list);
    if (!list) { drop(limits); return false; }
    const char *cursor=urls;
    for (int i=0;i<n;i++) {
        Backend *b=&list[i];
        J *spec=at(limits,i);
        if (spec) {
            if (!isobj(spec)) goto bad;
            EACH(v,spec) if (!one_of(v->string,"slots kv_tokens") ||
                !integer(v,1,EQ(v->string,"slots")?1024:INT_MAX)) goto bad;
        }
        b->slots=b->limit=(int)number(spec,"slots",explicit_urls?1:p->slots);
        b->capacity=(uint64_t)number(spec,"kv_tokens",0);
        if (!explicit_urls) continue;
        cursor+=strspn(cursor," \t");
        size_t width=strcspn(cursor,","),end=width;
        while (end && strchr(" \t/",cursor[end-1])) end--;
        b->url=format("%.*s",(int)end,cursor);
        if (!b->url || (strncmp(b->url,"http://",7) && strncmp(b->url,"https://",8)) ||
            strpbrk(b->url,"@?#\r\n \t")) goto bad;
        for (int j=0;j<i;j++) if (EQ(b->url,list[j].url)) goto bad;
        cursor+=width+(i+1<n);
    }
    drop(limits);
    pool_free(p);
    p->backends=list; p->backend_count=n;
    p->history=mode && EQ(mode,"off")?0:mode && EQ(mode,"last")?1:HISTORY;
    return true;
bad:
    for (int i=0;i<n;i++) free(list[i].url);
    free(list); drop(limits);
    return false;
}
void pool_init(Pool *p,int workers,int memory,int slots) {
    *p=(Pool){.workers=workers,.memory=memory,.slots=slots,.limit=workers,.free_mib=-1,
              .events=-1,.reason="capacity"};
    inference_configure(p,getenv("AGENTOS_MODEL_BACKENDS"),getenv("AGENTOS_MODEL_CAPACITY"),
                        getenv("AGENTOS_KV_ROUTING"));
}
const char *backend_url(Pool *p,int i) {
    return i>=0 && i<p->backend_count?p->backends[i].url:NULL;
}
static const char *routing(Pool *p) { return !p->history?"off":p->history==1?"last":"on"; }

/* A scheduling estimate, independent of accounting from provider usage.
 * Never discount a reservation based on speculative prefix reuse. */
static uint64_t encoded_bytes(J *v) {
    if (!v) return 0;
    char *s=encode(v);
    uint64_t n=s?strlen(s):MAX_PAYLOAD;
    free(s); return n;
}
static uint64_t estimate(Task *t) {
    uint64_t bytes=0,output=0;
    for (int i=0;i<t->ctx.count;i++) bytes+=t->ctx.item[i].size;
    if (one_of(t->op,MODEL_OPS)) {
        J *a=get(t->spec,"args");
        bytes+=encoded_bytes(a);
        if (one_of(t->op,"model repository_propose"))
            for (int i=0;i<t->ndeps;i++) bytes+=encoded_bytes(t->deps[i]->result);
        if (flag(a,"branch_report") && t->parent)
            bytes+=strlen(str(get(t->parent->spec,"args"),"goal"));
        output=(uint64_t)number(a,"max_output_tokens",2048);
    }
    return 128+(bytes+2)/3+output;
}
bool inference_prepare(Pool *p,Task *t) {
    t->kv_estimate=estimate(t);
    for (int i=0;i<p->backend_count;i++)
        if (!p->backends[i].capacity || t->kv_estimate<=p->backends[i].capacity) return true;
    return false;
}
static const char *limited(Backend *b,uint64_t request,Task *yield,double when) {
    if (b->capacity && request>b->capacity) return "kv_capacity";
    if (when<b->cooldown) return "backend_cooldown";
    if (b->used-(yield!=NULL)>=b->limit) return "backend";
    uint64_t reserved=b->reserved-(yield?yield->kv_estimate:0);
    if (b->capacity && reserved+request>b->capacity) return "kv_capacity";
    return NULL;
}
const char *inference_limit(Pool *p,Task *t,Task *yield) {
    double when=now();
    uint64_t cost=t->kv_estimate?t->kv_estimate:estimate(t);
    bool eligible=false,waiting_slot=false,waiting_kv=false;
    for (int i=0;i<p->backend_count;i++) {
        Backend *b=&p->backends[i];
        if (b->capacity && cost>b->capacity) continue;
        const char *why=limited(b,cost,yield && yield->backend==i?yield:NULL,when);
        if (!why) return NULL;
        eligible=true;
        if (EQ(why,"backend")) waiting_slot=true;
        if (EQ(why,"kv_capacity")) waiting_kv=true;
    }
    if (waiting_kv || !eligible) return "kv_capacity";
    return waiting_slot?"backend":"backend_cooldown";
}

/* Mirror the system prompt families in model_job. Repository prompts put
 * dependency text first, so matching the task's context would be incorrect. */
static int family(Task *t) {
    J *args=get(t->spec,"args");
    if (EQ(t->op,"model")) return flag(args,"summarize")?3:flag(args,"branch_report")?2:1;
    if (EQ(t->op,"delegate")) return 4;
    if (EQ(t->op,"context_summary")) return 5;
    if (EQ(t->op,"read_context")) return 6; /* Offline routing fixture only. */
    return 0;
}
static int common(Prefix *h,Task *t) {
    if (h->kind!=family(t)) return 0;
    int i=0;
    while (i<h->count && i<t->ctx.count) {
        Slice v=t->ctx.item[i];
        Part *k=&h->parts[i];
        if (k->off!=v.off || k->size!=v.size || !EQ(k->hash,block_key(v.block))) break;
        i++;
    }
    return i;
}
static void remember(Backend *b,Task *t,double when) {
    int kind=family(t),n=t->ctx.count;
    if (!kind || !n || !t->result) return;
    int last=HISTORY-1;
    for (int i=0;i<HISTORY && b->recent[i];i++)
        if (b->recent[i]->count==n && common(b->recent[i],t)==n) { last=i; break; }
    Prefix *h=malloc(sizeof *h+(size_t)n*sizeof(Part));
    if (!h) return;
    h->kind=kind; h->count=n; h->when=when;
    for (int i=0;i<n;i++) {
        Slice v=t->ctx.item[i];
        h->parts[i].off=v.off; h->parts[i].size=v.size;
        memcpy(h->parts[i].hash,block_key(v.block),65);
    }
    free(b->recent[last]);
    memmove(b->recent+1,b->recent,(size_t)last*sizeof h);
    b->recent[0]=h;
}
static uint64_t matched(Backend *b,Task *t,int depth,double when) {
    int blocks=0;
    for (int i=0;i<depth && b->recent[i];i++) {
        if (when-b->recent[i]->when>=TTL_SECONDS) break;
        int n=common(b->recent[i],t);
        if (n>blocks) blocks=n;
    }
    uint64_t bytes=0;
    for (int i=0;i<blocks;i++) bytes+=t->ctx.item[i].size;
    return bytes;
}

/* Compare against the least-loaded alternative on this same snapshot.
 * A warm backend can win only within 25 percentage points of that load. */
bool route(Run *r,Task *t,bool acquire) {
    Pool *p=r->pool;
    double when=now();
    if (!t->model) return true;
    if (!acquire) {
        if (t->backend<0) return true;
        Backend *b=&p->backends[t->backend];
        b->used--; b->reserved-=t->kv_estimate;
        remember(b,t,when);
        t->backend=-1;
        return true;
    }
    if (t->backend>=0 || (!t->kv_estimate && !inference_prepare(p,t))) return false;
    double load[MAX_BACKENDS];
    int base=-1;
    for (int i=0;i<p->backend_count;i++) {
        Backend *b=&p->backends[i];
        if (limited(b,t->kv_estimate,NULL,when)) { load[i]=INFINITY; continue; }
        load[i]=fmax((double)b->used/b->limit,b->capacity?(double)b->reserved/b->capacity:0);
        if (base<0 || load[i]<load[base] ||
            (load[i]==load[base] && b->grants<p->backends[base].grants)) base=i;
    }
    if (base<0) return false;
    int best=base;
    uint64_t score=matched(&p->backends[best],t,p->history,when);
    for (int i=0;i<p->backend_count;i++) {
        if (i==base || load[i]>load[base]+LOAD_SLACK) continue;
        uint64_t bytes=matched(&p->backends[i],t,p->history,when);
        if (bytes>score || (bytes==score && (load[i]<load[best] ||
            (load[i]==load[best] && p->backends[i].grants<p->backends[best].grants)))) {
            best=i; score=bytes;
        }
    }
    Backend *b=&p->backends[best];
    t->backend=best; t->affinity=best!=base;
    /* Keep the measurement window identical in all ablations. */
    t->prefix_bytes=matched(b,t,HISTORY,when);
    b->used++; b->reserved+=t->kv_estimate;
    b->grants++; b->affinities+=t->affinity;
    return true;
}
static J *capacity_info(Backend *b,int i) {
    return D("backend",N(i),"active",N(b->used),"limit",N(b->limit),"slots",N(b->slots),
             "kv_reserved",N(b->reserved),"kv_capacity",b->capacity?N(b->capacity):NIL());
}
J *route_info(Pool *p,Task *t) {
    J *row=capacity_info(&p->backends[t->backend],t->backend);
    put(row,"routing",S(routing(p))); put(row,"kv_estimate",N(t->kv_estimate));
    put(row,"prefix_bytes",N(t->prefix_bytes)); put(row,"affinity",B(t->affinity));
    return row;
}
J *inference_status(Pool *p) {
    J *items=ARR();
    double when=now();
    for (int i=0;i<p->backend_count;i++) {
        Backend *b=&p->backends[i];
        J *row=capacity_info(b,i);
        put(row,"dispatches",N(b->grants)); put(row,"affinity_routes",N(b->affinities));
        put(row,"overloads",N(b->overloads));
        put(row,"cooldown_ms",N(ceil(fmax(0,b->cooldown-when)*1000)));
        put(row,"measured_prompt_tokens",N(b->prompt));
        put(row,"cached_tokens",b->prompt?N(b->cached):NIL());
        put(row,"cache_hit_ratio",b->prompt?N((double)b->cached/b->prompt):NIL());
        add(items,row);
    }
    return D("routing",S(routing(p)),"active",N(p->models),"slots",N(p->slots),"backends",items);
}
void inference_feedback(Run *r,Task *t,J *usage) {
    if (t->backend<0) return;
    Backend *b=&r->pool->backends[t->backend];
    put(usage,"backend",N(t->backend));
    double status=number(usage,"http_status",0),when=now();
    if (status==429 || status==503) {
        b->overloads++;
        if (when>=b->cooldown && b->limit>1) b->limit/=2;
        b->cooldown=b->recover=when+1;
    } else if (status==200) {
        if (b->limit<b->slots && when>=b->recover) { b->limit++; b->recover=when+1; }
        if (integer(get(usage,"prompt_tokens"),1,INT_MAX) &&
            integer(get(usage,"cached_tokens"),0,number(usage,"prompt_tokens",0))) {
            b->prompt+=(uint64_t)number(usage,"prompt_tokens",0);
            b->cached+=(uint64_t)number(usage,"cached_tokens",0);
        }
    }
    put(usage,"backend_limit",N(b->limit));
    put(usage,"cooldown_ms",N(ceil(fmax(0,b->cooldown-when)*1000)));
}
