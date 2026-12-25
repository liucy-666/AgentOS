#include "agentos.h"
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <sqlite3.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#define MAX_JOBS 128
#define MAX_CLIENTS 64
typedef struct { char id[17]; Run run; bool cancelled; } Job;
typedef struct {
    sqlite3 *db;
    Pool pool;
    J *defaults;
    Job *jobs[MAX_JOBS];
    int active;
} Service;
typedef struct {
    int fd;
    char *buf;
    size_t size,offset;
    J *request;
    bool again, killing;
    double deadline;
} Client;
static volatile sig_atomic_t stopping;
static void shutdown_signal(int sig) { (void)sig; stopping=1; }
static bool sql(Service *s,const char *query) {
    if (sqlite3_exec(s->db,query,NULL,NULL,NULL)==SQLITE_OK) return true;
    fprintf(stderr,"SQLite: %s\n",sqlite3_errmsg(s->db)); return false;
}
static sqlite3_stmt *prepare(Service *s,const char *q,const char *id) {
    sqlite3_stmt *st=NULL;
    if (sqlite3_prepare_v2(s->db,q,-1,&st,NULL)!=SQLITE_OK) {
        fprintf(stderr,"SQLite: %s\n",sqlite3_errmsg(s->db));
        stopping=1; return NULL;
    }
    if (id) sqlite3_bind_text(st,1,id,-1,SQLITE_TRANSIENT);
    return st;
}
static const char *col(sqlite3_stmt *st,int i) {
    const unsigned char *s=sqlite3_column_text(st,i);
    return s?(const char *)s:"";
}
static void bind_json(sqlite3_stmt *st,int i,J *v) {
    char *buf=encode(v);
    if (buf) sqlite3_bind_text(st,i,buf,-1,free);
}
static Job *find(Service *s,const char *id) {
    for (int i=0;i<MAX_JOBS;i++) if (s->jobs[i] && EQ(id,s->jobs[i]->id)) return s->jobs[i];
    return NULL;
}
static void remove_job(Service *s,int i) {
    Job *job=s->jobs[i];
    free_run(&job->run); free(job);
    s->jobs[i]=NULL; s->active--;
}
static int vacant(Service *s) {
    for (int i=0;i<MAX_JOBS;i++) if (!s->jobs[i]) return i;
    return -1;
}
/* State and all mailbox changes in a turn commit together with their events. */
static bool checkpoint(Service *s,Job *job,const char *status,J *result) {
    Run *r=&job->run;
    sqlite3_stmt *st=prepare(s,"UPDATE jobs SET status=?2,snap=?3,answer=?4 WHERE id=?1",job->id);
    J *snap=snapshot(r);
    sqlite3_bind_text(st,2,status,-1,SQLITE_TRANSIENT);
    bind_json(st,3,snap); drop(snap);
    if (result) bind_json(st,4,result);
    bool ok=sqlite3_step(st)==SQLITE_DONE;
    sqlite3_finalize(st);
    st=prepare(s,"INSERT INTO events VALUES(?1,?2,?3)",job->id);
    EACH(ev,r->pending) {
        sqlite3_bind_int(st,2,(int)number(ev,"seq",0));
        bind_json(st,3,ev);
        if (sqlite3_step(st)!=SQLITE_DONE) { ok=false; break; }
        sqlite3_reset(st);
    }
    sqlite3_finalize(st);
    if (ok) { drop(r->pending); r->pending=ARR(); r->dirty=false; }
    return ok;
}
static bool persist(Service *s,Job *job,bool done) {
    Run *r=&job->run;
    J *result=done?summary(r):NULL;
    const char *status=!done?"RUNNING":job->cancelled?"CANCELLED":
        number(get(result,"counts"),"SUCCEEDED",0)==r->count?"SUCCEEDED":"FAILED";
    if (done) event(r,NULL,"complete",D("status",S(status),"counts",copy(get(result,"counts"))));
    bool ok=sql(s,"BEGIN IMMEDIATE") && checkpoint(s,job,status,result) && sql(s,"COMMIT");
    if (!ok) { sql(s,"ROLLBACK"); stopping=1; }
    drop(result); return ok;
}
/* Group ownership is committed independently of the next scheduling
 * checkpoint. The child is still waiting on its start socket at CONFIRM. */
