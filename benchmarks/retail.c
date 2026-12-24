/* Replay the retail traces against read-only catalogs. Each turn keeps a
 * private overlay of touched users and orders. Audit compares net mutations
 * rather than treating two differently formatted responses as equivalent. */
#include "trace.h"
#include <math.h>
static J *orders,*users,*products;
static J *table(const char *root,const char *name) {
    char *path=format("%s/%s.json",root,name);
    J *j=load(path); free(path); return j;
}
bool retail_init(const char *root) {
    orders=table(root,"orders"); users=table(root,"users"); products=table(root,"products");
    return isobj(orders) && isobj(users) && isobj(products);
}
void retail_close(void) {
    drop(orders); drop(users); drop(products);
    orders=users=products=NULL;
}
J *retail_segments(J *row) {
    J *out=ARR(), *live=ARR(), *audit=ARR(), *ids=ARR(), *obs=ARR();
    add(out,D("role",S("user"),"retail",B(true),"calls",live,"observations",obs));
    add(out,D("role",S("assistant"),"retail",B(true),"calls",audit));
    EACH(msg,get(row,"traj")) {
        if (EQ(str(msg,"role"),"tool")) {
            if (!EQ(str(msg,"tool_call_id"),text(at(ids,len(obs))))) goto bad;
            char hash[65]; const char *value=str(msg,"content");
            if (!digest(value,strlen(value),hash)) goto bad;
            add(obs,S(hash));
        }
        EACH(item,get(msg,"tool_calls")) {
            J *fn=get(item,"function"), *args=parse(str(fn,"arguments"));
            if (!isobj(args) || !*str(fn,"name")) { drop(args); goto bad; }
            add(ids,copy(get(item,"id")));
            add(live,D("name",S(str(fn,"name")),"arguments",args));
        }
    }
    if (len(ids)!=len(obs)) goto bad;
    J *reference=get(get(get(row,"info"),"task"),"actions");
    if (!isarr(reference)) goto bad;
    EACH(a,reference) if (!EQ(str(a,"name"),"transfer_to_human_agents"))
        add(audit,D("name",S(str(a,"name")),"arguments",copy(get(a,"kwargs"))));
    drop(ids); return out;
bad:
    drop(ids); drop(out); return NULL;
}

