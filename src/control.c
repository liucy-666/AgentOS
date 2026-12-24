#include "agentos.h"
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <errno.h>
#include <signal.h>

char *default_path(const char *name) {
    const char *runtime=getenv("XDG_RUNTIME_DIR"), *state=getenv("XDG_STATE_HOME"), *home=getenv("HOME");
    if (EQ(name,"control.sock") && runtime && *runtime) return format("%s/agentos/%s",runtime,name);
    if (state && *state) return format("%s/agentos/%s",state,name);
    return format("%s/.local/state/agentos/%s",home?home:"",name);
}
int unix_socket(const char *path,bool server) {
    struct sockaddr_un addr={.sun_family=AF_UNIX};
    if (!*path || strlen(path)>=sizeof addr.sun_path) { errno=ENAMETOOLONG; return -1; }
    strcpy(addr.sun_path,path);
    int fd=socket(AF_UNIX,SOCK_STREAM|SOCK_CLOEXEC|(server?SOCK_NONBLOCK:0),0);
    if (fd<0) return -1;
    int fail=server?(bind(fd,(void *)&addr,sizeof addr) || listen(fd,64)):connect(fd,(void *)&addr,sizeof addr);
    if (fail) {
        int err=errno;
        close(fd);
        errno=err;
        return -1;
    }
    return fd;
}
static J *request(const char *path,J *q,int timeout) {
    int fd=unix_socket(path,false);
    if (fd<0) { perror("agentctl"); return NULL; }
    if (timeout>0) {
        struct timeval tv={timeout,0};
        setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&tv,sizeof tv);
    }
    FILE *f=fdopen(fd,"r+");
    if (!f) { close(fd); return NULL; }
    print_json(f,q);
    char *line=NULL;
    size_t cap=0;
    J *out=NULL;
    while (getline(&line,&cap,f)>0) {
        J *j=parse(line);
        if (get(j,"event")) { print_json(stdout,get(j,"event")); drop(j); continue; }
        if (flag(j,"ok")) out=copy(get(j,"result"));
        else fprintf(stderr,"agentctl: %s\n",str(j,"error"));
        drop(j); break;
    }
    if (!out && ferror(f) && (errno==EAGAIN || errno==EWOULDBLOCK)) out=D("timed_out",B(true));
    free(line); fclose(f);
    return out;
}
static J *checks(const char *path) {
    char abs[PATH_MAX];
    if (!realpath(path,abs)) return NULL;
    J *tasks=ARR();
    const char *names[]={"build","test"};
    for (int i=0;i<2;i++) {
        J *argv=ARR();
        add(argv,S("make")); add(argv,S(i?"test":"all"));
        add(tasks,D("id",S(names[i]),"op",S("sandbox"),"timeout",N(120),"memory_mib",N(256),
            "cpu_seconds",N(60),"args",D("workspace",S(abs),"argv",argv,"check",B(true))));
    }
    return D("tasks",tasks);
}
int client_cli(int argc,char **argv) {
    signal(SIGPIPE,SIG_IGN);
    char *def=default_path("control.sock");
    const char *path=def,*manifest=NULL;
    int i=1,rc=2;
    if (i+1<argc && EQ(argv[i],"--socket")) { path=argv[i+1]; i+=2; }
    const char *op=i<argc?argv[i++]:"--help";
    if (EQ(op,"--help")) {
        puts("agentctl [--socket PATH] status | top [--once] | ps [ID] | submit FILE [--id-only] | run FILE | validate FILE\n"
             "  goal TEXT [--context-file FILE] [--tools FILE] | check DIR | wait ID [--timeout N] | result ID | cancel ID\n"
             "  watch ID [--after N] | pstree ID | inspect|pause|resume|kill ID TASK | reprioritize ID TASK PRIORITY");
        free(def); return 0;
    }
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
        if (EQ(k,"--once")) once=true;
        else if (EQ(k,"--id-only")) id_only=true;
        else if (EQ(k,"--yield-on-receive")) {
            if (!launch_option(q,"--peer-wait","always")) goto done;
        } else if (i>=argc) goto done;
        else if (EQ(k,"--context-file")) add(files,S(argv[i++]));
        else if (EQ(k,"--tools")) manifest=argv[i++];
        else if (EQ(k,"--request-id")) put(q,"request_id",S(argv[i++]));
        else if (!launch_option(q,k,argv[i++])) goto done;
    }
    if (submit) {
        J *wf=EQ(op,"goal")?make_goal(arg,files,manifest,(int)number(q,"timeout",90),e):
            EQ(op,"check")?checks(arg):load(arg);
        if (!wf) { fprintf(stderr,"agentctl: %s\n",*e?e:"invalid workflow"); goto done; }
        put(q,"workflow",wf);
    }
    do {
        drop(reply);
        reply=request(path,q,EQ(op,"wait")?(int)number(q,"timeout",0):0);
        if (!reply) goto done;
        if (EQ(op,"top") && !once) {
            printf("\033[H\033[J"); print_json(stdout,reply); delay_ms(1000);
        }
    } while (EQ(op,"top") && !once);
    if (one_of(op,"goal run check")) {
        fprintf(stderr,"workflow %s\n",str(reply,"id"));
        J *wait=D("op",S("wait"),"workflow_id",copy(get(reply,"id")));
        drop(reply); reply=request(path,wait,0); drop(wait);
        if (!reply) goto done;
    }
    if (flag(reply,"timed_out")) { fprintf(stderr,"wait timed out; workflow still active\n"); rc=124; goto done; }
    if (EQ(op,"pstree")) tree(reply,"",0);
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
    if (rc==2 && !reply) fprintf(stderr,"agentctl: request failed, see agentctl --help\n");
    drop(q); drop(files); drop(reply); free(def);
    return rc;
}
