#include "agentos.h"
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>
#include <errno.h>
#include <sys/time.h>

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

struct agentos_client {
    char *path;
    Error error;
    bool timed_out;
};

agentos_client *agentos_client_new(const char *path) {
    agentos_client *c=calloc(1,sizeof *c);
    if (!c) return NULL;
    c->path=path?strdup(path):default_path("control.sock");
    if (!c->path) { free(c); return NULL; }
    return c;
}
void agentos_client_free(agentos_client *c) {
    if (c) { free(c->path); free(c); }
}
const char *agentos_error(const agentos_client *c) { return c?c->error:"invalid client"; }
int agentos_timed_out(const agentos_client *c) { return c && c->timed_out; }
static void io_error(agentos_client *c,int code) {
    c->timed_out=code==EAGAIN || code==EWOULDBLOCK || code==ETIMEDOUT;
    reject(c->error,"%s",c->timed_out?"request timed out":strerror(code));
}
static bool send_packet(agentos_client *c,int fd,J *q) {
    char *packet=encode(q);
    if (!packet) return reject(c->error,"cannot encode request");
    size_t size=strlen(packet);
    if (size>=MAX_PAYLOAD) { free(packet); return reject(c->error,"request exceeds 16 MiB"); }
    packet[size++]='\n';
    for (size_t offset=0;offset<size;) {
        ssize_t n=send(fd,packet+offset,size-offset,MSG_NOSIGNAL);
        if (n<0 && errno==EINTR) continue;
        if (n<=0) { io_error(c,n<0?errno:EPIPE); free(packet); return false; }
        offset+=(size_t)n;
    }
    free(packet);
    return true;
}
/* A watch can contain arbitrarily many events. Bound each frame separately. */
static J *read_frame(agentos_client *c,FILE *f) {
    size_t n=0,cap=4096;
    char *line=malloc(cap);
    J *frame=NULL;
    if (!line) { io_error(c,ENOMEM); return NULL; }
    for (;;) {
        int ch=getc_unlocked(f);
        if (ch==EOF) {
            if (ferror(f) && errno==EINTR) { clearerr(f); continue; }
            if (ferror(f)) io_error(c,errno);
            else reject(c->error,"daemon disconnected before completing request");
            break;
        }
        if (ch=='\n') {
            line[n]=0;
            frame=parse(line);
            if (!frame) reject(c->error,"invalid daemon JSON");
            break;
        }
        if (!ch || n>=MAX_PAYLOAD-1) { reject(c->error,"invalid or oversized daemon frame"); break; }
        if (n+1>=cap) {
            char *p=realloc(line,cap*2);
            if (!p) { io_error(c,ENOMEM); break; }
            cap*=2; line=p;
        }
        line[n++]=(char)ch;
    }
    free(line);
    return frame;
}
/* q is borrowed. CLI and SDK share framing, timeouts and watch handling. */
J *client_exchange(agentos_client *c,J *q,int timeout,agentos_event_fn cb,void *user) {
    if (!c) return NULL;
    c->error[0]=0; c->timed_out=false;
    if (timeout<0 || !isobj(q) || !*str(q,"op") || (EQ(str(q,"op"),"watch") && !cb)) {
        reject(c->error,"invalid request, timeout or missing watch callback"); return NULL;
    }
    int fd=unix_socket(c->path,false);
    if (fd<0) { io_error(c,errno); return NULL; }
    struct timeval tv={timeout,0};
    if (timeout && (setsockopt(fd,SOL_SOCKET,SO_RCVTIMEO,&tv,sizeof tv) ||
                    setsockopt(fd,SOL_SOCKET,SO_SNDTIMEO,&tv,sizeof tv))) {
        io_error(c,errno); close(fd); return NULL;
    }
    if (!send_packet(c,fd,q)) { close(fd); return NULL; }
    FILE *f=fdopen(fd,"r");
    if (!f) { io_error(c,errno); close(fd); return NULL; }
    J *out=NULL, *frame;
    while ((frame=read_frame(c,f))) {
        J *event=get(frame,"event");
        if (event && cb) {
            char *json=encode(event);
            drop(frame);
            if (!json) { io_error(c,ENOMEM); break; }
            int stop=cb(json,user);
            free(json);
            if (stop) { out=B(true); break; }
            continue;
        }
        if (flag(frame,"ok") && get(frame,"result"))
            out=cJSON_DetachItemFromObjectCaseSensitive(frame,"result");
        else reject(c->error,"%s",*str(frame,"error")?str(frame,"error"):"invalid daemon reply");
        drop(frame);
        break;
    }
    fclose(f);
    return out;
}
static char *json_call(agentos_client *c,J *q,int timeout) {
    J *reply=client_exchange(c,q,timeout,NULL,NULL);
    drop(q);
    if (!reply) return NULL;
    char *s=encode(reply);
    drop(reply);
    if (!s) io_error(c,ENOMEM);
    return s;
}
static J *submission(const char *op,const char *workflow,const char *options) {
    J *q=options?parse(options):OBJ(), *wf=parse(workflow);
    if (!isobj(q) || !isobj(wf)) { drop(q); drop(wf); return NULL; }
    put(q,"op",S(op)); put(q,"workflow",wf);
    return q;
}
char *agentos_request(agentos_client *c,const char *request,int timeout) {
    return json_call(c,parse(request),timeout);
}
char *agentos_status(agentos_client *c) { return json_call(c,D("op",S("status")),15); }
char *agentos_submit(agentos_client *c,const char *workflow,const char *options) {
    return json_call(c,submission("submit",workflow,options),15);
}
char *agentos_validate(agentos_client *c,const char *workflow,const char *options) {
    return json_call(c,submission("validate",workflow,options),15);
}
char *agentos_wait(agentos_client *c,const char *id,int timeout) {
    return json_call(c,D("op",S("wait"),"workflow_id",S(id)),timeout);
}
char *agentos_result(agentos_client *c,const char *id) {
    return json_call(c,D("op",S("result"),"workflow_id",S(id)),15);
}
char *agentos_cancel(agentos_client *c,const char *id) {
    return json_call(c,D("op",S("cancel"),"workflow_id",S(id)),15);
}
char *agentos_run(agentos_client *c,const char *workflow,const char *options) {
    J *q=submission("submit",workflow,options);
    J *ack=client_exchange(c,q,15,NULL,NULL);
    drop(q);
    if (!ack) return NULL;
    char *result=agentos_wait(c,str(ack,"id"),0);
    drop(ack);
    return result;
}
int agentos_watch(agentos_client *c,const char *id,int after,agentos_event_fn cb,void *user) {
    J *q=D("op",S("watch"),"workflow_id",S(id),"after",N(after));
    J *reply=client_exchange(c,q,0,cb,user);
    drop(q);
    if (!reply) return -1;
    int stopped=cJSON_IsTrue(reply);
    drop(reply);
    return stopped;
}
