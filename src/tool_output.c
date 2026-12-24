#include "agentos.h"

/* Custom JSON tools share a 48 KiB budget across stdout and stderr. The
 * ordinary sandbox command protocol has its own, separate response limit. */
bool tool_append(ToolOutput *out,int stream,const char *buf,size_t n) {
    if (stream<0 || stream>1 || out->overflow) return false;
    if (n>TOOL_LIMIT-out->size[0]-out->size[1]) {
        out->overflow=true;
        return false;
    }
    memcpy(out->bytes[stream]+out->size[stream],buf,n);
    out->size[stream]+=n;
    out->bytes[stream][out->size[stream]]=0;
    return true;
}

/* Bound the diagnostic by Unicode characters, not arbitrary UTF-8 bytes.
 * A malformed diagnostic must not break the enclosing JSON protocol. */
static size_t char_width(const char *s,size_t n) {
    unsigned c=(unsigned char)*s;
    size_t k=c<128?1:c<224?2:c<240?3:4;
    if (!c || k>n) return 0;
    char part[5]={0};
    memcpy(part,s,k);
    return utf8(part)?k:0;
}
static void diagnostic_tail(const char *s,size_t n,char *tail) {
    size_t start[500],chars=0;
    for (size_t i=0;i<n;) {
        start[chars++%500]=i;
        size_t k=char_width(s+i,n-i);
        i+=k?k:1;
    }
    for (size_t i=chars>500?start[chars%500]:0;i<n;) {
        size_t k=char_width(s+i,n-i);
        if (!k) {
            memcpy(tail,"\xef\xbf\xbd",3); tail+=3; i++;
        } else {
            memcpy(tail,s+i,k); tail+=k; i+=k;
        }
    }
    *tail=0;
}
J *tool_result(ToolOutput *out,int code) {
    if (out->overflow) return failure("tool response exceeds 48 KiB");
    if (code) {
        int stream=out->size[1]?1:0;
        char detail[2001];
        diagnostic_tail(out->bytes[stream],out->size[stream],detail);
        return failure("tool exited with code %d: %s",code,detail);
    }
    if (memchr(out->bytes[0],0,out->size[0]) || !utf8(out->bytes[0]))
        return failure("invalid UTF-8 or NUL in tool stdout");
    J *obj=parse(out->bytes[0]);
    if (!isobj(obj)) { drop(obj); return failure("tool must print one JSON object"); }
    return D("result",obj);
}
