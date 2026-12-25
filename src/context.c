#include "agentos.h"
#ifdef _WIN32
typedef unsigned long uLong;
extern uLong compressBound(uLong);
extern int compress2(unsigned char *,uLong *,const unsigned char *,uLong,int);
extern int uncompress(unsigned char *,uLong *,const unsigned char *,uLong);
#else
#include <zlib.h>
#include <sys/mman.h>
#include <unistd.h>
#include <fcntl.h>
#include <errno.h>
#endif

/* One immutable backing per unique payload. Windows retain their offsets even
 * when the backing is compressed. Forked workers inherit read-only mappings. */
struct Block {
    Block *next;
    unsigned refs;
    size_t logical,stored;
    unsigned char *bytes;
    char hash[65];
    bool seen;
};

static Block *intern(Run *r,const char *s) {
    size_t n=strlen(s);
    char hash[65];
    if (n>MAX_PAYLOAD || !digest(s,n,hash)) return NULL;
    for (Block *b=r->blocks;b;b=b->next) {
        if (b->logical==n && EQ(b->hash,hash)) { b->refs++; return b; }
    }
    Block *b=calloc(1,sizeof *b);
    if (!b) return NULL;
    b->refs=1;
    b->logical=b->stored=n;
    memcpy(b->hash,hash,65);
    const unsigned char *src=(const unsigned char *)s;
    unsigned char *tmp=NULL;
    if (r->compress && n>64) {
        uLong cap=compressBound((uLong)n);
        tmp=malloc(cap);
        if (tmp && !compress2(tmp,&cap,src,(uLong)n,1) && cap<n) {
            src=tmp;
            b->stored=cap;
        }
    }
#ifdef _WIN32
    b->bytes=malloc(b->stored+1);
    if (b->bytes) memcpy(b->bytes,src,b->stored);
#else
    int fd=memfd_create("agentos-context",MFD_CLOEXEC|MFD_ALLOW_SEALING);
    if (fd>=0) {
        if (write(fd,src,b->stored)==(ssize_t)b->stored &&
            fcntl(fd,F_ADD_SEALS,F_SEAL_SEAL|F_SEAL_WRITE|F_SEAL_SHRINK|F_SEAL_GROW)==0) {
            if (b->stored) {
                void *p=mmap(NULL,b->stored,PROT_READ,MAP_SHARED,fd,0);
                /* Some kernels reject even read-only shared mappings after F_SEAL_WRITE. */
                if (p==MAP_FAILED && errno==EPERM)
                    p=mmap(NULL,b->stored,PROT_READ,MAP_PRIVATE,fd,0);
                if (p!=MAP_FAILED) b->bytes=p;
            } else b->bytes=(unsigned char *)"";
        }
        close(fd);
    }
#endif
    free(tmp);
    if (!b->bytes) { free(b); return NULL; }
    b->next=r->blocks;
    r->blocks=b;
    return b;
}

static void release_block(Run *r,Block *b) {
    if (!b || --b->refs) return;
    Block *prev=NULL,*cur=r->blocks;
    while (cur && cur!=b) { prev=cur; cur=cur->next; }
    if (prev) prev->next=b->next; else r->blocks=b->next;
#ifdef _WIN32
    free(b->bytes);
#else
    if (b->stored) munmap(b->bytes,b->stored);
#endif
    free(b);
}
void context_free(Run *r,Context *ctx) {
    for (int i=0;i<ctx->count;i++) release_block(r,ctx->item[i].block);
    free(ctx->item);
    *ctx=(Context){0};
}

