#include "agentos.h"
#include <unistd.h>
#include <signal.h>
#include <sys/stat.h>

static int emit_event(const char *line,void *user) {
    FILE *out=user;
    return fprintf(out,"%s\n",line)<0 || fflush(out);
}
static J *request(agentos_client *client,J *q,int timeout) {
    J *reply=client_exchange(client,q,timeout,emit_event,stdout);
    if (!reply && timeout>0 && agentos_timed_out(client)) return D("timed_out",B(true));
    if (!reply) fprintf(stderr,"relayctl: %s\n",agentos_error(client));
    return reply;
}
static void top_table(J *reply) {
    J *s=get(reply,"status"), *a=get(s,"adaptive");
    printf("RelayOS   workers %.0f/%.0f   reserved %.0f/%.0f MiB   workflows %.0f\n",
        number(s,"busy_workers",0),number(s,"workers",0),number(s,"reserved_mib",0),
        number(s,"memory_mib",0),number(s,"active_workflows",0));
    if (isobj(a)) {
        printf("Adaptive  limit=%.0f  reason=%s",number(a,"limit",0),str(a,"reason"));
        if (number(a,"free_mib",-1)>=0) printf("  headroom=%.0f MiB",number(a,"free_mib",0));
        putchar('\n');
    }
    J *inf=get(s,"inference");
    if (isobj(inf)) {
        printf("Model     slots=%.0f/%.0f  routing=%s\n",number(inf,"active",0),number(inf,"slots",0),str(inf,"routing"));
        EACH(b,get(inf,"backends")) {
            printf("  B%.0f      active=%.0f/%.0f  KV est=%.0f/",number(b,"backend",0),number(b,"active",0),
                   number(b,"limit",0),number(b,"kv_reserved",0));
            if (isnum(get(b,"kv_capacity"))) printf("%.0f",number(b,"kv_capacity",0)); else putchar('-');
            if (isnum(get(b,"cache_hit_ratio"))) printf("  cache=%.1f%%",100*number(b,"cache_hit_ratio",0));
            else fputs("  cache=n/a",stdout);
            printf("  cooldown=%.0fms\n",number(b,"cooldown_ms",0));
        }
    }
    puts("WORKFLOW          POLICY    PEER WAIT  WORKERS    MiB   TOKENS  TASK STATES");
    EACH(row,get(reply,"workflows")) {
        printf("%-16s  %-8s  %-9s  %7.0f  %5.0f  %7.0f ",str(row,"id"),str(row,"policy"),
            str(row,"peer_wait"),number(row,"workers",0),number(row,"reserved_mib",0),number(row,"tokens",0));
        EACH(v,get(row,"states")) printf(" %s=%d",v->string,v->valueint);
        putchar('\n');
    }
    fflush(stdout);
}
static bool relative_tests(const char *s) {
    if (!*s || *s=='/' || *s=='-' || strpbrk(s,"\r\n")) return false;
    while (*s) {
        size_t n=strcspn(s,"/");
        if (n==2 && !strncmp(s,"..",2)) return false;
        s+=n;
        if (*s) s++;
    }
    return true;
}
static J *checks(const char *path,const char *tests,char *error) {
    char abs[PATH_MAX];
    struct stat st;
    if (!realpath(path,abs) || stat(abs,&st) || !S_ISDIR(st.st_mode)) {
        reject(error,"invalid check workspace"); return NULL;
    }
    if (tests && !relative_tests(tests)) {
        reject(error,"--tests requires a relative directory within the workspace"); return NULL;
    }
    J *tasks=ARR();
    const char *names[]={"build","test"};
    for (int i=0;i<2;i++) {
        J *argv=ARR();
        add(argv,S("make"));
        if (i && tests) { add(argv,S("-C")); add(argv,S(tests)); }
        add(argv,S(i?"test":"all"));
        add(tasks,D("id",S(names[i]),"op",S("sandbox"),"timeout",N(120),"memory_mib",N(256),
            "cpu_seconds",N(60),"args",D("workspace",S(abs),"argv",argv,"check",B(true))));
    }
    return D("tasks",tasks);
}
int client_cli(int argc,char **argv) {
    signal(SIGPIPE,SIG_IGN);
    const char *path=NULL,*manifest=NULL,*tests=NULL;
    int i=1,rc=2;
    if (i+1<argc && EQ(argv[i],"--socket")) { path=argv[i+1]; i+=2; }
    const char *op=i<argc?argv[i++]:"--help";
    if (EQ(op,"--help")) {
        puts("relayctl [--socket PATH] status | top [--once] [--json] | ps [ID] | submit FILE [--id-only] | run FILE | validate FILE\n"
             "  submit, run and validate accept --policy adaptive --priority-inheritance on|off\n"
             "  goal TEXT [--context-file FILE] [--tools FILE] | check DIR [--tests RELDIR] | wait ID [--timeout N] | result ID | cancel ID\n"
             "  watch ID [--after N] | pstree ID | inspect|pause|resume|kill ID TASK | reprioritize ID TASK PRIORITY");
        return 0;
    }
    agentos_client *client=agentos_client_new(path);
    if (!client) return 2;
    bool json=false;
    bool submit=one_of(op,"submit validate run goal check"), id_only=false, once=!isatty(STDOUT_FILENO);
    J *q=D("op",S(submit && !EQ(op,"validate")?"submit":op)), *files=ARR(), *reply=NULL;
    const char *arg=NULL;
    Error e={0};
    if (submit || !one_of(op,"status top ps") || (EQ(op,"ps") && i<argc)) {
        if (i>=argc) goto done;
        arg=argv[i++];
        if (!submit) put(q,"workflow_id",S(arg));
    }
    if (one_of(op,"pause resume kill inspect reprioritize")) {
        if (i>=argc) goto done;
        put(q,"task_id",S(argv[i++]));
        if (EQ(op,"reprioritize")) {
            double n;
            if (i>=argc || !optnum(argv[i++],-10,10,true,&n)) goto done;
            put(q,"priority",N(n));
        }
    }
    while (i<argc) {
        const char *k=argv[i++];
        if (EQ(k,"--once") && EQ(op,"top")) once=true;
        else if (EQ(k,"--json") && EQ(op,"top")) { once=true; json=true; }
        else if (EQ(k,"--id-only")) id_only=true;
        else if (EQ(k,"--yield-on-receive")) {
            if (!launch_option(q,"--peer-wait","always")) goto done;
        } else if (i>=argc) goto done;
        else if (EQ(k,"--tests") && EQ(op,"check") && !tests) tests=argv[i++];
        else if (EQ(k,"--context-file")) add(files,S(argv[i++]));
        else if (EQ(k,"--tools")) manifest=argv[i++];
        else if (EQ(k,"--request-id")) put(q,"request_id",S(argv[i++]));
        else if (!launch_option(q,k,argv[i++])) goto done;
    }
    if (submit) {
        J *wf=EQ(op,"goal")?make_goal(arg,files,manifest,(int)number(q,"timeout",90),e):
            EQ(op,"check")?checks(arg,tests,e):load(arg);
        if (!wf) { fprintf(stderr,"relayctl: %s\n",*e?e:"invalid workflow"); goto done; }
        put(q,"workflow",wf);
    }
    do {
        drop(reply);
        reply=request(client,q,EQ(op,"wait")?(int)number(q,"timeout",0):0);
        if (!reply) goto done;
        if (EQ(op,"top") && !once) {
            printf("\033[H\033[J"); top_table(reply); delay_ms(1000);
        }
    } while (EQ(op,"top") && !once);
    if (one_of(op,"goal run check")) {
        fprintf(stderr,"workflow %s\n",str(reply,"id"));
        J *wait=D("op",S("wait"),"workflow_id",copy(get(reply,"id")));
        drop(reply); reply=request(client,wait,0); drop(wait);
        if (!reply) goto done;
    }
    if (flag(reply,"timed_out")) { fprintf(stderr,"wait timed out; workflow still active\n"); rc=124; goto done; }
    if (EQ(op,"top") && !json) top_table(reply);
    else if (EQ(op,"pstree")) tree(reply,"",0);
    else if (id_only && EQ(op,"submit")) puts(str(reply,"id"));
    else if (EQ(op,"goal") && EQ(str(reply,"status"),"SUCCEEDED"))
        puts(str(get(get(get(get(reply,"result"),"states"),"planner.summary"),"result"),"text"));
    else if (!EQ(op,"watch")) print_json(stdout,reply);
    rc=0;
    if (one_of(op,"run wait result goal check")) {
        const char *status=str(reply,"status");
        rc=EQ(status,"SUCCEEDED")?0:one_of(status,"FAILED CANCELLED")?1:3;
    }
done:
    if (rc==2 && !reply) fprintf(stderr,"relayctl: request failed, see relayctl --help\n");
    drop(q); drop(files); drop(reply); agentos_client_free(client);
    return rc;
}
