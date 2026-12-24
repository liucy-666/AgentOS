/* Exercise the installed protocol, including a real loopback model endpoint.
 * These tests do not need network access or actual model credentials. */
#include "agentos.h"
#include <assert.h>
#include <unistd.h>
#include <sys/wait.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <signal.h>
#include <errno.h>
#include <fcntl.h>

static char dir[94];
static char sock[256],db[256],events[256],flow[256];
static pid_t daemon_pid=-1;
static char *invoke(int code,const char *const argv[]) {
    int p[2];
    assert(pipe(p)==0);
    pid_t pid=fork();
    assert(pid>=0);
    if (!pid) {
        close(p[0]); dup2(p[1],1); close(p[1]);
        execv(argv[0],(char *const *)argv);
        _exit(127);
    }
    close(p[1]);
    FILE *f=fdopen(p[0],"r");
    char *out=read_all(f,MAX_PAYLOAD);
    fclose(f);
    int status;
    assert(waitpid(pid,&status,0)==pid);
    if (!WIFEXITED(status) || WEXITSTATUS(status)!=code) {
        fprintf(stderr,"failed %s %s (status %d): %s\n",argv[0],argv[1],status,out?out:"");
        if (daemon_pid>0) kill(daemon_pid,SIGTERM);
        abort();
    }
    assert(out);
    return out;
}
#define CTL(rc,...) invoke(rc,(const char *[]){"build/agentctl","--socket",sock,__VA_ARGS__,NULL})
#define CLI(rc,...) invoke(rc,(const char *[]){"build/agentos",__VA_ARGS__,NULL})
static void test_reports(void) {
    FILE *f=fopen(flow,"w"); assert(f);
    J *row=D("suite",S("retail"),"policy",S("adaptive"),"peer_wait",S("on-demand"),
             "offered",N(2),"completed",N(2),"failed",N(0),"slots",N(1),"peak_slots",N(1),
             "elapsed_s",N(1),"throughput",N(2),"trial",N(0),"compression",B(true));
    print_json(f,row);
    put(row,"trial",N(1)); put(row,"compression",B(false)); print_json(f,row);
    fclose(f);
    char *out=invoke(0,(const char *[]){"build/agentreport","csv",flow,NULL});
    assert(strstr(out,",compression,trial,") && strstr(out,",true,0,") && strstr(out,",false,1,"));
    free(out);
    out=invoke(0,(const char *[]){"build/agentreport","html",flow,NULL});
    assert(strstr(out,"<td>true</td><td>0</td>") && strstr(out,"<td>false</td><td>1</td>"));
    free(out);
    f=fopen(flow,"w"); assert(f);
    put(row,"trial",N(-1)); print_json(f,row); drop(row); fclose(f);
    free(invoke(1,(const char *[]){"build/agentreport","csv",flow,NULL}));
}
static void start_service(void) {
    daemon_pid=fork(); assert(daemon_pid>=0);
    if (!daemon_pid) {
        execl("build/agentosd","agentosd","--socket",sock,"--database",db,"--workers","2",(char *)NULL);
        _exit(127);
    }
    for (int i=0;i<300 && access(sock,F_OK);i++) delay_ms(10);
    assert(!access(sock,F_OK));
}
static void stop_service(void) {
    int status;
    assert(kill(daemon_pid,SIGTERM)==0 && waitpid(daemon_pid,&status,0)==daemon_pid && !status);
    daemon_pid=-1;
}
static void test_service(void) {
    start_service();
    char *s=CTL(0,"status"); assert(strstr(s,"\"workers\":2")); free(s);
    free(CTL(0,"validate","examples/team_review.json","--policy","adaptive"));
    s=CTL(0,"submit","examples/team_review.json","--id-only","--request-id","hello","--workers","1","--policy","adaptive");
    s[strcspn(s,"\r\n")]=0; assert(strlen(s)==16);
    char *out=CTL(0,"wait",s); assert(strstr(out,"\"SUCCEEDED\":3")); free(out);
    out=CTL(0,"watch",s,"--after","1"); assert(strstr(out,"peer_send") && strstr(out,"complete")); free(out);
    out=CTL(0,"inspect",s,"lead"); assert(strstr(out,"received")); free(out);
    out=CTL(0,"pstree",s); assert(strstr(out,"lead [SUCCEEDED]")); free(out);
    out=CTL(0,"submit","examples/team_review.json","--request-id","hello","--workers","1","--policy","adaptive");
    J *reused=parse(out); assert(flag(reused,"reused") && EQ(str(reused,"id"),s));
    drop(reused); free(out);
    free(CTL(2,"submit","examples/peer_review.json","--request-id","hello"));
    char *chain=CTL(0,"submit","examples/dependency_review.json","--workers","1","--policy","adaptive","--id-only");
    chain[strcspn(chain,"\r\n")]=0;
    free(CTL(0,"wait",chain));
    out=CTL(0,"watch",chain);
    char *cursor=NULL;
    int seq=0,handed=0,resumed=0;
    for (char *line=strtok_r(out,"\n",&cursor);line;line=strtok_r(NULL,"\n",&cursor)) {
        J *ev=parse(line);
        assert(ev && EQ(str(ev,"workflow_id"),chain) && number(ev,"seq",0)==++seq);
        if (EQ(str(ev,"event"),"peer_yield") && EQ(str(ev,"target"),"fetch")) handed=seq;
        if (EQ(str(ev,"event"),"dispatch") && EQ(str(ev,"id"),"lead")) resumed=seq;
        drop(ev);
    }
    assert(handed && resumed>handed); free(out);
    char after[32]; snprintf(after,sizeof after,"%d",handed);
    out=CTL(0,"watch",chain,"--after",after);
    for (char *line=strtok_r(out,"\n",&cursor);line;line=strtok_r(NULL,"\n",&cursor)) {
        J *ev=parse(line);
        assert(ev && number(ev,"seq",0)==++handed);
        drop(ev);
    }
    assert(handed==seq);
    free(out); out=CTL(0,"inspect",chain,"lead");
    J *lead=parse(out);
    assert(number(lead,"dispatch_seq",0)==resumed && number(lead,"attempts",0)==1);
    drop(lead); free(out); free(chain);
    FILE *f=fopen(flow,"w"); assert(f);
    fputs("{\"tasks\":[{\"id\":\"parent\",\"op\":\"spawn\",\"args\":{\"children\":"
          "[{\"id\":\"child\",\"op\":\"sleep\",\"args\":{\"seconds\":0.6}}]}}]}",f);
    fclose(f);
    char *id=CTL(0,"submit",flow,"--id-only"); id[strcspn(id,"\r\n")]=0;
    delay_ms(80);
    free(CTL(0,"pause",id,"child"));
    free(CTL(0,"reprioritize",id,"child","8"));
    free(CTL(0,"resume",id,"child"));
    stop_service(); start_service();
    out=CTL(0,"wait",id,"--timeout","5"); assert(strstr(out,"\"SUCCEEDED\":2")); free(out);
    out=CTL(0,"watch",id);
    assert(strstr(out,"\"segment\":1") && strstr(out,"\"recovered\"")); free(out);
    out=CTL(0,"inspect",id,"parent"); assert(strstr(out,"\"attempts\":1")); free(out);
    free(id);
    out=CTL(0,"submit","examples/team_review.json","--request-id","hello","--workers","1","--policy","adaptive","--peer-wait","on-demand","--id-only");
    assert(!strncmp(out,s,16)); free(s); free(out);
    id=CTL(0,"submit",flow,"--id-only"); id[strcspn(id,"\r\n")]=0;
    free(CTL(0,"cancel",id)); free(CTL(1,"wait",id)); free(id);
    f=fopen(flow,"w"); assert(f);
    fputs("{\"tasks\":[{\"id\":\"broken\",\"op\":\"crash\"}]}",f);
    fclose(f);
    id=CTL(0,"submit",flow,"--id-only"); id[strcspn(id,"\r\n")]=0;
    free(CTL(1,"wait",id));
    out=CTL(0,"inspect",id,"broken");
    J *failed=parse(out);
    assert(EQ(str(failed,"state"),"FAILED") && strstr(str(failed,"error"),"code 43"));
    drop(failed); free(out);
    free(CTL(2,"inspect",id,"unknown")); free(id);
    stop_service();
}
static void mock_server(int fd) {
    const char *answers[]={"response_format is not supported",
        "{\"branches\":[{\"goal\":\"extract\",\"context\":[0],\"deps\":[]}]}",
        "{\"text\":\"ok\",\"evidence\":[{\"block\":0,\"quote\":\"HELLO\"},{\"block\":0,\"quote\":\"absent\"}],\"uncertainties\":[]}",
        "synthesized",
        "{\"branches\":[{\"goal\":\"over budget\",\"context\":[],\"deps\":[]}]}"};
    for (int i=0;i<5;i++) {
        int conn=accept(fd,NULL,NULL);
        assert(conn>=0);
        FILE *stream=fdopen(conn,"r");
        char header[2048]; unsigned n=0;
        while (fgets(header,sizeof header,stream) && !EQ(header,"\r\n")) {
            if (!strncasecmp(header,"Content-Length:",15)) n=(unsigned)atoi(header+15);
        }
        assert(n && n<65536);
        char *body=calloc(n+1,1);
        assert(fread(body,1,n,stream)==n);
        J *q=parse(body), *payload=parse(str(at(get(q,"messages"),1),"content"));
        free(body);
        assert(q && payload);
        if (i==0 || i==2) assert(get(q,"response_format"));
        if (i==1) assert(!get(q,"response_format"));
        if (i==2) assert(EQ(str(payload,"original_goal"),"original input") && len(get(payload,"context"))==1);
        if (i==3) {
            J *report=get(get(payload,"dependencies"),"planner.1");
            assert(len(get(report,"evidence"))==1 && number(report,"unmatched_evidence",0)==1);
        }
        drop(q); drop(payload);
        J *choices=ARR();
        add(choices,D("message",D("content",S(answers[i])),"finish_reason",S("stop")));
        J *reply=D("choices",choices,"usage",D("total_tokens",N(12)));
        char *raw=encode(reply);
        dprintf(conn,"HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %zu\r\nConnection: close\r\n\r\n%s",
                i?"200 OK":"400 Bad Request",strlen(raw),raw);
        free(raw); drop(reply); fclose(stream);
    }
    _exit(0);
}
static void test_model(void) {
    int fd=socket(AF_INET,SOCK_STREAM|SOCK_CLOEXEC,0);
    struct sockaddr_in addr={.sin_family=AF_INET,.sin_addr.s_addr=htonl(INADDR_LOOPBACK)};
    socklen_t size=sizeof addr;
    assert(fd>=0 && !bind(fd,(struct sockaddr *)&addr,size) && !listen(fd,4));
    assert(!getsockname(fd,(struct sockaddr *)&addr,&size));
    char url[128]; snprintf(url,sizeof url,"http://127.0.0.1:%u/v1",ntohs(addr.sin_port));
    setenv("AGENTOS_MODEL_BASE_URL",url,1); setenv("AGENTOS_MODEL","fixture",1);
    setenv("AGENTOS_MODEL_API_KEY","",1); setenv("NO_PROXY","127.0.0.1",1); setenv("no_proxy","127.0.0.1",1);
    setenv("AGENTOS_MODEL_STREAM","0",1); unsetenv("AGENTOS_MODEL_BACKENDS");
    FILE *f=fopen(flow,"w"); assert(f); fputs("HELLO\n",f); fclose(f);
    pid_t server=fork(); assert(server>=0);
    if (!server) { alarm(15); mock_server(fd); }
    close(fd);
    char *s=CLI(0,"goal","original input","--context-file",flow,"--timeout","6","--events",events);
    assert(strstr(s,"synthesized")); free(s);
    s=CLI(1,"goal","stop after planning","--token-budget","12","--timeout","6");
    J *budget=parse(s), *child=get(get(budget,"states"),"planner.1");
    assert(number(budget,"tokens",0)==12 && EQ(str(child,"state"),"CANCELLED"));
    assert(number(child,"attempts",-1)==0 && number(get(budget,"counts"),"CANCELLED",0)==2);
    drop(budget); free(s);
    int status;
    assert(waitpid(server,&status,0)==server && !status);
    s=CLI(0,"inspect",events,"planner.1"); assert(strstr(s,"unmatched_evidence")); free(s);
    s=CLI(0,"pstree",events); assert(strstr(s,"planner.summary [SUCCEEDED]")); free(s);
    free(CLI(2,"run","examples/team_review.json","--events",events));
}
int main(void) {
    alarm(50);
    const char *tmp=getenv("TMPDIR");
    if (!tmp || !*tmp) tmp="/tmp";
    if (snprintf(dir,sizeof dir,"%s/agentos-ci-XXXXXX",tmp)>=(int)sizeof dir) {
        /* AF_UNIX paths are short. The build directory is our private fallback. */
        strcpy(dir,"build/agentos-ci-XXXXXX");
    }
    if (!mkdtemp(dir)) { perror("mkdtemp"); return 1; }
    snprintf(sock,sizeof sock,"%s/control.sock",dir); snprintf(db,sizeof db,"%s/jobs.db",dir);
    snprintf(events,sizeof events,"%s/test.log",dir); snprintf(flow,sizeof flow,"%s/input",dir);
    setenv("XDG_CONFIG_HOME",dir,1);
    test_reports(); test_service(); test_model();
    unlink(db); unlink(flow); unlink(events);
    char *a=format("%s.lock",db), *b=format("%s.lock",sock);
    unlink(a); unlink(b); free(a); free(b);
    assert(!rmdir(dir));
    puts("PASS CSV/HTML reports, daemon, request IDs, restart, live control, watch, model fallback, evidence, event replay");
    return 0;
}
