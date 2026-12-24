/* State projection for the 50 pinned English telecom tasks. Only the actions
 * and assertions present in this corpus are supported. Unknowns fail closed. */
#include "trace.h"
static J *turn(const char *role) { return D("role",S(role),"calls",ARR()); }
static void call(J *turn,const char *name,J *args) {
    add(get(turn,"calls"),D("name",S(name),"arguments",args));
}
J *telecom_segments(J *task) {
    J *initial=get(get(task,"initial_state"),"initialization_actions");
    J *criteria=get(task,"evaluation_criteria");
    const char *phone=NULL;
    EACH(a,initial) if (EQ(str(a,"func_name"),"set_user_info")) phone=str(get(a,"arguments"),"phone_number");
    if (!phone || !*phone || !isarr(get(criteria,"actions")) || !len(get(criteria,"env_assertions"))) return NULL;
    J *out=ARR(), *current=turn("user");
    add(out,current);
    put(current,"initial",copy(initial));
    call(current,"check_status_bar",OBJ());
    EACH(a,get(criteria,"actions")) {
        const char *role=str(a,"requestor");
        if (!one_of(role,"assistant user")) { drop(out); return NULL; }
        if (!EQ(role,str(current,"role"))) { current=turn(role); add(out,current); }
        call(current,str(a,"name"),copy(get(a,"arguments")));
    }
    if (len(out)==1) { current=turn("assistant"); add(out,current); }
    cJSON_InsertItemInArray(get(at(out,1),"calls"),0,D("name",S("get_customer_by_phone"),
        "arguments",D("phone_number",S(phone))));
    put(current,"checks",copy(get(criteria,"env_assertions")));
    return out;
}

static bool connected(J *s) {
    return !flag(s,"airplane") && !flag(s,"locked") && !flag(s,"suspended") &&
           !flag(s,"detached") && !flag(s,"bad_apn") && !flag(s,"needs_reboot");
}
static bool data_on(J *s) {
    return connected(s) && !flag(s,"data_off") &&
        (!flag(s,"abroad") || (flag(s,"line_roaming") && flag(s,"roaming"))) &&
        number(s,"usage",0)<=15+number(s,"refuel",0);
}
static bool update(J *s,const char *op,J *a) {
    const struct { const char *name,*key; int value; } rules[]={
        {"turn_airplane_mode_on","airplane",1},{"toggle_airplane_mode","airplane",-1},
        {"turn_data_off","data_off",1},{"toggle_data","data_off",-1},
        {"turn_data_saver_mode_on","saver",1},{"toggle_data_saver_mode","saver",-1},
        {"break_vpn","vpn",1},{"disconnect_vpn","vpn",0},
        {"enable_roaming","line_roaming",1},{"disable_roaming","line_roaming",0},
        {"turn_roaming_off","roaming",0},{"turn_roaming_on","roaming",1},{"toggle_roaming","roaming",-1},
        {"lock_sim_card","locked",1},{"unseat_sim_card","detached",1},{"reseat_sim_card","detached",0},
        {"break_apn_settings","bad_apn",1},{"break_apn_mms_setting","bad_mms",1},
        {"toggle_wifi_calling","wifi",-1},{"reboot_device","needs_reboot",0},
        {"transfer_to_human_agents","escalated",1},{NULL,NULL,0}};
    for (int i=0;rules[i].name;i++) if (EQ(op,rules[i].name)) {
        put(s,rules[i].key,B(rules[i].value<0?!flag(s,rules[i].key):rules[i].value));
        return true;
    }
    if (EQ(op,"set_user_info")) put(s,"phone",copy(get(a,"phone_number")));
    else if (EQ(op,"set_network_mode_preference")) put(s,"slow",B(!EQ(str(a,"mode"),"4g_5g_preferred")));
    else if (EQ(op,"set_user_location")) put(s,"abroad",B(flag(a,"abroad")));
    else if (EQ(op,"set_data_usage")) put(s,"usage",copy(get(a,"data_used_gb")));
    else if (EQ(op,"set_wifi_calling")) put(s,"wifi",B(flag(a,"enabled")));
    else if (EQ(op,"refuel_data")) put(s,"refuel",N(number(s,"refuel",0)+number(a,"gb_amount",0)));
    else if (EQ(op,"reset_apn_settings")) {
        put(s,"bad_apn",B(false)); put(s,"bad_mms",B(false)); put(s,"needs_reboot",B(true));
    } else if (one_of(op,"remove_app_permission grant_app_permission")) {
        if (!one_of(str(a,"permission"),"sms storage") || !EQ(str(a,"app_name"),"messaging")) return false;
        put(s,str(a,"permission"),B(EQ(op,"remove_app_permission")));
    } else if (EQ(op,"suspend_line_for_overdue_bill")) {
        put(s,"bill",copy(get(a,"new_bill_id"))); put(s,"suspended",B(true)); put(s,"expired",B(flag(a,"contract_ended")));
    } else if (EQ(op,"send_payment_request")) {
        if (!EQ(str(a,"bill_id"),str(s,"bill"))) return false;
        put(s,"requested",B(true));
    } else if (EQ(op,"make_payment")) {
        if (!flag(s,"requested")) return false;
        put(s,"paid",B(true));
    } else if (EQ(op,"resume_line")) {
        if (!flag(s,"paid") || flag(s,"expired")) return false;
        put(s,"suspended",B(false)); put(s,"needs_reboot",B(true));
    } else if (EQ(op,"check_status_bar") || EQ(op,"simulate_network_search")) put(s,"last_signal",B(connected(s)));
    else if (EQ(op,"get_customer_by_phone")) return EQ(str(a,"phone_number"),str(s,"phone"));
    else return false;
    return true;
}
static bool check(J *s,J *test) {
    const char *op=str(test,"func_name");
    J *a=get(test,"arguments");
    bool good=false;
    if (EQ(op,"assert_mobile_data_status")) good=data_on(s)==flag(a,"expected_status");
    else if (EQ(op,"assert_service_status")) good=EQ(str(a,"expected_status"),connected(s)?"connected":"no_service");
    else if (EQ(op,"assert_internet_speed"))
        good=data_on(s) && !flag(s,"slow") && !flag(s,"saver") && !flag(s,"vpn") &&
             number(a,"expected_speed",0)==200 && EQ(str(a,"expected_desc"),"excellent");
    else if (EQ(op,"assert_data_refueling_amount")) good=number(s,"refuel",0)==number(a,"expected_amount",-1);
    else if (EQ(op,"assert_no_overdue_bill")) good=flag(s,"paid") && EQ(str(a,"overdue_bill_id"),str(s,"bill"));
    else if (EQ(op,"assert_can_send_mms"))
        good=(data_on(s) && !flag(s,"sms") && !flag(s,"storage") && !flag(s,"bad_mms") &&
              !flag(s,"wifi") && !flag(s,"slow"))==flag(a,"expected_status");
    else return false;
    return good==flag(test,"assert_value");
}
J *mobile_step(J *segment,J *previous) {
    J *s=previous?copy(get(previous,"state")):OBJ();
    EACH(a,get(segment,"initial")) if (!update(s,str(a,"func_name"),get(a,"arguments"))) goto error;
    EACH(a,get(segment,"calls")) if (!update(s,str(a,"name"),get(a,"arguments"))) goto error;
    J *checks=ARR();
    EACH(test,get(segment,"checks")) add(checks,B(check(s,test)));
    return D("state",s,"checks",checks,"calls",N(number(previous,"calls",0)+len(get(segment,"calls"))));
error:
    drop(s); return NULL;
}
