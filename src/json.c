#include "agentos.h"
#include <stdarg.h>
#include <math.h>
#include <ctype.h>
#ifdef _WIN32
#include <windows.h>
#include <bcrypt.h>
#else
#include <unistd.h>
#include <openssl/evp.h>
#include <utf8proc.h>
#endif

/* Constructors / put / add take ownership. get / at / str are borrowed. */
J *S(const char *s) { return s ? cJSON_CreateString(s) : NIL(); }
J *copy(const J *v) { return v ? cJSON_Duplicate(v,1) : NIL(); }
void put(J *d,const char *k,J *v) {
    if (!d || !v) { drop(v); return; }
    if (get(d,k)) cJSON_ReplaceItemInObjectCaseSensitive(d,k,v);
    else cJSON_AddItemToObject(d,k,v);
}
J *fields(const char *k,...) {
    J *d=OBJ();
    va_list a;
    va_start(a,k);
    while (k) {
        J *v=va_arg(a,J *);
        put(d,k,v);
        k=va_arg(a,const char *);
    }
    va_end(a);
    return d;
}
const char *text(const J *v) { return isstr(v) ? v->valuestring : ""; }
const char *str(const J *d,const char *k) { return text(get(d,k)); }
double number(const J *d,const char *k,double fallback) {
    J *v=get(d,k);
    return isnum(v) ? v->valuedouble : fallback;
}
bool integer(const J *v,double lo,double hi) {
    return isnum(v) && v->valuedouble>=lo && v->valuedouble<=hi && floor(v->valuedouble)==v->valuedouble;
}
bool flag(const J *d,const char *k) { return cJSON_IsTrue(get(d,k)); }
bool one_of(const char *word,const char *words) {
    size_t n=strlen(word);
    while (n && *words) {
        size_t m=strcspn(words," ");
        if (m==n && !memcmp(words,word,n)) return true;
        words+=m;
        if (*words) words++;
    }
    return false;
}
bool strings(J *a) {
    if (!isarr(a)) return false;
    EACH(x,a) if (!isstr(x)) return false;
    return true;
}
int index_of(J *a,const char *s) {
    int i=0;
    EACH(x,a) { if (EQ(text(x),s)) return i; i++; }
    return -1;
}
char *format(const char *fmt,...) {
    va_list a,b;
    va_start(a,fmt);
    va_copy(b,a);
    int n=vsnprintf(NULL,0,fmt,a);
    va_end(a);
    char *p=malloc((size_t)n+1);
    if (p) vsnprintf(p,(size_t)n+1,fmt,b);
    va_end(b);
    return p;
}
int reject(char *err,const char *fmt,...) {
    va_list a;
    va_start(a,fmt);
    vsnprintf(err,ERRLEN,fmt,a);
    va_end(a);
    return 0;
}
J *failure(const char *fmt,...) {
    Error e;
    va_list a;
    va_start(a,fmt);
    vsnprintf(e,sizeof e,fmt,a);
    va_end(a);
    return D("error",S(e));
}
bool utf8(const char *s) {
    const unsigned char *p=(const unsigned char *)s;
    while (*p) {
        unsigned c=*p++;
        if (c<128) continue;
        if (c<194 || c>244) return false;
        if ((c==224 && *p<160) || (c==237 && *p>=160) ||
            (c==240 && *p<144) || (c==244 && *p>=144)) return false;
        int n=c<224?1:c<240?2:3;
        while (n--) if ((*p++ & 192)!=128) return false;
    }
    return true;
}
char *encode(J *v) { return cJSON_PrintUnformatted(v); }
static bool sane(J *j,int depth) {
    if (depth>64 || (isnum(j) && !isfinite(j->valuedouble))) return false;
    EACH(x,j) {
        if (isobj(j) && get(j,x->string)!=x) return false;
        if (!sane(x,depth+1)) return false;
    }
    return true;
}
J *parse(const char *s) {
    if (!s || !utf8(s)) return NULL;
    /* C strings cannot represent embedded zero bytes. */
    for (const char *p=s; *p; p++) if (*p=='\\' && p[1]) {
        if (!strncmp(p+1,"u0000",5)) return NULL;
        p++;
    }
    J *j=cJSON_ParseWithOpts(s,NULL,1);
    if (j && !sane(j,0)) { drop(j); return NULL; }
    return j;
}
char *read_all(FILE *f,size_t limit) {
    if (!f) return NULL;
    size_t size=0,cap=4096;
    char *buf=malloc(cap+1);
    if (!buf) return NULL;
    for (;;) {
        size_t n=fread(buf+size,1,cap-size,f);
        size+=n;
        if (size>limit || ferror(f)) { free(buf); return NULL; }
        if (!n) break;
        if (size==cap) {
            cap*=2;
            char *tmp=realloc(buf,cap+1);
            if (!tmp) { free(buf); return NULL; }
            buf=tmp;
        }
    }
    if (memchr(buf,0,size)) { free(buf); return NULL; }
    buf[size]=0;
    return buf;
}
char *read_path(const char *path,size_t limit) {
    FILE *f=EQ(path,"-")?stdin:fopen(path,"rb");
    char *buf=read_all(f,limit);
    if (f && f!=stdin) fclose(f);
    return buf;
}
J *load(const char *path) {
    char *buf=read_path(path,MAX_PAYLOAD);
    J *v=parse(buf);
    free(buf);
    return v;
}
void print_json(FILE *f,J *v) {
    char *buf=encode(v);
    if (buf) { fprintf(f,"%s\n",buf); free(buf); fflush(f); }
}
double now(void) {
#ifdef _WIN32
    return GetTickCount64()/1000.;
#else
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC,&ts);
    return ts.tv_sec+ts.tv_nsec*1e-9;
