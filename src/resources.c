#include "agentos.h"
#include <math.h>
#ifndef _WIN32
#include <sys/stat.h>
#include <sys/utsname.h>
#include <sys/random.h>
#include <fcntl.h>
#ifdef __linux__
#include <linux/magic.h>
#include <sys/vfs.h>
#endif
#include <unistd.h>
#include <errno.h>
#endif

void pool_init(Pool *p,int workers,int memory,int slots) {
    *p=(Pool){.workers=workers,.memory=memory,.slots=slots,.limit=workers,.free_mib=-1,
              .events=-1,.reason="capacity",.backends=ARR()};
    const char *urls=getenv("AGENTOS_MODEL_BACKENDS");
    if (!urls) return;
    char *buf=format("%s",urls);
    for (char *s=strtok(buf,",");s;s=strtok(NULL,",")) {
        while (*s==' ') s++;
        if (*s) add(p->backends,D("url",S(s),"prefix",ARR()));
    }
    free(buf);
}
void pool_free(Pool *p) { drop(p->backends); }
void route(Run *r,Task *t,bool acquire) {
    if (!t->model || !len(r->pool->backends)) return;
    if (!acquire && t->backend<0) return;
    J *backends=r->pool->backends;
    if (acquire) {
        int best=-1,i=0;
        EACH(b,backends) {
            if (!flag(b,"busy")) {
                int k=0;
                J *prefix=get(b,"prefix");
                while (k<t->ctx.count && k<len(prefix)) {
                    Slice v=t->ctx.item[k];
                    char key[128];
                    snprintf(key,sizeof key,"%s:%zu:%zu",block_key(v.block),v.off,v.size);
                    if (!EQ(key,text(at(prefix,k)))) break;
                    k++;
                }
                if (k>best) { best=k; t->backend=i; }
            }
            i++;
        }
        if (t->backend>=0) put(at(backends,t->backend),"busy",B(true));
    } else {
        J *b=at(backends,t->backend);
        put(b,"busy",B(false));
        if (t->result) {
            J *prefix=ARR();
            for (int i=0;i<t->ctx.count;i++) {
                Slice v=t->ctx.item[i];
                char *key=format("%s:%zu:%zu",block_key(v.block),v.off,v.size);
                add(prefix,S(key)); free(key);
            }
            put(b,"prefix",prefix);
        }
        t->backend=-1;
    }
}
#ifndef _WIN32
static double measure(const char *dir,const char *name) {
    char path[PATH_MAX];
    snprintf(path,sizeof path,"%s/%s",dir,name);
    FILE *f=fopen(path,"r");
    double v=-1;
    if (!f) return -1;
    if (fscanf(f,"%lf",&v)!=1) v=-1;
    fclose(f);
    return v;
}
static double psi(const char *root,const char *type) {
    char path[PATH_MAX];
    if (root && *root) snprintf(path,sizeof path,"%s/%s.pressure",root,type);
    else snprintf(path,sizeof path,"/proc/pressure/%s",type);
    FILE *f=fopen(path,"r");
    double v=0;
    if (f) { if (fscanf(f,"some avg10=%lf",&v)!=1) v=0; fclose(f); }
    return v;
}
static bool set_rule(const char *dir,const char *key,const char *value) {
    char path[PATH_MAX];
    int n=snprintf(path,sizeof path,"%s/%s",dir,key);
    if (n<0 || (size_t)n>=sizeof path) return false;
    int fd=open(path,O_WRONLY|O_CLOEXEC|O_NOFOLLOW);
    if (fd<0) return false;
    bool ok=write(fd,value,strlen(value))==(ssize_t)strlen(value);
    return close(fd)==0 && ok;
}
#endif
void sample_pool(Pool *p,const char *root) {
    if (now()-p->sample<.05) return;
    p->sample=now();
#ifndef _WIN32
    p->pressure=psi(root,"memory"); p->cpu=psi(root,"cpu"); p->io=psi(root,"io");
    if (!root || !*root) return;
    char dir[PATH_MAX],file[PATH_MAX+32];
    if (!realpath(root,dir)) return;
    p->free_mib=-1;
    long events=0;
    for (;;) {
        double used=measure(dir,"memory.current"),limit=measure(dir,"memory.max"),high=measure(dir,"memory.high");
        if (used<0) break;
        if (high>=0 && (limit<0 || high<limit)) limit=high;
        if (limit>=0 && (p->free_mib<0 || (limit-used)/MIB<p->free_mib)) {
            p->free_mib=fmax(0,(limit-used)/MIB); p->ceiling=limit/MIB;
        }
        snprintf(file,sizeof file,"%s/memory.events",dir);
        FILE *f=fopen(file,"r");
        if (f) {
            char key[48]; long value;
            while (fscanf(f,"%47s %ld",key,&value)==2) if (one_of(key,"high max oom")) events+=value;
            fclose(f);
        }
        char *slash=strrchr(dir,'/');
        if (!slash || slash==dir || EQ(dir,"/sys/fs/cgroup")) break;
        *slash=0;
    }
    if (p->events>=0 && events>p->events) {
        p->limit=1; p->reason="memory_pressure"; p->recovery=now()+.25;
    }
    p->events=events;
#else
    (void)root;
#endif
}
int allowance(Run *r,Task *t) {
    Pool *p=r->pool;
    if (EQ(r->policy,"fifo")) return p->workers;
    double threshold=number(r->opts,"memory_pressure",10);
    if (EQ(r->policy,"aware")) return fmax(p->pressure,fmax(p->cpu,p->io))>=threshold?1:p->workers;
    int type=one_of(t->op,"sandbox tool repository_verify peer_exchange");
    double estimate=type?64:32;
    for (int i=0;i<16;i++) estimate=fmax(estimate,p->peak[type][i]*1.25);
    estimate=fmin(estimate,number(t->spec,"memory_mib",96));
    int target=p->workers;
    const char *reason="capacity";
    if (p->free_mib>=0) {
        double spare=p->free_mib-fmax(8,p->ceiling*.05)-p->busy*estimate;
        target=(int)fmax(1,fmin(p->workers,p->busy+floor(spare/estimate)));
        if (target<p->workers) reason="headroom";
    }
    if (p->pressure>=threshold) { target=1; reason="memory_pressure"; }
    if (target<p->limit || p->pressure>=threshold) { p->limit=target; p->recovery=now()+.25; }
    else if (target>p->limit) {
        if (now()>=p->recovery) { p->limit++; p->recovery=now()+.25; }
        reason="recovery";
    }
    p->reason=reason;
    if (p->busy<p->limit) event(r,t,"admission",D("limit",N(p->limit),"reason",S(reason),"active",N(p->busy),
        "local_active",N(r->active),"free_mib",p->free_mib<0?NIL():N(p->free_mib),
        "estimate_mib",N(estimate),"memory_psi",N(p->pressure),"waited_ms",N((now()-t->ready)*1000),
        "aged",B(now()-t->ready>=1),"continuation",B(t->resumed)));
    return p->limit;
}
bool group_valid(const char *root) {
#ifdef __linux__
    struct statfs fs;
    if (!root || !*root || access(root,W_OK)) return false;
    if (statfs(root,&fs) || fs.f_type!=CGROUP2_SUPER_MAGIC) return false;
    char *path=format("%s/cgroup.subtree_control",root), *s=read_path(path,4096);
    free(path);
    if (!s) return false;
    s[strcspn(s,"\n")]=0;
    bool ok=one_of("cpu",s) && one_of("memory",s) && one_of("pids",s);
    free(s);
    return ok;
#else
    (void)root; return false;
#endif
}
#ifndef _WIN32
/* The daemon journals a random name before mkdir and its kernel inode
 * before moving a worker. An unconfirmed intent may only remove an empty
 * directory. The database never supplies an absolute path to kill. */
