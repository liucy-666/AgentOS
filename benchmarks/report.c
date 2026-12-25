/* Convert native JSONL benchmark output into auditable UTF-8 CSV or HTML. */
#include "agentos.h"
#include <math.h>
static const char *columns[]={"suite","policy","peer_wait","slots","memory_mib","concurrency","offered","completed",
    "failed","matching_states","calls","assertions","p50_ms","p95_ms","p99_ms","within_3s","throughput",
    "elapsed_s","peak_slots","worker_launches","child_cpu_s","max_child_rss_kib","messages","yields",
    "logical_bytes","stored_bytes","cache_hit_ratio","compression","trial",
    "within_1s","within_2s","within_4s","within_5s","priority_inheritance",
    "targeted_yields","matched_handoffs","immediate_handoffs","intervening_dispatches",
    "inherited_dispatches","changed_picks","timed_replies","lead_wait_p50_ms","lead_wait_p95_ms",
    "kv_routing","routed_requests","prefix_matches","prefix_bytes","affinity_routes","backend_waits",
    "measured_prompt_tokens","cached_tokens",NULL};
static void cell(const char *s,bool html,bool header) {
    if (!html) { fputs(s,stdout); return; }
    const char *tag=header?"th":"td";
    printf("<%s>%s</%s>",tag,s,tag);
}
static bool valid(J *r) {
    return one_of(str(r,"suite"),"telecom retail peer priority inference context pressure repair workflow repository") &&
        one_of(str(r,"policy"),"fifo aware adaptive") &&
        one_of(str(r,"peer_wait"),"always block on-demand") &&
        (!get(r,"kv_routing") || one_of(str(r,"kv_routing"),"off last on")) &&
        (!get(r,"priority_inheritance") || cJSON_IsBool(get(r,"priority_inheritance"))) &&
        (!get(r,"compression") || cJSON_IsBool(get(r,"compression"))) &&
        (!get(r,"trial") || integer(get(r,"trial"),0,INT_MAX)) &&
        integer(get(r,"offered"),1,INT_MAX) && integer(get(r,"completed"),0,INT_MAX) &&
        integer(get(r,"failed"),0,INT_MAX) &&
        number(r,"offered",0)==number(r,"completed",0)+number(r,"failed",0) &&
        integer(get(r,"slots"),1,1024) && integer(get(r,"peak_slots"),0,number(r,"slots",0)) &&
        number(r,"elapsed_s",0)>0 && number(r,"throughput",-1)>=0 &&
        fabs(number(r,"throughput",0)*number(r,"elapsed_s",0)-number(r,"completed",0))<.0001;
}
static void row(J *r,bool html) {
    if (html) printf("<tr>");
    for (int i=0;columns[i];i++) {
        if (i && !html) putchar(',');
        J *v=get(r,columns[i]);
        if (!r) cell(columns[i],html,true);
        else if (i<3 || EQ(columns[i],"kv_routing")) cell(text(v),html,false);
        else if (cJSON_IsBool(v)) cell(cJSON_IsTrue(v)?"true":"false",html,false);
        else {
            char buf[64]="";
            if (isnum(v)) snprintf(buf,sizeof buf,"%.10g",v->valuedouble);
            cell(buf,html,false);
        }
    }
    puts(html?"</tr>":"");
}
int main(int argc,char **argv) {
    const char *usage="relayreport csv|html RESULTS.jsonl";
    if (argc==2 && EQ(argv[1],"--help")) { puts(usage); return 0; }
    if (argc!=3 || !one_of(argv[1],"csv html")) {
        fprintf(stderr,"usage: %s\n",usage); return 2;
    }
    bool html=EQ(argv[1],"html");
    FILE *f=EQ(argv[2],"-")?stdin:fopen(argv[2],"r");
    if (!f) return 2;
    if (html) puts("<!doctype html><meta charset=utf-8><title>RelayOS C</title>"
        "<style>body{font:15px system-ui;color:#162e46;margin:2rem}table{border-collapse:collapse}"
        "td,th{text-align:right;padding:.6rem}th{background:#174252;color:white;position:sticky;top:0}"
        "tr:nth-child(odd){background:#eef6f8}td:first-child{text-align:left;font-weight:bold}</style>"
        "<h1>RelayOS C</h1><p>Latency in milliseconds. Throughput in completed workflows per second. "
        "Retail matching_states counts matching final state projections separately from successful replay.</p><table>");
    row(NULL,html);
    char line[16384]; int count=0;
    while (fgets(line,sizeof line,f)) {
        J *r=parse(line);
        if (!valid(r)) { fprintf(stderr,"invalid measurement on line %d\n",count+1); drop(r); fclose(f); return 1; }
        row(r,html); drop(r); count++;
    }
    bool err=ferror(f);
    fclose(f);
    if (html) puts("</table>");
    return err || !count;
}
