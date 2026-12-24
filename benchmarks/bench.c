#include "trace.h"
#include <math.h>
#ifndef _WIN32
#include <sys/resource.h>
#endif

typedef struct {
    const char *suite,*dir,*policy,*wait,*workflow;
    int slots,mem,concurrency,repeat,trial;
    bool compress,inherit,explicit_inherit;
} Options;

/* Match a targeted yield to the first dispatch of that task while its
 * waiter is still waiting. Count only this workflow's intermediate grants. */
typedef struct { Task *waiter,*target; int start; } Handoff;
typedef struct {
    int n,dispatched;
    double waiting_since,reply_ms;
    Handoff pending[MAX_TASKS];
} Tracker;
typedef struct { int targets,matches,immediate,inherited,changed; long long bypasses; } ScheduleStats;

static void observe(Tracker *tr,ScheduleStats *totals,Run *r,J *ev) {
    const char *kind=str(ev,"event"), *id=str(ev,"id");
    if (EQ(kind,"peer_yield") && *str(ev,"target")) {
        Task *source=lookup(r,id), *dest=lookup(r,str(ev,"target"));
        if (source && dest && tr->n<MAX_TASKS) {
            tr->pending[tr->n++]=(Handoff){source,dest,tr->dispatched};
            totals->targets++;
        }
        return;
    }
    bool grant=EQ(kind,"dispatch");
    if (!grant && (!EQ(kind,"state") || EQ(str(ev,"state"),"WAITING_MESSAGE"))) return;
    for (int j=0;j<tr->n;) {
        Handoff *h=&tr->pending[j];
        if (grant && EQ(h->target->id,id)) {
            int gap=tr->dispatched-h->start;
            totals->matches++;
            totals->bypasses+=gap;
            if (!gap) totals->immediate++;
        } else if (grant || !EQ(h->waiter->id,id)) { j++; continue; }
        tr->pending[j]=tr->pending[--tr->n];
    }
    if (grant) {
        tr->dispatched++;
        if (get(ev,"inheritance_path")) totals->inherited++;
        if (get(ev,"without_inheritance")) totals->changed++;
    }
}