static int key_index(const char *s,int count) {
    if (!s || !s[0] || strlen(s)>3 || strspn(s,"0123456789")!=strlen(s) ||
        (s[0]=='0' && s[1])) return -1;
    return atoi(s)<count ? atoi(s) : -1;
}
static bool valid_indices(J *indices,int n) {
    bool seen[MAX_BLOCKS]={0};
    if (!isarr(indices)) return false;
    EACH(v,indices) {
        if (!integer(v,0,n-1) || seen[v->valueint]) return false;
        seen[v->valueint]=true;
    }
    return true;
}
bool context_make(Run *r,Context *ctx,Context *base,J *spec,char *e) {
    J *indices=get(spec,"context_indices"), *extra=get(spec,"append");
    J *repl=get(spec,"replace"), *windows=get(spec,"context_windows");
    int count=base?base->count:0;
    if (indices && !valid_indices(indices,count)) return reject(e,"invalid context indices");
    int keep=indices?len(indices):count;
    if ((extra && !strings(extra)) || keep+len(extra)>MAX_BLOCKS ||
        (repl && !isobj(repl)) || (windows && !isobj(windows)))
        return reject(e,"invalid context layout");
    ctx->item=calloc((size_t)(keep+len(extra)+1),sizeof(Slice));
    if (!ctx->item) return reject(e,"out of memory");
    for (int i=0;i<keep;i++) {
        Slice v=base->item[indices?at(indices,i)->valueint:i];
        v.block->refs++;
        ctx->item[ctx->count++]=v;
    }
    EACH(v,repl) {
        int k=key_index(v->string,keep);
        if (k<0 || !isstr(v)) return reject(e,"invalid replacement");
        Block *b=intern(r,text(v));
        if (!b) return reject(e,"could not store replacement");
        release_block(r,ctx->item[k].block);
        ctx->item[k]=(Slice){b,0,b->logical};
    }
    EACH(v,extra) {
        Block *b=intern(r,text(v));
        if (!b) return reject(e,"could not store context block");
        ctx->item[ctx->count++]=(Slice){b,0,b->logical};
    }
    EACH(v,windows) {
        int k=key_index(v->string,ctx->count);
        if (k<0 || !isarr(v) || len(v)!=2 || !integer(at(v,0),0,ctx->item[k].size) ||
            !integer(at(v,1),at(v,0)->valueint,ctx->item[k].size))
            return reject(e,"context window outside source block");
        ctx->item[k].off+=at(v,0)->valueint;
        ctx->item[k].size=at(v,1)->valueint-at(v,0)->valueint;
    }
    if (EQ(str(spec,"op"),"delegate")) {
        EACH(v,get(get(spec,"args"),"tools")) {
            if (get(v,"context_indices") && !valid_indices(get(v,"context_indices"),ctx->count))
                return reject(e,"invalid tool context indices");
        }
    }
    return true;
}

J *chunks(Context *ctx) {
    J *a=ARR();
    for (int i=0;i<ctx->count;i++) {
        Slice v=ctx->item[i];
        Block *b=v.block;
        bool zipped=b->logical!=b->stored;
        unsigned char *buf=malloc((zipped?b->logical:v.size)+1);
        if (!buf) { drop(a); return NULL; }
        if (zipped) {
            uLong n=(uLong)b->logical;
            if (uncompress(buf,&n,b->bytes,(uLong)b->stored) || n!=b->logical) {
                free(buf); drop(a); return NULL;
            }
            memmove(buf,buf+v.off,v.size);
        } else memcpy(buf,b->bytes+v.off,v.size);
        buf[v.size]=0;
        if (!utf8((char *)buf)) { free(buf); drop(a); return NULL; }
        add(a,S((char *)buf));
        free(buf);
    }
    return a;
}

J *context_stats(Run *r) {
    size_t refs=0,logical=0,unique=0,total=0,stored=0;
    for (Block *b=r->blocks;b;b=b->next) b->seen=false;
    for (int i=0;i<r->count;i++) {
        Context *c=&r->tasks[i]->ctx;
        for (int k=0;k<c->count;k++) {
            Block *b=c->item[k].block;
            refs++; logical+=c->item[k].size;
            if (!b->seen) {
                unique++; total+=b->logical; stored+=b->stored;
                b->seen=true;
            }
        }
    }
    return D("block_references",N(refs),"logical_bytes_with_independent_copies",N(logical),
             "unique_blocks",N(unique),"unique_logical_bytes",N(total),"stored_payload_bytes",N(stored));
}

const char *block_key(Block *b) { return b->hash; }
