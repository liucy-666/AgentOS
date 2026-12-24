#include "agentos.h"
#ifndef _WIN32
#include <sys/stat.h>
#include <sys/wait.h>
#include <fcntl.h>
#include <dirent.h>
#include <unistd.h>
#include <errno.h>
#include <ftw.h>
#include <signal.h>
#include <poll.h>

static int rm_one(const char *name,const struct stat *st,int type,struct FTW *info) {
    (void)st; (void)type; (void)info;
    return remove(name);
}
static bool snapshot_dir(int fd,const char *dest,int depth,long *bytes,int *entries) {
    DIR *dir=fdopendir(fd);
    if (!dir) { close(fd); return false; }
    struct dirent *de;
    bool ok=depth<64;
    while (ok && (de=readdir(dir))) {
        const char *name=de->d_name;
        if (one_of(name,". .. .git .env .references ccfa-workfiles") || !strncmp(name,".env.",5)) continue;
        if (++*entries>10000) { ok=false; break; }
        struct stat st;
        if (fstatat(fd,name,&st,AT_SYMLINK_NOFOLLOW)) { ok=false; break; }
        if (!S_ISDIR(st.st_mode) && !S_ISREG(st.st_mode)) continue;
        char *path=format("%s/%s",dest,name);
        if (S_ISDIR(st.st_mode)) {
            int next=openat(fd,name,O_RDONLY|O_CLOEXEC|O_NOFOLLOW|O_DIRECTORY);
            if (next<0 || mkdir(path,0700)) { if (next>=0) close(next); ok=false; }
            else ok=snapshot_dir(next,path,depth+1,bytes,entries);
        } else {
            int in=openat(fd,name,O_RDONLY|O_NONBLOCK|O_CLOEXEC|O_NOFOLLOW);
            int out=open(path,O_CREAT|O_EXCL|O_WRONLY|O_CLOEXEC,0600|(st.st_mode&0100));
            if (in<0 || out<0 || fstat(in,&st) || !S_ISREG(st.st_mode)) ok=false;
            char buf[16384]; ssize_t n;
            while (ok && (n=read(in,buf,sizeof buf))!=0)
                if (n<0 || (*bytes+=n)>64L*MIB || write(out,buf,n)!=n) ok=false;
            if (in>=0) close(in);
            if (out>=0) close(out);
        }
        free(path);
    }
    closedir(dir);
    return ok;
}
static bool relative_path(const char *s) {
    return *s && *s!='/' && !strstr(s,"..") && !strpbrk(s,"\r\n");
}
static void search_dir(const char *dir,const char *prefix,const char *needle,J *hits) {
    DIR *d=opendir(dir);
    if (!d) return;
    struct dirent *de;
    while (len(hits)<32 && (de=readdir(d))) {
        if (one_of(de->d_name,". ..")) continue;
        char *path=format("%s/%s",dir,de->d_name), *label=format("%s%s",prefix,de->d_name);
        struct stat st;
        if (!lstat(path,&st) && S_ISDIR(st.st_mode)) {
            char *sub=format("%s/",label); search_dir(path,sub,needle,hits); free(sub);
        } else {
            char *data=read_path(path,MIB);
            if (data && utf8(data)) {
                int i=0;
                char *line=data;
                while (*line && len(hits)<32) {
                    char *end=strchr(line,'\n');
                    if (end) *end=0;
                    i++;
                    if (strlen(line)<=1024 && strstr(line,needle))
                        add(hits,D("path",S(label),"line",N(i),"text",S(line)));
                    if (!end) break;
                    line=end+1;
                }
            }
            free(data);
        }
        free(path); free(label);
    }
    closedir(d);
}
/* Produce a conventional diff in the worker, before untrusted code is run. */
static char *replace_file(const char *path,J *a) {
    const char *from=str(a,"old"), *to=str(a,"new");
    char *source=read_path(path,4*MIB);
    if (!source || !*from || !isstr(get(a,"new")) || strlen(from)>8192 || strlen(to)>8192) {
        free(source); return NULL;
    }
    char *match=strstr(source,from);
    if (!match || strstr(match+1,from)) { free(source); return NULL; }
    char tmp[]="/tmp/agentos-original-XXXXXX";
    int fd=mkstemp(tmp);
    if (fd<0) { free(source); return NULL; }
    bool ok=write(fd,source,strlen(source))==(ssize_t)strlen(source);
    close(fd);
    FILE *f=fopen(path,"wb");
    if (f) {
        *match=0;
        if (fprintf(f,"%s%s%s",source,to,match+strlen(from))<0) ok=false;
        if (fclose(f)) ok=false;
    } else ok=false;
    free(source);
    char *patch=NULL;
    int p[2];
    if (ok && !pipe2(p,O_CLOEXEC)) {
        char *a1=format("a/%s",str(a,"path")), *a2=format("b/%s",str(a,"path"));
        pid_t pid=fork();
        if (!pid) {
            dup2(p[1],1);
            execl("/usr/bin/diff","diff","-u","--label",a1,"--label",a2,"--",tmp,path,(char *)NULL);
            _exit(127);
        }
        free(a1); free(a2); close(p[1]);
        FILE *reader=fdopen(p[0],"r");
        patch=read_all(reader,MIB);
        if (reader) fclose(reader); else close(p[0]);
        int status=0;
        if (pid<0 || waitpid(pid,&status,0)!=pid || !WIFEXITED(status) || WEXITSTATUS(status)>1) {
            free(patch); patch=NULL;
        }
    }
    unlink(tmp);
    return patch;
}
/* Drain both pipes concurrently, including data queued with POLLHUP. */
static bool read_tool(int out,int err,ToolOutput *data) {
    struct pollfd pipes[2]={{out,POLLIN,0},{err,POLLIN,0}};
    int open_count=2;
    while (open_count) {
        int rc=poll(pipes,2,-1);
        if (rc<0 && errno==EINTR) continue;
        if (rc<=0) return false;
        for (int i=0;i<2;i++) {
            if (!pipes[i].revents) continue;
            char block[4096];
            ssize_t n=read(pipes[i].fd,block,sizeof block);
            if (n<0 && errno==EINTR) continue;
            if (n<0 || !tool_append(data,i,block,(size_t)n)) return false;
            if (!n) { pipes[i].fd=-1; open_count--; }
        }
    }
    return true;
}
static J *execute_box(const char *launcher,const char *dir,J *a,J *ctx,J *deps,bool tool) {
    J *argv=get(a,"argv");
    if (!strings(argv) || !len(argv) || len(argv)>128 || !*text(at(argv,0))) return failure("invalid sandbox argv");
    int p[2],diagnostic[2]={-1,-1};
    FILE *input=tmpfile();
    if (!input || pipe2(p,O_CLOEXEC)) { if (input) fclose(input); return failure("cannot open sandbox streams"); }
    if (tool && pipe2(diagnostic,O_CLOEXEC)) {
        fclose(input); close(p[0]); close(p[1]); return failure("cannot open tool diagnostics");
    }
    if (tool) {
        J *payload=D("context",copy(ctx),"dependencies",copy(deps),"input",copy(get(a,"input")));
        print_json(input,payload); drop(payload);
    } else if (isstr(get(a,"stdin"))) fputs(str(a,"stdin"),input);
    rewind(input);
    pid_t child=fork();
    if (!child) {
        if (dup2(fileno(input),0)<0 || dup2(p[1],1)<0 ||
            dup2(tool?diagnostic[1]:p[1],2)<0) _exit(125);
        const char *v[208]={launcher,"--unshare-all","--unshare-user","--die-with-parent","--new-session",
            "--cap-drop","ALL","--clearenv","--setenv","PATH","/usr/bin:/bin","--setenv","HOME","/tmp",
            "--ro-bind","/usr","/usr","--proc","/proc","--dev","/dev","--tmpfs","/tmp"};
        int n=0;
        while (v[n]) n++;
        const char *paths[]={"/bin","/sbin","/lib","/lib64","/etc/ld.so.cache",NULL};
        for (int i=0;paths[i];i++) if (!access(paths[i],F_OK)) {
            v[n++]="--ro-bind"; v[n++]=paths[i]; v[n++]=paths[i];
        }
        v[n++]="--bind"; v[n++]=dir; v[n++]="/work";
        v[n++]="--chdir"; v[n++]="/work"; v[n++]="--";
        EACH(x,argv) v[n++]=text(x);
        v[n]=NULL;
        execv(v[0],(char *const *)v);
        _exit(125);
    }
    fclose(input); close(p[1]);
    if (tool) close(diagnostic[1]);
    if (child<0) {
        close(p[0]); if (tool) close(diagnostic[0]);
        return failure("could not start sandbox");
    }
    ToolOutput *data=NULL;
    char *buf=NULL;
    bool ok;
    if (tool) {
        data=calloc(1,sizeof *data);
        ok=data && read_tool(p[0],diagnostic[0],data);
        close(p[0]); close(diagnostic[0]);
    } else {
        FILE *reader=fdopen(p[0],"r");
        buf=read_all(reader,MIB);
        if (reader) fclose(reader); else close(p[0]);
        ok=buf!=NULL;
    }
    if (!ok) kill(child,SIGKILL);
    int status=0;
    pid_t waited;
    do { waited=waitpid(child,&status,0); } while (waited<0 && errno==EINTR);
    int code=WIFEXITED(status)?WEXITSTATUS(status):-WTERMSIG(status);
    J *out;
    if (waited!=child) out=failure("sandbox child wait failed");
    else if (tool) out=ok || (data && data->overflow)?tool_result(data,code):failure("tool pipe read failed");
    else if (!buf || !utf8(buf)) out=failure("invalid sandbox output or over 1 MiB");
    else if ((code && flag(a,"check")) || !strncmp(buf,"bwrap:",6)) out=failure("command failed (%d): %.300s",code,buf);
    else out=D("result",D("returncode",N(code),"output",S(buf)));
    free(data); free(buf);
    return out;
}
#endif