static J *shared_context(void) {
    J *wf=OBJ(), *common=ARR(),*tasks=ARR();
    char *s=malloc(MIB+1);
    const char *line="Test fixture: parse a Unicode label, trim whitespace, and normalize its case.\n";
    for (size_t i=0,n=strlen(line);i<MIB;i++) s[i]=line[i%n];
    s[MIB]=0;
    add(common,S(s));
    for (int i=0;i<8;i++) {
        size_t pos=0;
        for (int k=0;k<256;k++) pos+=(size_t)sprintf(s+pos,"Agent %d: private development notes.\n",i);
        char id[16]; snprintf(id,sizeof id,"reader-%d",i);
        J *append=ARR(); add(append,S(s));
        add(tasks,D("id",S(id),"op",S("read_context"),"append",append));
    }
    free(s); put(wf,"tasks",tasks); put(wf,"context",common);
    return wf;
}
static J *pressure_workload(void) {
    J *tasks=ARR();
    for (int i=0;i<12;i++) {
        char id[16]; snprintf(id,sizeof id,"probe-%d",i);
        add(tasks,D("id",S(id),"op",S("memory_probe"),"args",D("mib",N(12+i%4*4)),"memory_mib",N(96)));
    }
    return D("tasks",tasks);
}
static int cmp(const void *a,const void *b) {
    double x=*(const double *)a,y=*(const double *)b;
    return (x>y)-(x<y);
}
static J *percentile(double *values,int n,double q) {
    if (!n) return NIL();
    return N(values[(int)ceil(n*q)-1]);
}
static J *dataset(const Options *o) {
    bool retail=EQ(o->suite,"retail");
    if (!retail && !EQ(o->suite,"telecom")) {
        J *a=ARR(), *wf=EQ(o->suite,"context")?shared_context():EQ(o->suite,"pressure")?pressure_workload():
            load(o->workflow?o->workflow:EQ(o->suite,"priority")?"examples/priority_review.json":
            EQ(o->suite,"peer")?"examples/peer_review.json":
            EQ(o->suite,"repository")?"examples/repository_repair.json":"examples/unicode_repair.json");
        if (!wf) { drop(a); return NULL; }
        add(a,wf); return a;
    }
    char *path=format("%s/%s.json",o->dir,o->suite);
    J *rows=load(path); free(path);
    if (!isarr(rows) || (retail && !retail_init(o->dir))) { drop(rows); return NULL; }
    J *cases=ARR(), *ids=ARR();
    int expected=retail?115:50;
    for (int i=0;i<expected;i++) {
        J *row=NULL;
        if (retail) {
            EACH(x,rows) if (number(x,"trial",-1)==o->trial && number(x,"task_id",-1)==i) {
                if (row) goto bad;
                row=x;
            }
        } else {
            row=at(rows,i);
            if (len(rows)!=expected || !*str(row,"id") || index_of(ids,str(row,"id"))>=0) goto bad;
            add(ids,copy(get(row,"id")));
        }
        if (!row) goto bad;
        J *segments=retail?retail_segments(row):telecom_segments(row);
        J *wf=trace_workflow(segments);
        drop(segments);
        if (!wf) { fprintf(stderr,"invalid trace %d\n",i); goto bad; }
        add(cases,wf);
    }
    drop(ids); drop(rows); return cases;
bad:
    drop(rows); drop(ids); drop(cases); return NULL;
}
static int run(const Options *o) {
    J *cases=dataset(o);
    if (!cases) {
        fprintf(stderr,"no valid %s inputs in %s; run bash scripts/fetch-traces.sh first for external traces\n",o->suite,o->dir);
        retail_close(); return 2;
    }
    Pool p; pool_init(&p,o->slots,o->mem,o->slots);
    bool trace=one_of(o->suite,"telecom retail");
    if (trace) p.experiment=trace_job;
    J *opts=D("policy",S(o->policy),"no_compression",B(!o->compress),"durable",B(true));
    bool inherit=o->explicit_inherit?o->inherit:EQ(o->policy,"adaptive");
    put(opts,"priority_inheritance",B(inherit));
    if (o->wait) put(opts,"peer_wait",S(o->wait));
    const char *root=getenv("AGENTOS_CGROUP_ROOT");
    if (root && *root) {
        if (!group_valid(root)) { fprintf(stderr,"invalid cgroup root\n"); drop(opts); drop(cases); pool_free(&p); retail_close(); return 2; }
        put(opts,"cgroup_root",S(root));
    }
    int total=len(cases)*o->repeat;
    double *ms=calloc((size_t)total,sizeof *ms);
    bool priority=EQ(o->suite,"priority");
    double *replies=priority?calloc((size_t)total,sizeof *replies):NULL;
    int timed=0;
    Run *runs=calloc((size_t)o->concurrency,sizeof *runs);
    int *ids=calloc((size_t)o->concurrency,sizeof *ids);
    Tracker *trackers=calloc((size_t)o->concurrency,sizeof *trackers);
    ScheduleStats scheduling={0};
    int started=0,done=0,ok=0,delivered=0,yields=0,peak=0,launches=0,calls=0,checks=0,matches=0;
    double hit=0,prompt=0,stored=0,logical=0;
    double begin=now();
    int rc=0;
    if (!ms || !runs || !ids || !trackers || (priority && !replies)) { rc=2; goto cleanup; }
    while (done<total) {
        for (int c=0;c<o->concurrency;c++) {
            Run *r=&runs[c];
            Tracker *tr=&trackers[c];
            if (!r->tasks) {
                if (started>=total) continue;
                tr->n=tr->dispatched=0;
                tr->waiting_since=tr->reply_ms=-1;
                Error e={0}; ids[c]=started++;
                if (!init_run(r,&p,at(cases,ids[c]%len(cases)),opts,NULL,e)) {
                    fprintf(stderr,"benchmark: %s\n",e); rc=2; goto cleanup;
                }
            }
            bool finished=tick(r);
            if (p.busy>peak) peak=p.busy;
            EACH(ev,r->pending) {
                observe(tr,&scheduling,r,ev);
                const char *kind=str(ev,"event");
                /* The priority fixture has exactly one receive by lead. Its
                 * delay includes regaining a slot after the message arrives. */
                if (priority && EQ(str(ev,"id"),"lead")) {
                    if (EQ(kind,"peer_wait_start")) tr->waiting_since=number(ev,"elapsed_ms",-1);
                    if (EQ(kind,"peer_recv") && tr->waiting_since>=0)
                        tr->reply_ms=number(ev,"elapsed_ms",-1)-tr->waiting_since;
                }
                if (EQ(kind,"peer_recv")) delivered++;
                if (EQ(kind,"peer_yield")) yields++;
                if (EQ(kind,"worker_start")) launches++;
                if (EQ(kind,"model_usage")) {
                    hit+=number(ev,"cached_tokens",0); prompt+=number(ev,"prompt_tokens",0);
                }
                if (EQ(kind,"admission") && (number(ev,"active",0)>=number(ev,"limit",0) ||
                    number(ev,"limit",0)>o->slots)) { rc=1; goto cleanup; }
            }
            drop(r->pending); r->pending=ARR();
            if (!finished) continue;
            bool good=true;
            for (int i=0;i<r->count;i++) {
                Task *t=r->tasks[i];
                if (t->state!=SUCCEEDED || flag(t->result,"allocation_denied")) good=false;
            }
            if (good && trace) good=trace_check(r,&calls,&checks,&matches);
            double elapsed=(now()-r->started)*1000;
            if (good && priority && tr->reply_ms>=0) replies[timed++]=tr->reply_ms;
            if (good) ms[ok++]=elapsed;
            else {
                fprintf(stderr,"%s case %d failed\n",o->suite,ids[c]);
                for (int i=0;i<r->count;i++) if (*r->tasks[i]->error)
                    fprintf(stderr,"%s: %s\n",r->tasks[i]->id,r->tasks[i]->error);
            }
            stored=fmax(stored,number(r->peak,"stored_payload_bytes",0));
            logical=fmax(logical,number(r->peak,"logical_bytes_with_independent_copies",0));
            done++; free_run(r);
        }
        if (done<total) delay_ms(1);
    }
    double elapsed=fmax(now()-begin,.000001);
    qsort(ms,(size_t)ok,sizeof *ms,cmp);
    J *report=D("suite",S(o->suite),"policy",S(o->policy),"slots",N(o->slots),"memory_mib",N(o->mem),"compression",B(o->compress),
        "peer_wait",S(o->wait?o->wait:EQ(o->policy,"adaptive")?"on-demand":"block"),
        "concurrency",N(o->concurrency),"offered",N(total),"completed",N(ok),"failed",N(total-ok),
        "elapsed_s",N(elapsed),"throughput",N(ok/elapsed),"p50_ms",percentile(ms,ok,.5),
        "p95_ms",percentile(ms,ok,.95),"p99_ms",percentile(ms,ok,.99),"worker_launches",N(launches),
        "peak_slots",N(peak),"messages",N(delivered),"yields",N(yields),"logical_bytes",N(logical),
        "stored_bytes",N(stored),"cache_hit_ratio",prompt?N(hit/prompt):NIL());
    if (priority) {
        qsort(replies,(size_t)timed,sizeof *replies,cmp);
        put(report,"timed_replies",N(timed));
        put(report,"lead_wait_p50_ms",percentile(replies,timed,.5));
        put(report,"lead_wait_p95_ms",percentile(replies,timed,.95));
    }
    put(report,"priority_inheritance",B(inherit));
    put(report,"targeted_yields",N(scheduling.targets));
    put(report,"matched_handoffs",N(scheduling.matches));
    put(report,"immediate_handoffs",N(scheduling.immediate));
    put(report,"intervening_dispatches",N((double)scheduling.bypasses));
    put(report,"inherited_dispatches",N(scheduling.inherited));
    put(report,"changed_picks",N(scheduling.changed));
    if (trace) put(report,"calls",N(calls));
    if (EQ(o->suite,"telecom")) put(report,"assertions",N(checks));
    if (EQ(o->suite,"retail")) {
        put(report,"matching_states",N(matches));
        put(report,"trial",N(o->trial));
        if ((o->trial==0 || o->trial==1) && matches!=66*o->repeat) {
            fprintf(stderr,"retail state matches differ from the frozen reference count\n");
            rc=1;
        }
    }
    if (EQ(o->suite,"telecom") && (calls!=320*o->repeat || checks!=89*o->repeat)) rc=1;
    for (int sec=1;sec<=5;sec++) {
        int n=0;
        while (n<ok && ms[n]<=sec*1000) n++;
        char k[32]; snprintf(k,sizeof k,"within_%ds",sec); put(report,k,N(n));
    }
#ifndef _WIN32
    struct rusage ru;
    if (!getrusage(RUSAGE_CHILDREN,&ru)) {
        put(report,"child_cpu_s",N(ru.ru_utime.tv_sec+ru.ru_stime.tv_sec+(ru.ru_utime.tv_usec+ru.ru_stime.tv_usec)*1e-6));
        put(report,"max_child_rss_kib",N(ru.ru_maxrss));
    }
#endif
    print_json(stdout,report); drop(report);
    if (ok!=total) rc=1;
cleanup:
    if (runs) for (int c=0;c<o->concurrency;c++) free_run(&runs[c]);
    free(replies); free(trackers);
    free(ids); free(runs); free(ms); drop(cases); drop(opts); pool_free(&p); retail_close();
    return rc;
}
int main(int argc,char **argv) {
    if (argc<2 || EQ(argv[1],"--help")) {
        puts("agentbench context|peer|priority|pressure|repair|repository|workflow|telecom|retail [--file FILE]\n"
             "  [--data DIR] [--trial N] [--workers N] [--memory-mib N] [--policy fifo|aware|adaptive]\n"
             "  [--priority-inheritance on|off] [--peer-wait block|always|on-demand] [--repeat N] [--concurrency N] [--no-compression]");
        return argc<2?2:0;
    }
    Options o={.suite=argv[1],.dir="build/data",.policy="adaptive",.slots=2,.mem=512,
               .concurrency=1,.repeat=1,.compress=true};
    if (EQ(o.suite,"priority")) o.slots=1;
    if (!one_of(o.suite,"context peer priority pressure repair repository workflow telecom retail")) return 2;
    for (int i=2;i<argc;i++) {
        const char *k=argv[i];
        if (EQ(k,"--no-compression")) { o.compress=false; continue; }
        if (++i>=argc) return 2;
        const char *v=argv[i];
        if (EQ(k,"--data")) o.dir=v;
        else if (EQ(k,"--file")) o.workflow=v;
        else if (EQ(k,"--policy")) o.policy=v;
        else if (EQ(k,"--peer-wait")) o.wait=v;
        else if (EQ(k,"--priority-inheritance")) {
            if (o.explicit_inherit || !one_of(v,"on off")) return 2;
            o.explicit_inherit=true; o.inherit=EQ(v,"on");
        }
        else {
            double n;
            if (!optnum(v,EQ(k,"--trial")?0:1,EQ(k,"--memory-mib")?65536:128,true,&n)) return 2;
            if (EQ(k,"--workers")) o.slots=(int)n;
            else if (EQ(k,"--memory-mib")) o.mem=(int)n;
            else if (EQ(k,"--repeat")) o.repeat=(int)n;
            else if (EQ(k,"--concurrency")) o.concurrency=(int)n;
            else if (EQ(k,"--trial")) o.trial=(int)n;
            else return 2;
        }
    }
    if ((EQ(o.suite,"workflow") && !o.workflow) || (o.workflow && !EQ(o.suite,"workflow"))) return 2;
    return run(&o);
}