bool drain_group(const char *root,const char *id,const char *name,uint64_t inode) {
    char prefix[96];
    int n=snprintf(prefix,sizeof prefix,"agentos-%s-",id);
    if (!*id || n<0 || (size_t)n>=sizeof prefix || strncmp(name,prefix,(size_t)n) ||
        strchr(name,'/') || strlen(name+n)!=16 || strspn(name+n,"0123456789abcdef")!=16 ||
        !group_valid(root)) return false;
    int base=open(root,O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC|O_RDONLY);
    if (base<0) return false;
    int fd=openat(base,name,O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC|O_RDONLY);
    if (fd<0) { bool gone=errno==ENOENT; close(base); return gone; }
    struct stat st;
    bool ok=false;
    if (fstat(fd,&st) || (inode && inode!=(uint64_t)st.st_ino)) goto end;
    if (inode) {
        int ctl=openat(fd,"cgroup.kill",O_WRONLY|O_CLOEXEC|O_NOFOLLOW);
        if (ctl>=0) {
            ssize_t len=write(ctl,"1",1);
            close(ctl);
            if (len!=1 && errno!=ENOENT) goto end;
        } else if (errno!=ENOENT) goto end;
    }
    for (int i=0;i<50;i++) {
        struct stat current;
        if (fstatat(base,name,&current,AT_SYMLINK_NOFOLLOW)) { ok=errno==ENOENT; break; }
        if (current.st_ino!=st.st_ino || current.st_dev!=st.st_dev) break;
        if (!unlinkat(base,name,AT_REMOVEDIR) || errno==ENOENT) { ok=true; break; }
        if (errno!=EBUSY || !inode) break;
        delay_ms(5);
    }
end:
    close(fd); close(base);
    return ok;
}
static bool record_group(Run *r,const char *name,uint64_t inode,GroupAction action) {
    return !r->track_group || r->track_group(r->registry,r->workflow_id,r->root,name,inode,action);
}
#endif
bool group_enter(Run *r,Task *t,char *e) {
#ifndef _WIN32
    const char *root=r->root;
    if (!*root) return true;
    if (!group_valid(root)) return reject(e,"requires a delegated cgroup v2 root");
    uint64_t nonce=0;
    if (getrandom(&nonce,sizeof nonce,0)!=sizeof nonce) return reject(e,"worker cgroup identity unavailable");
    char name[112];
    snprintf(name,sizeof name,"agentos-%s-%016llx",r->workflow_id,(unsigned long long)nonce);
    char *path=format("%s/%s",root,name);
    if (!path || strlen(path)+32>=PATH_MAX || !record_group(r,name,0,GROUP_RESERVE)) {
        free(path); return reject(e,"cannot reserve worker cgroup");
    }
    if (mkdir(path,0700)) {
        record_group(r,name,0,GROUP_FORGET);
        free(path); return reject(e,"cannot create worker cgroup");
    }
    t->group=path;
    struct stat st;
    if (lstat(path,&st) || !S_ISDIR(st.st_mode) ||
        !record_group(r,name,(uint64_t)st.st_ino,GROUP_CONFIRM))
        return reject(e,"cannot journal worker cgroup");
    t->group_inode=(uint64_t)st.st_ino;
    char cpu[60],mem[60],high[60],pid[40],max[40];
    long long bytes=(long long)number(t->spec,"memory_mib",96)*MIB;
    snprintf(cpu,sizeof cpu,"%d 100000",(int)number(t->spec,"cpu_percent",100)*1000);
    snprintf(mem,sizeof mem,"%lld",bytes);
    snprintf(high,sizeof high,"%lld",bytes*9/10);
    snprintf(max,sizeof max,"%.0f",number(t->spec,"pids_max",64));
    snprintf(pid,sizeof pid,"%d",t->pid);
    if (!set_rule(path,"cpu.max",cpu) || !set_rule(path,"memory.max",mem) ||
        !set_rule(path,"memory.high",high) || !set_rule(path,"pids.max",max) ||
        (get(t->spec,"io_max") && !set_rule(path,"io.max",str(t->spec,"io_max"))) ||
        !set_rule(path,"cgroup.procs",pid)) return reject(e,"cannot enforce delegated limits");
    return true;
#else
    (void)t; (void)r; return reject(e,"requires Linux");
#endif
}
#ifndef _WIN32
bool group_freeze(Task *t,bool freeze) {
    return t->group && set_rule(t->group,"cgroup.freeze",freeze?"1":"0");
}
#endif
J *group_info(Task *t) {
    if (!t->group) return NIL();
    J *d=OBJ();
    const char *keys[]={"cpu.max","cpu.stat","memory.max","memory.high","memory.peak","memory.events","cgroup.freeze","cgroup.events","pids.max","cgroup.procs",NULL};
    for (int k=0;keys[k];k++) {
        char *path=format("%s/%s",t->group,keys[k]), *s=read_path(path,8192);
        free(path);
        if (s) { size_t n=strlen(s); if (n && s[n-1]=='\n') s[n-1]=0; put(d,keys[k],S(s)); free(s); }
    }
    return d;
}
void group_remove(Run *r,Task *t) {
#ifndef _WIN32
    if (!t->group) return;
    int type=one_of(t->op,"sandbox tool repository_verify peer_exchange");
    double peak=measure(t->group,"memory.peak");
    if (peak>0) r->pool->peak[type][r->pool->samples[type]++%16]=peak/MIB;
    const char *name=strrchr(t->group,'/')+1;
    if (!drain_group(r->root,r->workflow_id,name,t->group_inode) ||
        !record_group(r,name,0,GROUP_FORGET))
        event(r,t,"group_cleanup_failed",D("cgroup_path",S(t->group)));
    free(t->group); t->group=NULL; t->group_inode=0; t->frozen=false;
#else
    (void)r; (void)t;
#endif
}
/* Resolve once per call from the host PATH. Ignore implicit current-directory
 * entries. Workflows cannot supply the host launcher's path. */