static J *touch(J *overlay,J *base,const char *id) {
    if (!get(base,id)) return NULL;
    if (!get(overlay,id)) put(overlay,id,copy(get(base,id)));
    return get(overlay,id);
}
static void adjust(J *method,double amount) {
    if (EQ(str(method,"source"),"gift_card"))
        put(method,"balance",N(round((number(method,"balance",0)-amount)*100)/100));
}
static bool enough(J *method,double amount) {
    return method && (!EQ(str(method,"source"),"gift_card") || number(method,"balance",0)>=amount);
}
static J *payment(const char *method,double cost) {
    return D("payment_method_id",S(method),"amount",N(fabs(cost)),
             "transaction_type",S(cost>0?"payment":"refund"));
}
static bool address(J *row,J *args) {
    if (!row) return false;
    J *address=OBJ();
    const char *keys[]={"address1","address2","city","state","country","zip",NULL};
    for (int i=0;keys[i];i++) {
        if (!isstr(get(args,keys[i]))) { drop(address); return false; }
        put(address,keys[i],copy(get(args,keys[i])));
    }
    put(row,"address",address); return true;
}
static J *sorted_ids(J *list) {
    J *ordered=ARR();
    EACH(item,list) {
        int i=0;
        EACH(old,ordered) { if (strcmp(text(item),text(old))<0) break; i++; }
        cJSON_InsertItemInArray(ordered,i,copy(item));
    }
    return ordered;
}
static bool apply(J *db,const char *name,J *args) {
    const char *oid=str(args,"order_id"),*uid=str(args,"user_id"), *method=str(args,"payment_method_id");
    J *uo=get(db,"users"),*oo=get(db,"orders");
    if (EQ(name,"modify_user_address")) return address(touch(uo,users,uid),args);
    if (EQ(name,"get_user_details")) return get(users,uid)!=NULL;
    if (EQ(name,"get_product_details")) return get(products,str(args,"product_id"))!=NULL;
    if (EQ(name,"get_order_details")) return get(orders,oid)!=NULL;
    if (EQ(name,"find_user_id_by_email") || EQ(name,"find_user_id_by_name_zip")) {
        EACH(u,users) {
            if (EQ(name,"find_user_id_by_email") && EQ(str(u,"email"),str(args,"email"))) return true;
            if (EQ(str(get(u,"name"),"first_name"),str(args,"first_name")) &&
                EQ(str(get(u,"name"),"last_name"),str(args,"last_name")) &&
                EQ(str(get(u,"address"),"zip"),str(args,"zip"))) return true;
        }
        return false;
    }
    if (one_of(name,"transfer_to_human_agents think list_all_product_types calculate")) return true;
    J *o=touch(oo,orders,oid);
    if (!o) return false;
    J *u=touch(uo,users,str(o,"user_id")), *methods=get(u,"payment_methods"), *m=get(methods,method);
    J *history=get(o,"payment_history"), *first=at(history,0);
    bool delivered=one_of(name,"return_delivered_order_items exchange_delivered_order_items");
    if (!EQ(str(o,"status"),delivered?"delivered":"pending")) return false;
    if (EQ(name,"modify_pending_order_address")) return address(o,args);
    if (EQ(name,"cancel_pending_order")) {
        if (!EQ(str(args,"reason"),"no longer needed") && !EQ(str(args,"reason"),"ordered by mistake")) return false;
        int n=len(history);
        for (int i=0;i<n;i++) {
            J *p=at(history,i);
            const char *id=str(p,"payment_method_id"); double amount=number(p,"amount",0);
            add(history,payment(id,-amount)); adjust(get(methods,id),-amount);
        }
        put(o,"status",S("cancelled")); put(o,"cancel_reason",copy(get(args,"reason"))); return true;
    }
    if (EQ(name,"modify_pending_order_payment")) {
        double cost=number(first,"amount",0);
        const char *old=str(first,"payment_method_id");
        if (len(history)!=1 || EQ(old,method) || !enough(m,cost)) return false;
        add(history,payment(method,cost)); add(history,payment(old,-cost));
        adjust(m,cost); adjust(get(methods,old),-cost); return true;
    }
    if (!delivered && !EQ(name,"modify_pending_order_items")) return false;
    bool returns=EQ(name,"return_delivered_order_items");
    J *ids=get(args,"item_ids"), *next=get(args,"new_item_ids");
    if (!m || !strings(ids) || !len(ids) || (!returns && (!strings(next) || len(ids)!=len(next)))) return false;
    J *items=copy(get(o,"items"));
    if (!isarr(items)) { drop(items); return false; }
    bool *used=calloc((size_t)len(items)+1,sizeof(bool));
    double delta=0;
    bool ok=true;
    for (int i=0;i<len(ids);i++) {
        int k=0;
        J *item=NULL;
        EACH(row,items) {
            if (!used[k] && EQ(str(row,"item_id"),text(at(ids,i)))) { used[k]=true; item=row; break; }
            k++;
        }
        if (!item) { ok=false; break; }
        if (returns) continue;
        J *v=get(get(get(products,str(item,"product_id")),"variants"),text(at(next,i)));
        if (!v || !flag(v,"available")) { ok=false; break; }
        delta+=number(v,"price",0)-number(item,"price",0);
        put(item,"item_id",copy(at(next,i))); put(item,"price",copy(get(v,"price")));
        put(item,"options",copy(get(v,"options")));
    }
    free(used);
    delta=round(delta*100)/100;
    if (!ok || !enough(m,delta)) { drop(items); return false; }
    if (delivered) {
        drop(items);
        if (returns && !EQ(str(m,"source"),"gift_card") && !EQ(method,str(first,"payment_method_id"))) return false;
        put(o,"status",S(returns?"return requested":"exchange requested"));
        put(o,returns?"return_items":"exchange_items",sorted_ids(ids));
        put(o,returns?"return_payment_method_id":"exchange_payment_method_id",S(method));
        if (!returns) { put(o,"exchange_new_items",sorted_ids(next)); put(o,"exchange_price_difference",N(delta)); }
    } else {
        put(o,"items",items); put(o,"status",S("pending (item modified)"));
        adjust(m,delta); add(history,payment(method,delta));
    }
    return true;
}
static void prune(J *overlay,J *source) {
    for (J *item=overlay->child,*next;item;item=next) {
        next=item->next;
        if (cJSON_Compare(item,get(source,item->string),1)) drop(cJSON_DetachItemViaPointer(overlay,item));
    }
}
J *store_step(J *seg,J *prior) {
    J *changes=D("orders",OBJ(),"users",OBJ());
    int rejected=0;
    EACH(action,get(seg,"calls")) if (!apply(changes,str(action,"name"),get(action,"arguments"))) rejected++;
    prune(get(changes,"orders"),orders); prune(get(changes,"users"),users);
    int n=len(get(seg,"calls"));
    J *out=D("calls",N(n+number(prior,"calls",0)),"rejected",N(rejected+number(prior,"rejected",0)));
    if (!prior) put(out,"changes",changes);
    else {
        put(out,"state_match",B(cJSON_Compare(changes,get(prior,"changes"),1)));
        drop(changes);
    }
    return out;
}
