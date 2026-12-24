/* Small deterministic trace fixtures, no upstream data or model required. */
#include "trace.h"
#include <assert.h>

static J *telecom_fixture(void) {
    return parse("{\"initial_state\":{\"initialization_actions\":["
        "{\"func_name\":\"set_user_info\",\"arguments\":{\"phone_number\":\"123\"}},"
        "{\"func_name\":\"turn_airplane_mode_on\",\"arguments\":{}}]},"
        "\"evaluation_criteria\":{\"actions\":[{\"requestor\":\"assistant\","
        "\"name\":\"toggle_airplane_mode\",\"arguments\":{}}],"
        "\"env_assertions\":[{\"func_name\":\"assert_service_status\","
        "\"arguments\":{\"expected_status\":\"connected\"},\"assert_value\":true}]}}");
}
static void telecom(void) {
    J *input=telecom_fixture();
    J *segments=telecom_segments(input);
    assert(len(segments)==2 && len(get(at(segments,0),"calls"))==1);
    assert(len(get(at(segments,1),"calls"))==2);
    J *wf=trace_workflow(segments);
    J *opts=D("policy",S("adaptive"));
    Pool p; Run r; Error e={0};
    pool_init(&p,1,256,1);
    p.experiment=trace_job;
    assert(init_run(&r,&p,wf,opts,NULL,e));
    while (!tick(&r)) { assert(now()-r.started<5); delay_ms(1); }
    int calls=0,checks=0,matches=0;
    assert(trace_check(&r,&calls,&checks,&matches));
    assert(calls==3 && checks==1 && matches==0);
    assert(!p.busy && !p.reserved);
    free_run(&r); pool_free(&p); drop(wf); drop(opts);
    J *first=at(segments,0), *second=at(segments,1);
    J *prev=mobile_step(first,NULL);
    assert(flag(get(prev,"state"),"airplane"));
    /* Removing the corrective action must cause the final assertion to fail. */
    J *actions=get(second,"calls");
    cJSON_DeleteItemFromArray(actions,1);
    J *broken=mobile_step(second,prev);
    assert(cJSON_IsFalse(at(get(broken,"checks"),0)));
    drop(broken);
    add(actions,D("name",S("unrecognized_action"),"arguments",OBJ()));
    assert(!mobile_step(second,prev));
    put(second,"role",S("user"));
    assert(!trace_workflow(segments));
    drop(prev); drop(segments);
    put(get(input,"evaluation_criteria"),"env_assertions",ARR());
    assert(!telecom_segments(input));
    drop(input);
}
static void retail(void) {
    J *input=parse("{\"traj\":[{\"tool_calls\":[{\"id\":\"a\","
        "\"function\":{\"name\":\"think\",\"arguments\":\"{}\"}}]},"
        "{\"role\":\"tool\",\"tool_call_id\":\"a\",\"content\":\"done\"}],"
        "\"info\":{\"task\":{\"actions\":[{\"name\":\"transfer_to_human_agents\"}]}}}");
    J *segments=retail_segments(input);
    assert(len(segments)==2 && len(get(at(segments,0),"calls"))==1);
    assert(!len(get(at(segments,1),"calls")));
    J *p=store_step(at(segments,0),NULL);
    J *q=store_step(at(segments,1),p);
    assert(number(q,"calls",0)==1 && flag(q,"state_match")); drop(q);
    put(get(get(p,"changes"),"orders"),"changed",OBJ());
    q=store_step(at(segments,1),p);
    assert(!flag(q,"state_match"));
    drop(q); drop(p); drop(segments);
    J *messages=get(input,"traj");
    put(at(messages,1),"tool_call_id",S("b"));
    assert(!retail_segments(input));
    cJSON_DeleteItemFromArray(messages,1);
    assert(!retail_segments(input));
    drop(input);
}
int main(void) {
    telecom(); retail();
    puts("PASS Telecom handoff and assertions, Retail observations and state comparison");
    return 0;
}