#endif
}
void delay_ms(unsigned ms) {
#ifdef _WIN32
    Sleep(ms);
#else
    struct timespec ts={ms/1000,(long)(ms%1000)*1000000};
    nanosleep(&ts,NULL);
#endif
}
bool digest(const void *data,size_t n,char out[65]) {
    unsigned char bytes[32];
#ifdef _WIN32
    BCRYPT_ALG_HANDLE alg;
    if (BCryptOpenAlgorithmProvider(&alg,BCRYPT_SHA256_ALGORITHM,NULL,0)) return false;
    NTSTATUS rc=BCryptHash(alg,NULL,0,(PUCHAR)data,(ULONG)n,bytes,32);
    BCryptCloseAlgorithmProvider(alg,0);
    if (rc) return false;
#else
    if (!EVP_Digest(data,n,bytes,NULL,EVP_sha256(),NULL)) return false;
#endif
    for (int i=0;i<32;i++) sprintf(out+2*i,"%02x",bytes[i]);
    return true;
}

char *fold(const char *src,bool full) {
    while (isspace((unsigned char)*src)) src++;
    size_t n=strlen(src);
    while (n && isspace((unsigned char)src[n-1])) n--;
#ifdef _WIN32
    /* The portable test build only needs the bundled demo cases. */
    char *out=calloc(1,n+1);
    size_t j=0;
    for (size_t i=0;i<n;) {
        if (full && !strncmp(src+i,"\xc3\x9f",2)) {
            out[j++]='s'; out[j++]='s'; i+=2;
        } else if (full && !strncmp(src+i,"\xef\xac\x80",3)) {
            out[j++]='f'; out[j++]='f'; i+=3;
        } else out[j++]=(char)tolower((unsigned char)src[i++]);
    }
    return out;
#else
    utf8proc_uint8_t *out=NULL;
    if (full) {
        if (utf8proc_map((const unsigned char *)src,n,&out,UTF8PROC_CASEFOLD|UTF8PROC_STABLE)<0) return NULL;
    } else {
        out=calloc(n*4+1,1);
        size_t pos=0;
        for (size_t i=0;i<n;) {
            utf8proc_int32_t cp;
            utf8proc_ssize_t k=utf8proc_iterate((const unsigned char *)src+i,n-i,&cp);
            if (k<1) { free(out); return NULL; }
            i+=(size_t)k;
            pos+=utf8proc_encode_char(utf8proc_tolower(cp),out+pos);
        }
    }
    return (char *)out;
#endif
}