J *sandbox(J *a,J *ctx,J *deps,bool enabled,bool tool) {
#ifndef _WIN32
    char launcher[PATH_MAX];
    if (!enabled || !find_bwrap(launcher,sizeof launcher)) return failure("sandbox requires delegated cgroup v2 and bubblewrap");
    double start=now();
    char source[PATH_MAX],home[PATH_MAX],temp[]="/tmp/agentos-work-XXXXXX";
    if (!realpath(str(a,"workspace"),source) || EQ(source,"/") || EQ(source,"/tmp") ||
        (getenv("HOME") && realpath(getenv("HOME"),home) && EQ(home,source))) return failure("invalid sandbox workspace");
    if (!mkdtemp(temp)) return failure("cannot create workspace");
    long bytes=0; int entries=0;
    int fd=open(source,O_RDONLY|O_DIRECTORY|O_CLOEXEC|O_NOFOLLOW);
    J *out=NULL;
    const char *act=str(a,"action"), *rel=str(a,"path");
    char *path=relative_path(rel)?format("%s/%s",temp,rel):NULL;
    if (fd<0 || !snapshot_dir(fd,temp,0,&bytes,&entries)) out=failure("cannot copy workspace within limits");
    else if (!tool && EQ(act,"read")) {
        char *s=path?read_path(path,MIB):NULL;
        out=s && utf8(s)?D("result",D("text",S(s))):failure("invalid sandbox read");
        free(s);
    } else if (!tool && EQ(act,"search")) {
        J *hits=ARR(); search_dir(temp,"",str(a,"query"),hits); out=D("result",D("matches",hits));
    } else if (!tool && EQ(act,"replace_and_exec")) {
        char *patch=path?replace_file(path,a):NULL;
        if (!patch) out=failure("replacement must match a unique source fragment");
        else {
            out=execute_box(launcher,temp,a,ctx,deps,false);
            if (get(out,"result")) put(get(out,"result"),"patch",S(patch));
            free(patch);
        }
    } else if (tool || !*act || EQ(act,"exec")) out=execute_box(launcher,temp,a,ctx,deps,tool);
    else out=failure("unknown sandbox action");
    free(path);
    nftw(temp,rm_one,16,FTW_DEPTH|FTW_PHYS);
    if (!tool && get(out,"result")) put(get(out,"result"),"sandbox_ms",N((now()-start)*1000));
    return out;
#else
    (void)a; (void)ctx; (void)deps; (void)enabled; (void)tool;
    return failure("sandbox requires Linux");
#endif
}
