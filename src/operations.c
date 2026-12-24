#include "agentos.h"
#ifndef _WIN32
#include <unistd.h>
#endif

static J *original_plan(void) {
    return parse("[{\"id\":\"analyze\",\"op\":\"analyze\"},"
        "{\"id\":\"propose\",\"op\":\"propose\",\"resource\":\"model\",\"deps\":[\"analyze\"],"
        "\"args\":{\"variant\":\"lower\"},\"append\":[\"candidate A\"]},"
        "{\"id\":\"verify\",\"op\":\"verify\",\"deps\":[\"propose\"],\"args\":{\"candidate\":\"propose\"}},"
        "{\"id\":\"audit\",\"op\":\"crash_once\",\"retries\":1},{\"id\":\"index\",\"op\":\"read_context\"}]");
}
static J *verify(Task *t,J *deps,J *args) {
    const char *variant=str(get(deps,str(args,"candidate")),"variant");
    bool full=EQ(variant,"casefold");
    const char *samples[]={"  Straße  ","ﬀ","  OpenEuler ",""};
    const char *expected[]={"strasse","ff","openeuler",""};
    bool ok=true;
    J *seen=ARR(), *want=ARR();
    for (int i=0;i<4;i++) {
        char *s=fold(samples[i],full);
        if (!s || !EQ(s,expected[i])) ok=false;
        add(seen,S(s)); add(want,S(expected[i])); free(s);
    }
    if (ok) {
        drop(seen); drop(want);
        return D("result",D("passed",B(true),"cases",N(4)),"spawn",
            parse("[{\"id\":\"integrate\",\"op\":\"integrate\",\"deps\":[\"repair\"],\"args\":{\"candidate\":\"repair\"}}]"));
    }
    if (!EQ(t->id,"verify")) { drop(seen); drop(want); return failure("repair failed regression"); }
    return D("result",D("passed",B(false),"expected",want,"actual",seen),"spawn",
        parse("[{\"id\":\"repair\",\"op\":\"propose\",\"resource\":\"model\",\"args\":{\"variant\":\"casefold\"},"
              "\"append\":[\"Unicode case folding\"]},{\"id\":\"verify-repair\",\"op\":\"verify\","
              "\"deps\":[\"repair\"],\"args\":{\"candidate\":\"repair\"}}]"));
}
static J *peer_tool(Task *t,J *ctx,bool enabled) {
    J *step=at(get(get(t->spec,"args"),"steps"),t->step);
    bool tool=EQ(str(step,"action"),"tool");
    J *a=copy(get(step,"args")), *dependencies=OBJ();
    J *last=at(t->received,len(t->received)-1);
    if ((flag(step,"from_peer") || flag(step,"patch_from_peer")) && !last) {
        drop(a); drop(dependencies); return failure("expected previous peer message");
    }
    if (flag(step,"from_peer")) put(dependencies,str(last,"sender"),copy(get(last,"value")));
    if (flag(step,"patch_from_peer")) {
        if (!EQ(str(a,"action"),"replace_and_exec")) {
            drop(a); drop(dependencies); return failure("invalid peer patch step");
        }
        put(a,"old",copy(get(get(last,"value"),"old")));
        put(a,"new",copy(get(get(last,"value"),"new")));
    }
    J *j=sandbox(a,ctx,dependencies,enabled,tool);
    drop(a); drop(dependencies);
    if (!get(j,"error") && get(step,"expect_returncode") &&
        number(step,"expect_returncode",-1)!=number(get(j,"result"),"returncode",-2)) {
        drop(j); return failure("unexpected sandbox exit code");
    }
    return j;
}
J *operate(Task *t,J *ctx,J *deps,const char *url,bool enabled) {
    J *a=get(t->spec,"args");
    const char *op=t->op;
    if (EQ(op,"peer_exchange")) return peer_tool(t,ctx,enabled);
    if (one_of(op,"delegate model context_summary")) return model_job(t,ctx,deps,url,enabled);
    if (!strncmp(op,"repository_",11)) return repository(t,deps,url,enabled);
    if (one_of(op,"tool sandbox")) return sandbox(a,ctx,deps,enabled,EQ(op,"tool"));
    if (EQ(op,"read_context")) {
        J *hashes=ARR(), *sizes=ARR();
        EACH(v,ctx) {
            char h[65]; size_t n=strlen(text(v));
            if (!digest(text(v),n,h)) { drop(hashes); drop(sizes); return failure("digest unavailable"); }
            add(hashes,S(h)); add(sizes,N(n));
        }
        return D("result",D("sha256",hashes,"lengths",sizes));
    }
    if (EQ(op,"sleep")) {
        delay_ms((unsigned)(number(a,"seconds",.1)*1000));
        return D("result",D("slept",B(true)));
    }
#ifndef _WIN32
    if (EQ(op,"crash_once") && t->attempts==1) _exit(42);
    if (EQ(op,"crash")) _exit(43);
    if (EQ(op,"cpu_bound")) { volatile unsigned i=0; for (;;) i++; }
    if (EQ(op,"memory_probe")) {
        size_t size=(size_t)number(a,"mib",1)*MIB;
        volatile unsigned char *mem=malloc(size);
        J *v=D("allocation_denied",B(!mem));
        if (mem) {
            for (size_t i=0;i<size;i+=4096) mem[i]=1;
            put(v,"allocated_bytes",N(size)); free((void *)mem);
        }
        return D("result",v);
    }
#endif
    if (EQ(op,"crash_once")) return D("result",D("recovered",B(true)));
    if (EQ(op,"spawn")) return D("result",D("spawned",B(true)),"spawn",copy(get(a,"children")));
    if (EQ(op,"plan")) return D("result",D("issue",S("Unicode labels must normalize consistently")),"spawn",original_plan());
    if (EQ(op,"analyze")) {
        size_t total=0;
        EACH(x,ctx) total+=strlen(text(x));
        J *failed=ARR();
        const char *words[]={"  Straße  ","ﬀ","  OpenEuler ","",NULL};
        for (int i=0;words[i];i++) {
            char *lower=fold(words[i],false), *full=fold(words[i],true);
            if (lower && full && !EQ(lower,full)) add(failed,S(words[i]));
            free(lower); free(full);
        }
        return D("result",D("regressions",failed,"context_bytes",N(total)));
    }
    if (EQ(op,"propose")) {
        delay_ms(80);
        return D("result",D("variant",copy(get(a,"variant")),"backend",S("mock")));
    }
    if (EQ(op,"verify")) return verify(t,deps,a);
    if (EQ(op,"integrate")) {
        if (!EQ(str(get(deps,str(a,"candidate")),"variant"),"casefold")) return failure("unverified candidate");
        return D("result",D("patch",S("--- a/examples/labels.c\n+++ b/examples/labels.c\n"
            "@@ -2,3 +2,3 @@\n char *normalize_label(const char *value) {\n"
            "-    return fold(value, false);\n+    return fold(value, true);\n }\n")));
    }
    return failure("operation requires the Linux build");
}