static bool track_group(void *ctx,const char *id,const char *root,const char *name,
                        uint64_t inode,GroupAction action) {
    Service *s=ctx;
    const char *q=action==GROUP_RESERVE?
        "INSERT INTO worker_groups(id,root,name,inode) VALUES(?1,?2,?3,0)":
        action==GROUP_CONFIRM?
        "UPDATE worker_groups SET inode=?4 WHERE id=?1 AND root=?2 AND name=?3 AND inode=0":
        "DELETE FROM worker_groups WHERE id=?1 AND root=?2 AND name=?3";
    sqlite3_stmt *st=prepare(s,q,id);
    if (!st) return false;
    sqlite3_bind_text(st,2,root,-1,SQLITE_TRANSIENT);
    sqlite3_bind_text(st,3,name,-1,SQLITE_TRANSIENT);
    if (action==GROUP_CONFIRM) sqlite3_bind_int64(st,4,(sqlite3_int64)inode);
    bool ok=sqlite3_step(st)==SQLITE_DONE && sqlite3_changes(s->db)==1;
    sqlite3_finalize(st);
    return ok;
}
static void bind_job(Service *s,Job *job) {
    Run *r=&job->run;
    snprintf(r->workflow_id,sizeof r->workflow_id,"%s",job->id);
    r->track_group=track_group; r->registry=s;
}
static bool recover_groups(Service *s) {
    const char *root=str(s->defaults,"cgroup_root");
    for (;;) {
        sqlite3_stmt *st=prepare(s,"SELECT id,root,name,inode FROM worker_groups LIMIT 1",NULL);
        if (!st) return false;
        int rc=sqlite3_step(st);
        if (rc!=SQLITE_ROW) { sqlite3_finalize(st); return rc==SQLITE_DONE; }
        char *id=strdup(col(st,0)), *name=strdup(col(st,2));
        uint64_t inode=(uint64_t)sqlite3_column_int64(st,3);
        bool owned=id && name && strlen(id)==16 && strspn(id,"0123456789abcdef")==16 &&
            *root && EQ(root,col(st,1));
        sqlite3_finalize(st);
        bool ok=owned && drain_group(root,id,name,inode) && track_group(s,id,root,name,0,GROUP_FORGET);
        if (!ok) fprintf(stderr,"recovery: cannot verify or drain worker cgroup under current delegation\n");
        else fprintf(stderr,"recovery: reconciled %s\n",name);
        free(id); free(name);
        if (!ok) return false;
    }
}
static bool recover(Service *s) {
    if (!recover_groups(s)) return false;
    sqlite3_stmt *st=prepare(s,"SELECT id,wf,opts,snap FROM jobs WHERE status='RUNNING' ORDER BY created",NULL);
    while (sqlite3_step(st)==SQLITE_ROW) {
        int i=vacant(s);
        if (i<0) { sqlite3_finalize(st); return false; }
        Job *job=calloc(1,sizeof *job);
        snprintf(job->id,sizeof job->id,"%s",col(st,0));
        J *wf=parse(col(st,1)), *opts=parse(col(st,2)), *snap=parse(col(st,3));
        /* Trust only the current daemon's delegation, never a stored path. */
        cJSON_DeleteItemFromObjectCaseSensitive(opts,"cgroup_root");
        if (get(s->defaults,"cgroup_root")) put(opts,"cgroup_root",copy(get(s->defaults,"cgroup_root")));
        Error e={0};
        bool ok=init_run(&job->run,&s->pool,wf,opts,NULL,e);
        if (ok) {
            bind_job(s,job);
            if (strlen(job->id)!=16 || strspn(job->id,"0123456789abcdef")!=16 ||
                (get(snap,"workflow_id") && !EQ(str(snap,"workflow_id"),job->id)))
                ok=reject(e,"workflow id mismatch");
            else ok=restore_run(&job->run,snap,e);
        }
        drop(wf); drop(opts); drop(snap);
        if (!ok) {
            fprintf(stderr,"recovery: %s\n",e);
            free_run(&job->run); free(job); sqlite3_finalize(st); return false;
        }
        event(&job->run,NULL,"recovered",NULL);
        s->jobs[i]=job; s->active++;
    }
    sqlite3_finalize(st); return !stopping;
}
static J *submit(Service *s,J *q,bool validate) {
    const char *request=str(q,"request_id");
    if (get(q,"request_id") && (!request[strspn(request," \t\r\n")] || strlen(request)>128))
        return failure("invalid request_id");
    if (get(q,"priority_inheritance") && !cJSON_IsBool(get(q,"priority_inheritance")))
        return failure("invalid priority_inheritance");
    J *opts=copy(s->defaults), *wf=get(q,"workflow");
    EACH(v,q) {
        if (cJSON_IsNull(v)) continue;
        if (one_of(v->string,"workers model_slots token_budget wall_seconds")) {
            if (!integer(v,1,INT_MAX)) { drop(opts); return failure("invalid capacity"); }
        } else if (!one_of(v->string,"policy peer_wait priority_inheritance")) continue;
        put(opts,v->string,copy(v));
    }
    if (get(q,"yield_on_receive") && !cJSON_IsBool(get(q,"yield_on_receive"))) {
        drop(opts); return failure("invalid yield_on_receive");
    }
    if (flag(q,"yield_on_receive") && get(opts,"peer_wait") && !EQ(str(opts,"peer_wait"),"always")) {
        drop(opts); return failure("conflicting peer wait options");
    }
    if (!get(opts,"peer_wait")) put(opts,"peer_wait",S(flag(q,"yield_on_receive")?"always":
        EQ(str(opts,"policy"),"adaptive")?"on-demand":"block"));
    if (!get(opts,"priority_inheritance")) put(opts,"priority_inheritance",B(EQ(str(opts,"policy"),"adaptive")));
    if (*request) {
        sqlite3_stmt *st=prepare(s,"SELECT id,status,wf,opts FROM jobs WHERE request_id=?1",request);
        if (sqlite3_step(st)==SQLITE_ROW) {
            J *w=parse(col(st,2)), *o=parse(col(st,3));
            /* Options saved before this switch existed still deduplicate. */
            if (o && !get(o,"priority_inheritance")) put(o,"priority_inheritance",B(EQ(str(o,"policy"),"adaptive")));
            bool same=cJSON_Compare(w,wf,1) && cJSON_Compare(o,opts,1);
            drop(w); drop(o);
            if (!same || !validate) {
                J *out=same?D("id",S(col(st,0)),"status",S(col(st,1)),"reused",B(true)):failure("request_id conflict");
                sqlite3_finalize(st); drop(opts); return out;
            }
        }
        sqlite3_finalize(st);
    }
    Error e={0};
    Job *job=calloc(1,sizeof *job);
    if (!job || !init_run(&job->run,&s->pool,wf,opts,NULL,e)) {
        free(job); drop(opts); return failure("%s",*e?e:"out of memory");
    }
    int i=vacant(s);
    if (validate || i<0) {
        free_run(&job->run); free(job);
        if (validate) return D("valid",B(true),"tasks",N(len(get(wf,"tasks"))),"options",opts);
        drop(opts); return failure("submission queue full");
    }
    unsigned char rnd[8]; sqlite3_randomness(sizeof rnd,rnd);
    for (int k=0;k<8;k++) sprintf(job->id+2*k,"%02x",rnd[k]);
    /* The daemon assigns the public id only after validation and deduplication. */
    bind_job(s,job);
    EACH(ev,job->run.pending) put(ev,"workflow_id",S(job->id));
    bool ok=sql(s,"BEGIN IMMEDIATE");
    if (ok) {
        sqlite3_stmt *st=prepare(s,"INSERT INTO jobs(id,request_id,wf,opts,status,created) VALUES(?1,?2,?3,?4,'RUNNING',?5)",job->id);
        if (*request) sqlite3_bind_text(st,2,request,-1,SQLITE_TRANSIENT);
        bind_json(st,3,wf); bind_json(st,4,opts);
        sqlite3_bind_int64(st,5,time(NULL));
        ok=sqlite3_step(st)==SQLITE_DONE;
        sqlite3_finalize(st);
    }
    drop(opts);
    if (!ok || !checkpoint(s,job,"RUNNING",NULL) || !sql(s,"COMMIT")) {
        sql(s,"ROLLBACK"); free_run(&job->run); free(job);
        return failure("could not commit submission");
    }
    s->jobs[i]=job; s->active++;
    return D("id",S(job->id),"status",S("QUEUED"));
}
static J *overview(Service *s,bool top) {
    Pool *p=&s->pool;
    J *status=doctor(str(s->defaults,"cgroup_root"));
    put(status,"system",copy(status));
    put(status,"workers",N(p->workers)); put(status,"busy_workers",N(p->busy));
    put(status,"memory_mib",N(p->memory)); put(status,"reserved_mib",N(p->reserved));
    put(status,"active_workflows",N(s->active)); put(status,"pid",N(getpid()));
    put(status,"model_slots",N(p->slots));
    put(status,"inference",inference_status(p));
    put(status,"adaptive",D("limit",N(p->limit),"reason",S(p->reason),"free_mib",N(p->free_mib)));
    if (!top) return status;
    J *items=ARR();
    for (int i=0;i<MAX_JOBS;i++) if (s->jobs[i]) {
        Run *r=&s->jobs[i]->run;
        J *counts=OBJ();
        for (int k=0;k<r->count;k++) {
            const char *key=state_name(r->tasks[k]->state);
            put(counts,key,N(number(counts,key,0)+1));
        }
        add(items,D("id",S(s->jobs[i]->id),"states",counts,"workers",N(r->active),"tokens",N((double)r->tokens),
                    "reserved_mib",N(r->reserved),"policy",S(r->policy),"peer_wait",S(r->wait),
                    "priority_inheritance",B(r->inherit)));
    }
    return D("status",status,"workflows",items);
}
static J *handle(Service *s,J *q,bool *killing) {
    const char *op=str(q,"op"), *id=str(q,"workflow_id");
    if (one_of(op,"submit validate")) return submit(s,q,EQ(op,"validate"));
    if (one_of(op,"status top")) return overview(s,EQ(op,"top"));
    if (EQ(op,"ps") && !*id) {
        sqlite3_stmt *st=prepare(s,"SELECT id,status,created FROM jobs ORDER BY created DESC LIMIT 128",NULL);
        J *a=ARR();
        while (sqlite3_step(st)==SQLITE_ROW) add(a,D("id",S(col(st,0)),"status",S(col(st,1)),"created",N(sqlite3_column_double(st,2))));
        sqlite3_finalize(st); return a;
    }
    Job *job=find(s,id);
    if (*killing) {
        Task *t=job?lookup(&job->run,str(q,"task_id")):NULL;
        if (t && t->terminate_at) return NULL;
        return D("state",S("CANCELLED"));
    }
    if (EQ(op,"watch")) {
        if (get(q,"after") && !integer(get(q,"after"),0,INT_MAX)) return failure("invalid event cursor");
        sqlite3_stmt *st=prepare(s,"SELECT data FROM events WHERE id=?1 AND seq>?2 ORDER BY seq LIMIT 1",id);
        sqlite3_bind_int(st,2,(int)number(q,"after",0));
        J *ev=sqlite3_step(st)==SQLITE_ROW?parse(col(st,0)):NULL;
        sqlite3_finalize(st);
        if (ev) { put(q,"after",copy(get(ev,"seq"))); return D("event",ev); }
        if (job) return NULL;
    }
    if (EQ(op,"wait") && job) return NULL;
    if (one_of(op,"cancel pause resume kill reprioritize")) {
        if (!job) return failure("workflow not active");
        if (EQ(op,"cancel")) {
            job->cancelled=true; cancel_run(&job->run,"workflow cancelled");
            if (!persist(s,job,true)) return failure("database error");
            return D("id",S(id),"status",S("CANCELLED"));
        }
        Error e={0};
        Task *t=lookup(&job->run,str(q,"task_id"));
        int priority=integer(get(q,"priority"),-10,10)?get(q,"priority")->valueint:99;
        if (!control(&job->run,t,op,priority,e)) return failure("%s",e);
        if (!persist(s,job,false)) return failure("database error");
        if (t->terminate_at) { *killing=true; return NULL; }
        return D("state",S(state_name(t->state)));
    }
    sqlite3_stmt *st=prepare(s,"SELECT status,answer,snap FROM jobs WHERE id=?1",id);
    J *out=NULL;
    if (sqlite3_step(st)!=SQLITE_ROW) out=failure("unknown workflow");
    else if (one_of(op,"result wait")) {
        J *answer=parse(col(st,1));
        out=D("id",S(id),"status",S(col(st,0)),"result",answer?answer:NIL());
    } else if (one_of(op,"ps pstree inspect")) {
        J *snap=parse(col(st,2)), *rows=get(snap,"tasks");
        if (EQ(op,"inspect")) {
            EACH(v,rows) if (EQ(str(v,"id"),str(q,"task_id"))) { out=copy(v); break; }
            if (!out) out=failure("unknown agent");
        } else out=copy(rows);
        drop(snap);
    } else if (EQ(op,"watch")) out=NIL();
    else out=failure("unknown operation");
    sqlite3_finalize(st); return out;
}

