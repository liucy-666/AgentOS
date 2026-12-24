#include "agentos.h"

/* A choice belongs to one scheduling turn, never to a checkpoint. The base
 * priority is owned by the workflow and can change through reprioritize. */
typedef struct {
    int base, effective;
    bool needed;
} Rank;

static bool active(Task *t) {
    return t->state<SUCCEEDED && t->state!=SUSPENDED && !t->terminate_at;
}
static void donate(Choice *c,Rank *ranks,Task **queue,int *tail,Task *from,Task *to) {
    int p=ranks[from->index].effective;
    Rank *dest=&ranks[to->index];
    if (dest->effective>=p || !active(to)) return;
    dest->effective=p;
    c->via[to->index]=from;
    queue[(*tail)++]=to;
}

/* Start at the highest priority, seeding all equal-priority roots together.
 * A node reached from a higher priority never needs another update. Equal
 * priority cycles stop at the comparison above. Each active task is expanded
 * at most once, even for diamonds and mixed dependency/message cycles. */
static void propagate(Run *r,Choice *c,Rank *ranks) {
    Task *queue[MAX_TASKS];
    int head=0,tail=0;
    for (int p=10;p>=-10;p--) {
        for (int i=0;i<r->count;i++) {
            Task *t=r->tasks[i];
            if (ranks[i].effective==p && active(t)) queue[tail++]=t;
        }
        while (head<tail) {
            Task *t=queue[head++];
            if (t->state==WAITING && r->inherit) {
                bool failed=false;
                for (int k=0;k<t->ndeps;k++) if (t->deps[k]->state>SUCCEEDED) { failed=true; break; }
                if (!failed) for (int k=0;k<t->ndeps;k++)
                    donate(c,ranks,queue,&tail,t,t->deps[k]);
            }
            if (!t->peer || !t->receive_until || peer_ready(r,t)) continue;
            Task *sources[16];
            int n=peer_sources(r,t,sources);
            if (n && t->wake_target) ranks[t->wake_target->index].needed=true;
            for (int k=0;k<n;k++) {
                Task *source=sources[k];
                ranks[source->index].needed=true;
                if (r->inherit) donate(c,ranks,queue,&tail,t,source);
            }
        }
    }
}

typedef struct { Task *task; double score; bool aged; } Pick;
static void consider(Pick *best,Task *t,double score,bool aged) {
    if (best->task) {
        if (aged!=best->aged) { if (!aged) return; }
        else if (aged && t->ready!=best->task->ready) {
            if (t->ready>best->task->ready) return;
        } else if (score<=best->score) return;
    }
    *best=(Pick){t,score,aged};
}

/* Rank only tasks that fit the current hard budgets. Compare the inherited
 * and base scores over the very same candidates and time sample. Neither
 * pass reserves a slot or mutates pressure recovery. */
void choose_ready(Run *r,Choice *c) {
    c->next=NULL;
    int first=0;
    while (first<r->count) {
        Task *t=r->tasks[first];
        if (t->state==READY && admits(r,t,NULL)) break;
        first++;
    }
    if (first==r->count) return;
    bool fifo=EQ(r->policy,"fifo"), adaptive=EQ(r->policy,"adaptive");
    Rank ranks[MAX_TASKS];
    for (int i=0;i<r->count;i++) {
        int base=(int)number(r->tasks[i]->spec,"priority",0);
        ranks[i]=(Rank){base,base,false};
        c->via[i]=NULL;
    }
    if (adaptive) propagate(r,c,ranks);
    Pick selected={0},baseline={0};
    double when=now();
    for (int i=first;i<r->count;i++) {
        Task *t=r->tasks[i];
        if (t->state!=READY || !admits(r,t,NULL)) continue;
        double age=when-t->ready;
        bool aged=adaptive && age>=1;
        double common=age*4-t->depth*.1+(t->resumed?50:0)+(ranks[i].needed?120:0);
        consider(&selected,t,fifo?-t->ready:common+ranks[i].effective*10,aged);
        if (r->inherit) consider(&baseline,t,common+ranks[i].base*10,aged);
    }
    c->next=selected.task;
    c->baseline=baseline.task;
    c->aged=selected.aged;
    c->effective=ranks[c->next->index].effective;
}
void explain_choice(const Choice *c,J *row) {
    Task *t=c->next;
    put(row,"base_priority",N(number(t->spec,"priority",0)));
    put(row,"effective_priority",N(c->effective));
    if (c->aged) put(row,"oldest_ready",B(true));
    if (c->baseline && c->baseline!=t) put(row,"without_inheritance",S(c->baseline->id));
    if (!c->via[t->index]) return;
    Task *path[MAX_TASKS];
    int length=0;
    for (Task *v=t;v;v=c->via[v->index]) path[length++]=v;
    J *ids=ARR();
    while (length) add(ids,S(path[--length]->id));
    put(row,"inheritance_path",ids);
}
