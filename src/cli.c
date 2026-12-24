#include "agentos.h"
#include <errno.h>
#include <signal.h>
#include <math.h>
#ifndef _WIN32
#include <unistd.h>
#endif

static volatile sig_atomic_t interrupted;
static void on_stop(int sig) { interrupted=sig; }

J *make_goal(const char *goal,J *files,const char *manifest,int timeout,char *e) {
    J *ctx=ARR(), *args=D("goal",S(goal)), *tasks=ARR();
    size_t used=0;
    if (len(files)>128 || timeout<1 || timeout>600) { reject(e,"invalid goal limits"); goto bad; }
    EACH(v,files) {
        const char *path=text(v), *name=strrchr(path,'/');
        char *data=read_path(path,65536);
        if (!data || !utf8(data)) { free(data); reject(e,"expected UTF-8 context up to 64 KiB"); goto bad; }
        char *s=format("File: %s\n%s",name?name+1:path,data);
        free(data); used+=strlen(s);
        if (used>65536) { free(s); reject(e,"goal context exceeds 64 KiB"); goto bad; }
        add(ctx,S(s)); free(s);
    }
    if (manifest) {
        J *tools=load(manifest);
        if (!isobj(tools) || !len(tools)) { drop(tools); reject(e,"invalid tool manifest"); goto bad; }
        put(args,"tools",tools);
#ifndef _WIN32
        char dir[PATH_MAX];
        if (!realpath(manifest,dir)) { reject(e,"invalid manifest path"); goto bad; }
        *strrchr(dir,'/')=0;
        EACH(tool,tools) {
            const char *w=str(tool,"workspace");
            char *path=*w=='/'?format("%s",w):format("%s/%s",dir,w);
            char abs[PATH_MAX];
            bool ok=*w && realpath(path,abs);
            free(path);
            if (!ok) { reject(e,"tool workspace missing"); goto bad; }
            put(tool,"workspace",S(abs));
        }
#else
        reject(e,"tools require Linux"); goto bad;
#endif
    }
    add(tasks,D("id",S("planner"),"op",S("delegate"),"args",args,"timeout",N(timeout)));
    return D("context",ctx,"tasks",tasks);
bad:
    drop(ctx); drop(args); drop(tasks);
    return NULL;
}
void tree(J *agents,const char *parent,int depth) {
    if (depth>MAX_TASKS) return;
    EACH(t,agents) {
        if (!EQ(str(t,"parent"),parent)) continue;
        printf("%*s%s [%s]",depth*2,"",str(t,"id"),str(t,"state"));
        J *deps=get(t,"deps");
        if (len(deps)) {
            printf(" (deps: ");
            EACH(d,deps) printf("%s%s",text(d),d->next?", ":"");
            printf(")");
        }
        putchar('\n');
        tree(agents,str(t,"id"),depth+1);
    }
}
int query_log(const char *cmd,const char *file,const char *id) {
    J *tasks=OBJ(), *ctx=OBJ();
    int rc=0;
    FILE *f=fopen(file,"rb");
    if (!f) { drop(tasks); drop(ctx); return 2; }
    char *line=malloc(MAX_PAYLOAD+2);
    while (line && fgets(line,MAX_PAYLOAD+2,f)) {
        J *ev=parse(line);
        if (!ev) { if (!feof(f) || strchr(line,'\n')) rc=2; break; }
        const char *k=str(ev,"event"), *key=str(ev,"id");
        J *t=get(tasks,key);
        if (EQ(k,"spawn")) {
            J *new_task=copy(ev);
            put(new_task,"worker_exits",ARR());
            put(new_task,"dispatches",ARR());
            put(new_task,"decisions",ARR());
            put(tasks,key,new_task);
        } else if (EQ(k,"context")) { drop(ctx); ctx=copy(ev); }
        else if (t && EQ(k,"state")) {
            put(t,"state",copy(get(ev,"state"))); put(t,"attempt",copy(get(ev,"attempt")));
            put(t,"error",copy(get(ev,"error")));
            if (get(ev,"result")) put(t,"result",copy(get(ev,"result")));
        } else if (t && EQ(k,"dispatch")) {
            put(t,"dispatch_seq",copy(get(ev,"seq"))); add(get(t,"dispatches"),copy(ev));
        } else if (t && one_of(k,"wait_begin wait_change wait_end peer_yield")) {
            if (!EQ(k,"peer_yield")) {
                put(t,"wait_reason",EQ(k,"wait_end")?NIL():copy(get(ev,"reason")));
                put(t,"blocked_by",copy(get(ev,"blocked_by")));
            }
            add(get(t,"decisions"),copy(ev));
        } else if (t && EQ(k,"worker_start")) put(t,"pid",copy(get(ev,"pid")));
        else if (t && EQ(k,"worker_limits")) put(t,"limits",copy(get(ev,"limits")));
        else if (t && EQ(k,"worker_exit")) {
            put(t,"pid",NIL()); add(get(t,"worker_exits"),copy(ev));
        }
        drop(ev);
    }
    free(line); fclose(f);
    if (rc) fprintf(stderr,"invalid event log\n");
    else if (EQ(cmd,"pstree")) tree(tasks,"",0);
    else if (EQ(cmd,"context")) print_json(stdout,ctx);
    else if (EQ(cmd,"inspect")) {
        if (!id || !get(tasks,id)) rc=2;
        else print_json(stdout,get(tasks,id));
    } else {
        puts("ID                       STATE            ATTEMPT    PID");
        EACH(t,tasks) printf("%-24s %-16s %7d %6d\n",str(t,"id"),str(t,"state"),
            (int)number(t,"attempt",0),(int)number(t,"pid",0));
    }
    drop(tasks); drop(ctx);
    return rc;
}
bool optnum(const char *s,double lo,double hi,bool whole,double *out) {
    char *end=NULL;
    errno=0;
    double x=strtod(s,&end);
    if (errno || !*s || *end || !isfinite(x) || x<lo || x>hi || (whole && floor(x)!=x)) return false;
    *out=x; return true;
}
bool launch_option(J *o,const char *key,const char *value) {
    if (EQ(key,"--priority-inheritance")) {
        if (get(o,"priority_inheritance") || !one_of(value,"on off")) return false;
        put(o,"priority_inheritance",B(EQ(value,"on")));
        return true;
    }
    if (!one_of(key,"--policy --peer-wait --workers --model-slots --token-budget --wall-seconds --memory-mib --memory-pressure --per-workflow-workers --timeout --after")) return false;
    char name[40];
    snprintf(name,sizeof name,"%s",key+2);
    for (char *s=name;*s;s++) if (*s=='-') *s='_';
    if (EQ(name,"peer_wait") && get(o,name)) return false;
    if (one_of(name,"policy peer_wait")) put(o,name,S(value));
    else {
        bool percent=EQ(name,"memory_pressure");
        double n,lo=percent||EQ(name,"after")?0:EQ(name,"memory_mib")?32:1;
        double hi=percent?100:one_of(name,"workers model_slots per_workflow_workers")?1024:INT_MAX;
        if (!optnum(value,lo,hi,!percent,&n)) return false;
        put(o,name,N(n));
    }
    return true;
}
static void usage(void) {
    puts("agentos run WORKFLOW | goal TEXT [--context-file FILE ...] [--tools FILE] [--timeout N]\n"
         "  --workers N --memory-mib N --model-slots N --policy fifo|aware|adaptive --priority-inheritance on|off\n"
         "  --peer-wait block|always|on-demand --yield-on-receive --memory-pressure PERCENT\n"
         "  --cgroup-root PATH --events NEW_FILE --live --no-compression --token-budget N --wall-seconds N\n"
         "agentos doctor | ps LOG | pstree LOG | context LOG | inspect LOG ID");
}
int run_cli(int argc,char **argv) {
    if (argc<2 || EQ(argv[1],"--help")) { usage(); return argc<2?2:0; }
    const char *cmd=argv[1], *root=getenv("AGENTOS_CGROUP_ROOT");
    if (EQ(cmd,"doctor")) {
        if (argc==4 && EQ(argv[2],"--cgroup-root")) root=argv[3];
        J *report=doctor(root); print_json(stdout,report); drop(report); return 0;
    }
    if (argc>=3 && one_of(cmd,"ps pstree inspect context"))
        return query_log(cmd,argv[2],argv[3]);
    if (argc<3 || !one_of(cmd,"run goal")) { usage(); return 2; }
    const char *path=NULL,*manifest=NULL;
    J *o=OBJ(), *files=ARR(), *wf=NULL;
    Error e={0};
    int rc=2;
    FILE *log=NULL;
    bool goal=EQ(cmd,"goal");
    for (int i=3;i<argc;i++) {
        const char *k=argv[i];
        if (EQ(k,"--live")) put(o,"live",B(true));
        else if (EQ(k,"--no-compression")) put(o,"no_compression",B(true));
        else if (EQ(k,"--yield-on-receive")) {
            if (!launch_option(o,"--peer-wait","always")) goto bad;
        } else if (++i>=argc) goto bad;
        else if (EQ(k,"--cgroup-root")) root=argv[i];
        else if (EQ(k,"--events")) path=argv[i];
        else if (goal && EQ(k,"--context-file")) add(files,S(argv[i]));
        else if (goal && EQ(k,"--tools")) manifest=argv[i];
        else if (!launch_option(o,k,argv[i])) goto bad;
    }
    if (root && *root) {
        if (!group_valid(root)) { reject(e,"requires delegated cpu, memory and pids controllers"); goto bad; }
#ifndef _WIN32
        char resolved[PATH_MAX];
        if (!realpath(root,resolved)) { reject(e,"cannot resolve cgroup root"); goto bad; }
        put(o,"cgroup_root",S(resolved));
#endif
    }
    if (goal && !configured()) { reject(e,"configure AGENTOS_MODEL and AGENTOS_MODEL_BASE_URL"); goto bad; }
    wf=goal?make_goal(argv[2],files,manifest,(int)number(o,"timeout",90),e):load(argv[2]);
    if (!wf) { if (!*e) reject(e,"invalid JSON or unreadable workflow"); goto bad; }
    Pool p;
    pool_init(&p,(int)number(o,"workers",3),(int)number(o,"memory_mib",288),(int)number(o,"model_slots",1));
    Run r;
    if (path && !(log=fopen(path,"wx"))) { reject(e,"cannot create new event log"); pool_free(&p); goto bad; }
    if (!init_run(&r,&p,wf,o,log,e)) { pool_free(&p); goto bad; }
    signal(SIGINT,on_stop); signal(SIGTERM,on_stop);
    while (!tick(&r)) {
        if (interrupted) cancel_run(&r,"interrupted");
        delay_ms(1);
    }
    J *report=summary(&r);
    event(&r,NULL,"complete",D("counts",copy(get(report,"counts"))));
    rc=interrupted?130:number(get(report,"counts"),"SUCCEEDED",0)==r.count?0:1;
    if (goal && !rc) puts(str(get(get(get(report,"states"),"planner.summary"),"result"),"text"));
    else print_json(stdout,report);
    drop(report); free_run(&r); pool_free(&p);
bad:
    if (rc==2) fprintf(stderr,"agentos: %s\n",*e?e:"invalid command options");
    if (log) fclose(log);
    drop(wf); drop(files); drop(o);
    return rc;
}