bool find_bwrap(char *out,size_t size) {
#ifndef _WIN32
    const char *env=getenv("PATH");
    char *paths=format("%s",env?env:"/usr/bin:/bin"), *save=NULL;
    if (!paths) return false;
    bool found=false;
    for (char *dir=strtok_r(paths,":",&save);dir;dir=strtok_r(NULL,":",&save)) {
        if (*dir!='/') continue;
        int n=snprintf(out,size,"%s/bwrap",dir);
        struct stat st;
        if (n>0 && (size_t)n<size && !stat(out,&st) && S_ISREG(st.st_mode) && !access(out,X_OK)) {
            found=true;
            break;
        }
    }
    free(paths);
    return found;
#else
    (void)out; (void)size; return false;
#endif
}
#ifndef _WIN32
static J *release_info(void) {
    J *out=OBJ();
    FILE *f=fopen("/etc/os-release","r");
    if (!f) return out;
    char line[1024];
    while (fgets(line,sizeof line,f)) {
        char *value=strchr(line,'=');
        if (!value) continue;
        *value++=0;
        if (!one_of(line,"ID VERSION_ID PRETTY_NAME")) continue;
        size_t n=strcspn(value,"\r\n");
        value[n]=0;
        if (n>=2 && (*value=='"' || *value=='\'') && value[n-1]==*value) {
            value[n-1]=0; value++;
        }
        if (utf8(value)) put(out,line,S(value));
    }
    fclose(f);
    return out;
}
static J *controllers(const char *root,const char *key) {
    J *out=ARR();
    struct statfs fs;
    if (statfs(root,&fs) || fs.f_type!=CGROUP2_SUPER_MAGIC) return out;
    char *path=format("%s/%s",root,key), *data=read_path(path,4096), *save=NULL;
    free(path);
    if (!data) return out;
    for (char *word=strtok_r(data," \t\r\n",&save);word;word=strtok_r(NULL," \t\r\n",&save)) {
        int pos=0;
        EACH(v,out) { if (strcmp(word,text(v))<0) break; pos++; }
        cJSON_InsertItemInArray(out,pos,S(word));
    }
    free(data);
    return out;
}
#endif
J *doctor(const char *root) {
#ifndef _WIN32
    char launcher[PATH_MAX];
    struct utsname uts;
    bool bubble=find_bwrap(launcher,sizeof launcher);
    J *info=NULL, *model=configured_model();
    bool ready=false, has_model=isstr(model);
    if (root && *root) {
        struct stat st;
        bool exists=!stat(root,&st) && S_ISDIR(st.st_mode);
        bool writable=exists && !access(root,W_OK|X_OK);
        ready=bubble && writable && group_valid(root);
        info=D("path",S(root),"exists",B(exists),"writable",B(writable),"sandbox_ready",B(ready),
               "subtree_controllers",controllers(root,"cgroup.subtree_control"));
    }
    J *pressure=D("cpu",N(psi(NULL,"cpu")),"memory",N(psi(NULL,"memory")),"io",N(psi(NULL,"io")));
    return D("platform",S("Linux"),"os_release",release_info(),"kernel",uname(&uts)?NIL():S(uts.release),
        "cgroup_v2",B(!access("/sys/fs/cgroup/cgroup.controllers",R_OK)),
        "controllers",controllers("/sys/fs/cgroup","cgroup.controllers"),
        "psi",B(!access("/proc/pressure/memory",R_OK)),"pressure_avg10",pressure,
        "bwrap",bubble?S(launcher):NIL(),"bwrap_available",B(bubble),
        "model",model,"model_configured",B(has_model),"sandbox_configured",B(ready),
        "cgroup_root_path",S(info?root:NULL),"cgroup_root",info?info:NIL());
#else
    (void)root;
    return D("platform",S("Windows portable tests"),"sandbox_configured",B(false),"model",NIL(),
             "model_configured",B(false),"cgroup_root",NIL(),"bwrap_available",B(false));
#endif
}
