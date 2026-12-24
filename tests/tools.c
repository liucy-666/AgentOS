#include "agentos.h"
#include <assert.h>

static void protocol(void) {
    ToolOutput out={0};
    char buf[TOOL_LIMIT]; memset(buf,'x',sizeof buf);
    assert(tool_append(&out,1,buf,TOOL_LIMIT-2));
    assert(tool_append(&out,0,"{}",2));
    J *res=tool_result(&out,0);
    assert(isobj(get(res,"result"))); drop(res);
    assert(!tool_append(&out,1,"x",1));
    res=tool_result(&out,0);
    assert(strstr(str(res,"error"),"48 KiB")); drop(res);
    memset(&out,0,sizeof out);
    assert(tool_append(&out,1,buf,30000));
    assert(!tool_append(&out,0,buf,30000));
    memset(&out,0,sizeof out);
    assert(tool_append(&out,0,"{}\0bad",6));
    res=tool_result(&out,0); assert(get(res,"error")); drop(res);
    res=tool_result(&out,7); assert(strstr(str(res,"error"),"code 7") && utf8(str(res,"error"))); drop(res);
    memset(&out,0,sizeof out);
    assert(tool_append(&out,0,"fallback",8));
    res=tool_result(&out,9); assert(strstr(str(res,"error"),"fallback")); drop(res);
    for (int i=0;i<510;i++) assert(tool_append(&out,1,"中",3));
    assert(tool_append(&out,1,"\xff" "END",4));
    res=tool_result(&out,7);
    const char *msg=str(res,"error");
    assert(utf8(msg) && strstr(msg,"code 7") && strstr(msg,"END") && !strstr(msg,"fallback"));
    assert(strlen(strstr(msg,": ")+2)==497*3+3);
    drop(res);
    memset(&out,0,sizeof out); assert(tool_append(&out,0,"[]",2));
    res=tool_result(&out,0); assert(get(res,"error")); drop(res);
}
#ifndef _WIN32
#include <unistd.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <signal.h>
#include <fcntl.h>

/* The test launcher only checks argv and writes pipe fixtures. It never
 * evaluates a tool command. Actual namespace tests run under delegation. */
static int fixture(int argc,char **argv) {
    assert(argc>3 && EQ(argv[1],"--unshare-all") && EQ(argv[2],"--unshare-user"));
    const char *mode=argv[argc-1];
    if (EQ(mode,"fail")) {
        fprintf(stdout,"{\"ok\":true}\n"); fprintf(stderr,"example diagnostic\n"); return 7;
    }
    assert(fcntl(STDERR_FILENO,F_SETPIPE_SZ,4096)>0);
    int n=EQ(mode,"overflow")?49151:49150;
    for (int i=0;i<n;i++) fputc('x',stderr);
    fputs("{}",stdout);
    return 0;
}
static void escalation(void) {
    int p[2]; assert(!pipe(p));
    pid_t pid=fork(); assert(pid>=0);
    if (!pid) {
        close(p[0]);
        if (setpgid(0,0) || signal(SIGTERM,SIG_IGN)==SIG_ERR || write(p[1],"1",1)!=1) _exit(125);
        close(p[1]);
        alarm(3);
        for (;;) pause();
    }
    close(p[1]); char ready;
    assert(read(p[0],&ready,1)==1); close(p[0]);
    Run r={.pending=ARR(),.started=now()};
    Task t={.id="test",.state=RUNNING,.pid=pid,.fd=-1};
    Error e={0};
    int status=0;
    assert(control(&r,&t,"pause",0,e) && !t.frozen && t.state==SUSPENDED);
    assert(waitpid(pid,&status,WUNTRACED)==pid && WIFSTOPPED(status) && WSTOPSIG(status)==SIGSTOP);
    assert(control(&r,&t,"resume",0,e) && t.state==RUNNING);
    assert(waitpid(pid,&status,WCONTINUED)==pid && WIFCONTINUED(status));
    int before=len(r.pending);
    double start=now();
    assert(control(&r,&t,"kill",0,e) && t.terminate_at && t.state==RUNNING);
    while (t.pid && now()-start<2) { work_poll(&r,&t); delay_ms(2); }
    assert(!t.pid && now()-start>=.29 && t.state==CANCELLED);
    assert(number(at(r.pending,before+1),"returncode",0)==-9);
    drop(r.pending);
    puts("PASS STOP/CONT fallback, nonblocking TERM grace period and forced escalation");
}
static void pipes(void) {
    alarm(15);
    char dir[]="/tmp/agentos-tool-test-XXXXXX";
    assert(mkdtemp(dir));
    char *link=format("%s/bwrap",dir), path[PATH_MAX];
    assert(!setenv("PATH",".:relative",1) && !find_bwrap(path,sizeof path));
    assert(!symlink("/proc/self/exe",link) && !setenv("PATH",dir,1));
    assert(find_bwrap(path,sizeof path) && EQ(path,link));
    const char *modes[]={"success","overflow","fail"};
    for (int i=0;i<3;i++) {
        J *args=ARR(); add(args,S(modes[i]));
        J *a=D("workspace",S(dir),"argv",args), *result=sandbox(a,NULL,NULL,true,true);
        if (!i) assert(isobj(get(result,"result")));
        if (i==1) assert(strstr(str(result,"error"),"48 KiB"));
        if (i==2) assert(strstr(str(result,"error"),"code 7") && strstr(str(result,"error"),"example diagnostic"));
        drop(a); drop(result);
    }
    assert(!unlink(link) && !rmdir(dir)); free(link);
    puts("PASS dual-pipe tool protocol and host launcher selection");
}
#endif
int main(int argc,char **argv) {
#ifndef _WIN32
    if (argc>1) return fixture(argc,argv);
    pipes(); escalation();
#else
    (void)argc; (void)argv;
#endif
    protocol();
    puts("PASS exact tool boundary, combined overflow, UTF-8 diagnostic tail, NUL and JSON type checks");
    return 0;
}
