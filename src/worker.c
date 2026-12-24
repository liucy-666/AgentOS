#include "agentos.h"
#ifndef _WIN32
#include <unistd.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/prctl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/wait.h>
#include <sys/stat.h>
#include <sys/syscall.h>

#define INLINE 16384
#define SEALS (F_SEAL_SHRINK|F_SEAL_GROW|F_SEAL_WRITE|F_SEAL_SEAL)
/* Small replies are one datagram. Large ones travel as a sealed descriptor
 * so the child cannot block filling a socket while its parent waits. */
static bool send_reply(int fd,J *reply) {
    char *buf=encode(reply);
    if (!buf) return false;
    size_t n=strlen(buf);
    bool ok=false;
    if (n<=INLINE) ok=send(fd,buf,n,MSG_NOSIGNAL)==(ssize_t)n;
    else if (n<=MAX_PAYLOAD) {
        int mem=memfd_create("agentos-reply",MFD_CLOEXEC|MFD_ALLOW_SEALING);
        if (mem>=0 && write(mem,buf,n)==(ssize_t)n && fcntl(mem,F_ADD_SEALS,SEALS)==0) {
            struct iovec io={&n,sizeof n};
            union { struct cmsghdr align; char buf[CMSG_SPACE(sizeof(int))]; } ctrl={0};
            struct msghdr msg={.msg_iov=&io,.msg_iovlen=1,.msg_control=ctrl.buf,.msg_controllen=sizeof ctrl.buf};
            struct cmsghdr *h=CMSG_FIRSTHDR(&msg);
            h->cmsg_level=SOL_SOCKET; h->cmsg_type=SCM_RIGHTS; h->cmsg_len=CMSG_LEN(sizeof mem);
            memcpy(CMSG_DATA(h),&mem,sizeof mem);
            ok=sendmsg(fd,&msg,MSG_NOSIGNAL)==sizeof n;
        }
        if (mem>=0) close(mem);
    }
    free(buf);
    return ok;
}
static J *receive_reply(int fd) {
    char buf[INLINE+1];
    struct iovec io={buf,INLINE};
    union { struct cmsghdr align; char buf[CMSG_SPACE(sizeof(int))]; } ctrl;
    struct msghdr msg={.msg_iov=&io,.msg_iovlen=1,.msg_control=ctrl.buf,.msg_controllen=sizeof ctrl.buf};
    ssize_t n=recvmsg(fd,&msg,MSG_DONTWAIT|MSG_CMSG_CLOEXEC);
    if (n<=0 || (msg.msg_flags&(MSG_TRUNC|MSG_CTRUNC))) return NULL;
    struct cmsghdr *h=CMSG_FIRSTHDR(&msg);
    if (!h) { buf[n]=0; return parse(buf); }
    if (h->cmsg_level!=SOL_SOCKET || h->cmsg_type!=SCM_RIGHTS || h->cmsg_len!=CMSG_LEN(sizeof(int))) return NULL;
    int mem;
    memcpy(&mem,CMSG_DATA(h),sizeof mem);
    struct stat st;
    size_t size=0;
    if (n==sizeof size) memcpy(&size,buf,sizeof size);
    J *out=NULL;
    int seals=fcntl(mem,F_GET_SEALS);
    if (size>0 && size<=MAX_PAYLOAD && !fstat(mem,&st) && st.st_size==(off_t)size &&
        seals>=0 && (seals&SEALS)==SEALS) {
        char *s=malloc(size+1);
        if (s && pread(mem,s,size,0)==(ssize_t)size) { s[size]=0; out=parse(s); }
        free(s);
    }
    close(mem);
    return out;
}
static void limits(Task *t) {
    rlim_t cpu=(rlim_t)number(t->spec,"cpu_seconds",2);
    rlim_t mem=(rlim_t)number(t->spec,"memory_mib",96)*MIB;
    if (setrlimit(RLIMIT_CPU,&(struct rlimit){cpu,cpu}) ||
        setrlimit(RLIMIT_AS,&(struct rlimit){mem,mem}) ||
        setrlimit(RLIMIT_CORE,&(struct rlimit){0,0})) _exit(125);
}
#endif
static J *execute(Run *r,Task *t) {
    if (t->peer && r->pool->experiment) return r->pool->experiment(t);
    J *deps=OBJ(), *ctx=chunks(&t->ctx);
    if (!ctx) { drop(deps); return failure("invalid UTF-8 context window or memory limit"); }
    EACH(k,get(t->spec,"deps")) {
        Task *dep=lookup(r,text(k));
        put(deps,dep->id,copy(dep->result));
    }
    const char *url=backend_url(r->pool,t->backend);
    J *reply=operate(t,ctx,deps,url,*r->root!=0);
    drop(deps); drop(ctx);
    return reply;
}
bool worker_signal(Task *t,bool pause) {
#ifndef _WIN32
    if (t->pid<=0) return true;
    if (pause && group_freeze(t,true)) { t->frozen=true; return true; }
    if (!pause && t->frozen) {
        if (!group_freeze(t,false)) return false;
        t->frozen=false;
        return true;
    }
    /* If pause used SIGSTOP, resume must send SIGCONT even if a freezer
     * subsequently becomes available. */
    return !kill(-t->pid,pause?SIGSTOP:SIGCONT) || errno==ESRCH;
#else
    (void)t; (void)pause;
    return true;
#endif
}
void request_termination(Run *r,Task *t) {
#ifndef _WIN32
    if (t->pid>0) {
        if (t->state==SUSPENDED) worker_signal(t,false);
        if (kill(-t->pid,SIGTERM)) kill(t->pid,SIGTERM);
        t->terminate_at=now()+.3;
        event(r,t,"cancel_requested",D("pid",N(t->pid),"grace_ms",N(300)));
    }
#else
    (void)r; (void)t;
#endif
}
#ifndef _WIN32
static void finish_worker(Run *r,Task *t,int rc) {
    if (t->fd>=0) close(t->fd);
    event(r,t,"worker_exit",D("returncode",N(rc),"pid",N(t->pid),"cgroup",group_info(t)));
    t->pid=0; t->fd=-1; t->terminate_at=0;
    group_remove(r,t);
}
#endif
void stop_worker(Run *r,Task *t) {
#ifndef _WIN32
    if (t->pid>0) {
        kill(-t->pid,SIGKILL);
        kill(t->pid,SIGKILL);
        int status=0;
        pid_t pid;
        do { pid=waitpid(t->pid,&status,0); } while (pid<0 && errno==EINTR);
        int rc=pid<0?-SIGKILL:WIFEXITED(status)?WEXITSTATUS(status):-WTERMSIG(status);
        finish_worker(r,t,rc);
    }
#else
    (void)r; (void)t;
#endif
}
static void handle(Run *r,Task *t,J *reply,int rc) {
    if (rc || !reply) {
        Error e;
        snprintf(e,sizeof e,"worker exited with code %d%s",rc,rc?"":" without a valid reply");
        fail_task(r,t,e);
    } else {
        J *usage=get(reply,"usage");
        if (usage) {
            if (integer(get(usage,"total_tokens"),0,INT_MAX)) r->tokens+=(long long)number(usage,"total_tokens",0);
            put(usage,"workflow_tokens",N((double)r->tokens));
            inference_feedback(r,t,usage);
            event(r,t,"model_usage",copy(usage));
        }
        Error e={0};
        if (*str(reply,"error")) fail_task(r,t,str(reply,"error"));
        else if (t->peer) {
            drop(t->tool); t->tool=copy(get(reply,"result"));
            t->step++;
            event(r,t,"peer_checkpoint",D("step",N(t->step)));
        } else if (get(reply,"spawn") && !register_tasks(r,t,get(reply,"spawn"),&t->ctx,e)) fail_task(r,t,e);
        else {
            t->result=copy(get(reply,"result"));
            release(r,t); change(r,t,SUCCEEDED,NULL);
        }
    }
    drop(reply);
}
void work_poll(Run *r,Task *t) {
#ifndef _WIN32
    int status=0;
    pid_t p=waitpid(t->pid,&status,WNOHANG);
    if (p<0 && errno==EINTR) return;
    if (t->terminate_at) {
        if (!p && now()<t->terminate_at) return;
        if (!p) stop_worker(r,t);
        else finish_worker(r,t,p<0?125:WIFEXITED(status)?WEXITSTATUS(status):-WTERMSIG(status));
        release(r,t);
        change(r,t,CANCELLED,"killed by client");
        return;
    }
    if (!p) return;
    int rc=p<0?125:WIFEXITED(status)?WEXITSTATUS(status):-WTERMSIG(status);
    J *reply=rc?NULL:receive_reply(t->fd);
    finish_worker(r,t,rc);
    handle(r,t,reply,rc);
#else
    (void)r; (void)t;
#endif
}
void launch_worker(Run *r,Task *t) {
#ifndef _WIN32
    int sock[2];
    if (socketpair(AF_UNIX,SOCK_SEQPACKET|SOCK_CLOEXEC,0,sock)) { fail_task(r,t,"socketpair failed"); return; }
    pid_t parent=getpid(), pid=fork();
    if (pid<0) { close(sock[0]); close(sock[1]); fail_task(r,t,"fork failed"); return; }
    if (!pid) {
        close(sock[0]);
        signal(SIGTERM,SIG_DFL); signal(SIGINT,SIG_DFL);
        if (setpgid(0,0) || prctl(PR_SET_PDEATHSIG,SIGKILL) || getppid()!=parent) _exit(125);
        if (sock[1]!=3 && dup2(sock[1],3)<0) _exit(125);
        fcntl(3,F_SETFD,FD_CLOEXEC);
#ifdef SYS_close_range
        if (syscall(SYS_close_range,4u,~0u,0)<0)
#endif
            for (int i=4;i<65536;i++) close(i);
        char start=0;
        if (read(3,&start,1)!=1 || start!='1') _exit(125);
        limits(t);
        J *reply=execute(r,t);
        _exit(reply && send_reply(3,reply)?0:126);
    }
    close(sock[1]);
    setpgid(pid,pid);
    t->pid=pid; t->fd=sock[0];
    Error e={0};
    bool attached=group_enter(r,t,e);
    event(r,t,"worker_start",D("pid",N(pid),"cgroup_path",S(t->group)));
    if (!attached || send(t->fd,"1",1,MSG_NOSIGNAL)!=1) {
        fail_task(r,t,*e?e:"worker startup failed"); return;
    }
    event(r,t,"worker_limits",D("pid",N(pid),"cgroup",group_info(t),
        "limits",D("cpu_seconds",N(number(t->spec,"cpu_seconds",2)),
        "address_space_bytes",N(number(t->spec,"memory_mib",96)*MIB))));
#else
    /* MinGW smoke tests run only the portable, non-privileged operations. */
    if (EQ(t->op,"crash") || (EQ(t->op,"crash_once") && t->attempts==1))
        handle(r,t,NULL,EQ(t->op,"crash")?43:42);
    else handle(r,t,execute(r,t),0);
#endif
}
void dispatch(Run *r,const Choice *choice) {
    Task *t=choice->next;
    int mem=(int)number(t->spec,"memory_mib",96);
    if (t->model && !route(r,t,true)) return;
    wait_reason(r,t,"","");
    t->held=true;
    r->last_grant=now();
    if (!t->resumed) {
        t->attempts++; t->deadline=now()+number(t->spec,"timeout",5);
    }
    t->resumed=false; t->error[0]=0;
    Pool *p=r->pool;
    p->reserved+=mem; r->reserved+=mem;
    if (t->model) { p->models++; r->models++; }
    t->dispatch_seq=r->seq+1;
    J *row=D("active",N(p->busy),"active_after",N(p->busy+1),
        "local_active",N(r->active+1),"local_reserved_mib",N(r->reserved),"reserved_mib",N(p->reserved),
        "model_slots_used",N(p->models),"pressure_avg10",D("memory",N(p->pressure),"cpu",N(p->cpu),"io",N(p->io)));
    if (t->model) put(row,"inference",route_info(p,t));
    explain_choice(choice,row);
    event(r,t,"dispatch",row);
    p->busy++; r->active++;
    change(r,t,RUNNING,NULL);
    if (t->peer) peer_step(r,t); else launch_worker(r,t);
}