static void close_client(Client *c) {
    close(c->fd); free(c->buf); drop(c->request); *c=(Client){.fd=-1};
}
static void service_client(Service *s,Client *c) {
    if (!c->request) {
        if (now()>c->deadline) { close_client(c); return; }
        char block[16384];
        ssize_t nr=recv(c->fd,block,sizeof block,0);
        if (nr<0 && (errno==EAGAIN || errno==EINTR)) return;
        if (nr<=0 || c->size+(size_t)nr>MAX_PAYLOAD || memchr(block,0,nr)) { close_client(c); return; }
        char *buf=realloc(c->buf,c->size+nr+1);
        if (!buf) { close_client(c); return; }
        c->buf=buf; memcpy(buf+c->size,block,nr); c->size+=nr; buf[c->size]=0;
        if (!memchr(block,'\n',nr)) return;
        c->request=parse(buf);
        free(buf); c->buf=NULL; c->size=0;
        if (!c->request) c->request=OBJ();
    }
    if (!c->buf) {
        char ch;
        if (recv(c->fd,&ch,1,MSG_PEEK)==0) { close_client(c); return; }
        J *out=handle(s,c->request,&c->killing);
        if (!out) return;
        c->again=EQ(str(c->request,"op"),"watch") && get(out,"event");
        /* A successful inspect also carries an error field for a failed task.
         * Only failure() returns an object containing just the error. */
        bool failed=isobj(out) && len(out)==1 && isstr(get(out,"error"));
        J *resp=c->again?out:failed?
            D("ok",B(false),"error",copy(get(out,"error"))):D("ok",B(true),"result",out);
        if (failed) drop(out);
        char *json=encode(resp);
        drop(resp);
        if (!json) { close_client(c); return; }
        c->buf=format("%s\n",json); free(json);
        c->size=strlen(c->buf); c->offset=0; c->deadline=now()+10;
    }
    ssize_t nw=send(c->fd,c->buf+c->offset,c->size-c->offset,MSG_NOSIGNAL);
    if (nw<0 && (errno==EAGAIN || errno==EINTR) && now()<c->deadline) return;
    if (nw<=0) { close_client(c); return; }
    c->offset+=(size_t)nw;
    if (c->offset==c->size) {
        if (!c->again) close_client(c);
        else { free(c->buf); c->buf=NULL; }
    }
}
static int private_lock(const char *file) {
    char *dir=format("%s",file), *slash=strrchr(dir,'/');
    if (!slash || slash==dir) { free(dir); return -1; }
    *slash=0;
    for (char *p=dir+1;*p;p++) if (*p=='/') { *p=0; mkdir(dir,0700); *p='/'; }
    mkdir(dir,0700);
    struct stat st;
    bool trusted=!lstat(dir,&st) && S_ISDIR(st.st_mode) && st.st_uid==getuid() && !(st.st_mode&077);
    free(dir);
    if (!trusted) return -1;
    char *lock=format("%s.lock",file);
    int fd=open(lock,O_WRONLY|O_CREAT|O_CLOEXEC|O_NOFOLLOW,0600);
    free(lock);
    if (fd>=0 && !flock(fd,LOCK_EX|LOCK_NB)) return fd;
    if (fd>=0) close(fd);
    return -1;
}
static bool systemd_root(char *dir) {
    char *raw=read_path("/proc/self/cgroup",4096);
    if (!raw || strncmp(raw,"0::/",4) || strstr(raw,"..")) { free(raw); return false; }
    raw[strcspn(raw,"\n")]=0;
    if (!EQ(strrchr(raw,'/'),"/relayos.service")) { free(raw); return false; }
    snprintf(dir,PATH_MAX,"/sys/fs/cgroup%s",raw+3); free(raw);
    char path[PATH_MAX+40];
    snprintf(path,sizeof path,"%s/daemon",dir);
    if (mkdir(path,0700) && errno!=EEXIST) return false;
    snprintf(path,sizeof path,"%s/daemon/cgroup.procs",dir);
    FILE *f=fopen(path,"w");
    if (!f) return false;
    fprintf(f,"%d",getpid());
    if (fclose(f)) return false;
    snprintf(path,sizeof path,"%s/cgroup.subtree_control",dir);
    f=fopen(path,"w");
    if (!f) return false;
    fputs("+cpu +memory +pids",f);
    return !fclose(f);
}
static void schedule(Service *s) {
    static int first;
    int start=first;
    double oldest=now();
    bool chosen=false;
    for (int i=0;i<MAX_JOBS;i++) {
        Job *job=s->jobs[i];
        if (!job || job->run.active || !EQ(job->run.policy,"adaptive")) continue;
        if (!chosen || job->run.last_grant<oldest) { chosen=true; start=i; oldest=job->run.last_grant; }
    }
    for (int n=0;n<MAX_JOBS;n++) {
        int i=(start+n)%MAX_JOBS;
        Job *job=s->jobs[i];
        if (!job) continue;
        if (job->cancelled) { remove_job(s,i); continue; }
        bool done=tick(&job->run);
        if ((job->run.dirty || done) && !persist(s,job,done)) break;
        if (done) remove_job(s,i);
    }
    first=(start+1)%MAX_JOBS;
}
static int serve(Service *s,int listener) {
    Client clients[MAX_CLIENTS];
    for (int i=0;i<MAX_CLIENTS;i++) clients[i]=(Client){.fd=-1};
    if (!recover(s)) return 2;
    signal(SIGTERM,shutdown_signal); signal(SIGINT,shutdown_signal); signal(SIGPIPE,SIG_IGN);
    while (!stopping) {
        for (int i=0;i<MAX_CLIENTS;i++) if (clients[i].fd<0) {
            int fd=accept4(listener,NULL,NULL,SOCK_NONBLOCK|SOCK_CLOEXEC);
            if (fd<0) break;
            struct ucred peer; socklen_t n=sizeof peer;
            if (getsockopt(fd,SOL_SOCKET,SO_PEERCRED,&peer,&n) || peer.uid!=getuid()) { close(fd); continue; }
            clients[i]=(Client){.fd=fd,.deadline=now()+10};
        }
        for (int i=0;i<MAX_CLIENTS;i++) if (clients[i].fd>=0) service_client(s,&clients[i]);
        if (!stopping) schedule(s);
        delay_ms(s->active?2:10);
    }
    for (int i=0;i<MAX_CLIENTS;i++) if (clients[i].fd>=0) close_client(&clients[i]);
    return 0;
}
int daemon_cli(int argc,char **argv) {
    umask(0077);
    Service svc={0}; Service *s=&svc;
    int rc=2,listener=-1,lock1=-1,lock2=-1;
    char *sock=default_path("control.sock"), *db=default_path("checkpoints-c.sqlite3");
    char group[PATH_MAX];
    const char *root=getenv("AGENTOS_CGROUP_ROOT");
    J *o=D("policy",S("aware"),"durable",B(true));
    s->defaults=o;
    for (int i=1;i<argc;i++) {
        const char *k=argv[i];
        if (EQ(k,"--help")) {
            puts("relayosd [--socket PATH] [--database PATH] [--workers N] [--per-workflow-workers N] [--model-slots N]\n"
                 "  [--memory-mib N] [--memory-pressure PERCENT] [--no-compression] [--cgroup-root PATH | --systemd]");
            rc=0; goto end;
        } else if (EQ(k,"--no-compression")) put(o,"no_compression",B(true));
        else if (EQ(k,"--systemd")) { if (!systemd_root(group)) goto end; root=group; }
        else if (++i>=argc) goto end;
        else if (EQ(k,"--socket")) { free(sock); sock=format("%s",argv[i]); }
        else if (EQ(k,"--database")) { free(db); db=format("%s",argv[i]); }
        else if (EQ(k,"--cgroup-root")) root=argv[i];
        else if (!one_of(k,"--workers --per-workflow-workers --model-slots --memory-mib --memory-pressure") ||
                 !launch_option(o,k,argv[i])) goto end;
    }
    if (root && *root) {
        if (!group_valid(root)) { fprintf(stderr,"delegated cgroup required\n"); goto end; }
        char resolved[PATH_MAX];
        if (!realpath(root,resolved)) goto end;
        put(o,"cgroup_root",S(resolved));
    }
    int workers=(int)number(o,"workers",4), local=(int)number(o,"per_workflow_workers",workers<2?1:2);
    int slots=(int)number(o,"model_slots",workers<2?1:2);
    if (local>workers || slots>workers) goto end;
    pool_init(&s->pool,workers,(int)number(o,"memory_mib",768),slots);
    if (!s->pool.backends) {
        fprintf(stderr,"invalid model backends, AGENTOS_MODEL_CAPACITY or AGENTOS_KV_ROUTING\n");
        goto end;
    }
    put(o,"workers",N(local)); put(o,"model_slots",N(slots));
    lock1=private_lock(sock); lock2=private_lock(db);
    if (lock1<0 || lock2<0) { fprintf(stderr,"use private user-owned directories and one daemon per database/socket\n"); goto end; }
    struct stat st;
    if (!lstat(sock,&st) && (!S_ISSOCK(st.st_mode) || st.st_uid!=getuid() || unlink(sock))) goto end;
    if (!lstat(db,&st) && (!S_ISREG(st.st_mode) || st.st_uid!=getuid() || (st.st_mode&077))) goto end;
    if (sqlite3_open(db,&s->db)!=SQLITE_OK ||
        !sql(s,"PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;"
            "CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,request_id TEXT UNIQUE,wf TEXT NOT NULL,"
            "opts TEXT NOT NULL,status TEXT NOT NULL,created INTEGER NOT NULL,snap TEXT,answer TEXT);"
            "CREATE TABLE IF NOT EXISTS worker_groups(id TEXT NOT NULL,root TEXT NOT NULL,name TEXT PRIMARY KEY,inode INTEGER NOT NULL);"
            "CREATE TABLE IF NOT EXISTS events(id TEXT,seq INTEGER,data TEXT NOT NULL,PRIMARY KEY(id,seq));")) goto end;
    listener=unix_socket(sock,true);
    if (listener<0 || chmod(sock,0600)) { perror(sock); goto end; }
    printf("relayosd listening on %s\n",sock); fflush(stdout);
    rc=serve(s,listener);
end:
    for (int i=0;i<MAX_JOBS;i++) if (s->jobs[i]) remove_job(s,i);
    if (listener>=0) { close(listener); unlink(sock); }
    if (s->db) sqlite3_close(s->db);
    if (lock1>=0) close(lock1);
    if (lock2>=0) close(lock2);
    drop(o); free(db); free(sock); pool_free(&s->pool);
    if (rc) fprintf(stderr,"relayosd: startup or persistence error\n");
    return rc;
}
