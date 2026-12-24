#include "agentos.h"
#include <math.h>
#ifndef _WIN32
#include <sys/stat.h>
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
    snprintf(path,sizeof path,"%s/%s",dir,key);
    FILE *f=fopen(path,"w");
    if (!f) return false;
    bool ok=fputs(value,f)>=0;
    return fclose(f)==0 && ok;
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
bool group_enter(Task *t,const char *root,char *e) {
#ifndef _WIN32
    if (!*root) return true;
    if (!group_valid(root)) return reject(e,"requires a delegated cgroup v2 root");
    char *path=format("%s/agentos-%d-%d",root,(int)getpid(),t->pid);
    if (mkdir(path,0700)) { free(path); return reject(e,"cannot create worker cgroup"); }
    t->group=path;
    char cpu[60],mem[60],pid[40],max[40];
    snprintf(cpu,sizeof cpu,"%d 100000",(int)number(t->spec,"cpu_percent",100)*1000);
    snprintf(mem,sizeof mem,"%.0f",number(t->spec,"memory_mib",96)*MIB);
    snprintf(max,sizeof max,"%.0f",number(t->spec,"pids_max",64));
    snprintf(pid,sizeof pid,"%d",t->pid);
    if (!set_rule(path,"cpu.max",cpu) || !set_rule(path,"memory.max",mem) ||
        !set_rule(path,"pids.max",max) || (get(t->spec,"io_max") && !set_rule(path,"io.max",str(t->spec,"io_max"))) ||
        !set_rule(path,"cgroup.procs",pid)) return reject(e,"cannot enforce delegated limits");
    return true;
#else
    (void)t; (void)root; return reject(e,"requires Linux");
#endif
}
J *group_info(Task *t) {
    if (!t->group) return NIL();
    J *d=OBJ();
    const char *keys[]={"cpu.max","cpu.stat","memory.max","memory.peak","memory.events","pids.max","cgroup.procs",NULL};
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
    set_rule(t->group,"cgroup.kill","1");
    for (int i=0;i<30 && rmdir(t->group) && errno==EBUSY;i++) delay_ms(2);
    free(t->group); t->group=NULL;
#else
    (void)r; (void)t;
#endif
}
J *doctor(const char *root) {
#ifndef _WIN32
    bool bubble=access("/usr/bin/bwrap",X_OK)==0;
    return D("platform",S("Linux"),"cgroup_v2",B(!access("/sys/fs/cgroup/cgroup.controllers",R_OK)),
        "psi",B(!access("/proc/pressure/memory",R_OK)),"bwrap",B(bubble),"model",B(configured()),
        "sandbox_configured",B(bubble && group_valid(root)),"cgroup_root",S(root));
#else
    (void)root;
    return D("platform",S("Windows portable tests"),"sandbox_configured",B(false),"model",B(false));
#endif
}
