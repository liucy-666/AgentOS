#include "agentos.h"

/* Stand-alone CLI or a JSON tool receiving "File: ...\n" and a document. */
int main(int argc,char **argv) {
    bool worker=argc==3 && EQ(argv[1],"--worker") && EQ(argv[2],"duplicates");
    if (!worker && argc!=2) {
        fprintf(stderr,"usage: text-review FILE | text-review --worker duplicates\n");
        return 2;
    }
    char *body=NULL;
    if (worker) {
        J *request=load("-");
        const char *p=strchr(text(at(get(request,"context"),0)),'\n');
        if (p) body=format("%s",p+1);
        drop(request);
    } else body=read_path(argv[1],MIB);
    if (!body || !utf8(body)) { free(body); return 2; }
    J *seen=OBJ(), *pairs=ARR();
    int line=0;
    for (char *p=body; *p;) {
        char *end=strchr(p,'\n');
        if (end) *end=0;
        line++;
        char *key=fold(p,true);
        if (key && *key) {
            J *first=get(seen,key);
            if (first) {
                J *pair=ARR();
                add(pair,copy(first));
                add(pair,N(line));
                add(pairs,pair);
            } else put(seen,key,N(line));
        }
        free(key);
        if (!end) break;
        p=end+1;
    }
    J *result=D("line_count",N(line),"duplicates",pairs);
    print_json(stdout,result);
    drop(result);
    drop(seen);
    free(body);
    return 0;
}
