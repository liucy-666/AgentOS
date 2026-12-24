#ifndef AGENTOS_H
#define AGENTOS_H
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <limits.h>
#include <time.h>
#include "cJSON.h"
#include "agentos_client.h"

#define MODEL_OPS "delegate model context_summary repository_propose"
#define MAX_TASKS 1024
#define MAX_BLOCKS 128
#define MAX_PAYLOAD (16u * 1024 * 1024)
#define MIB (1024u * 1024)
#define ERRLEN 2112
#define TOOL_LIMIT (48u*1024)
#define EACH(x,j) for (J *x = (j) ? (j)->child : NULL; x; x=x->next)
#define D(...) fields(__VA_ARGS__, (const char *)NULL)
#define EQ(x,y) (strcmp((x),(y))==0)
#define OBJ cJSON_CreateObject
#define ARR cJSON_CreateArray
#define N cJSON_CreateNumber
#define B cJSON_CreateBool
#define NIL cJSON_CreateNull
#define drop cJSON_Delete
#define get cJSON_GetObjectItemCaseSensitive
#define at cJSON_GetArrayItem
#define len cJSON_GetArraySize
#define add cJSON_AddItemToArray
#define isarr cJSON_IsArray
#define isobj cJSON_IsObject
#define isstr cJSON_IsString
#define isnum cJSON_IsNumber

typedef cJSON J;
typedef char Error[ERRLEN];
J *S(const char *s);
J *copy(const J *v);
J *fields(const char *key, ...);
void put(J *d, const char *key, J *owned);
const char *text(const J *s);
const char *str(const J *d, const char *key);
double number(const J *d, const char *key, double fallback);
bool integer(const J *v, double lo, double hi);
bool flag(const J *d, const char *key);
bool one_of(const char *word, const char *words);
bool strings(J *arr);
int index_of(J *arr, const char *name);
char *format(const char *fmt, ...);
char *encode(J *v);
J *parse(const char *s);
char *read_all(FILE *f, size_t limit);
char *read_path(const char *name, size_t limit);
J *load(const char *file);
void print_json(FILE *f, J *value);
J *failure(const char *fmt, ...);
double now(void);
void delay_ms(unsigned ms);
bool digest(const void *data, size_t n, char out[65]);
char *fold(const char *s, bool full);
bool utf8(const char *s);
int reject(char *err, const char *fmt, ...);

typedef struct Block Block;
typedef struct { Block *block; size_t off, size; } Slice;
typedef struct { Slice *item; int count; } Context;
typedef enum { WAITING, READY, RUNNING, WAITING_MESSAGE, SUSPENDED,
               SUCCEEDED, FAILED, SKIPPED, CANCELLED } State;
typedef struct Task {
    J *spec, *result, *received, *tool;
    const char *id, *op;
    struct Task *parent, **deps;
    int index, ndeps, dispatch_seq;
    struct Task *wake_target;
    char wait_reason[32], wait_for[101];
    double wait_since;
    State state, previous;
    Context ctx;
    Error error;
    int attempts, step, pid, fd, depth, recoveries;
    bool held, model, peer, resumed;
    double ready, deadline, receive_until, paused;
    char *group;
    uint64_t group_inode;
    bool frozen;
    double terminate_at;
    J *reply;
    int backend;
    uint64_t kv_estimate, prefix_bytes;
    bool affinity;
} Task;

typedef struct {
    int workers, memory, slots, busy, reserved, models, limit;
    double recovery, pressure, cpu, io, free_mib, ceiling, sample;
    double peak[2][16];
    unsigned samples[2];
    long events;
    const char *reason;
    struct Backend *backends;
    int backend_count, history;
    /* Set only by the benchmark executable for its built-in C workload. */
    J *(*experiment)(Task *);
} Pool;

typedef enum { GROUP_RESERVE, GROUP_CONFIRM, GROUP_FORGET } GroupAction;
typedef struct Run {
    void *registry;
    bool (*track_group)(void *,const char *,const char *,const char *,uint64_t,GroupAction);
    Pool *pool;
    J *opts, *channels, *mail, *peak, *pending;
    Task **tasks;
    int count, active, models, reserved, seq, finished;
    int max_workers, max_models, memory;
    long long tokens;
    double started, last_grant, wall;
    char workflow_id[64];
    int segment;
    const char *policy, *wait, *root;
    bool live, compress, cancelled, dirty, inherit;
    FILE *log;
    void *blocks;
} Run;

bool context_make(Run *, Context *, Context *, J *, char *);
J *chunks(Context *);
void context_free(Run *, Context *);
J *context_stats(Run *);
bool init_run(Run *, Pool *, J *, J *, FILE *, char *);
bool register_tasks(Run *, Task *, J *, Context *, char *);
void free_run(Run *);
Task *lookup(Run *, const char *);
void event(Run *, Task *, const char *, J *);
void change(Run *, Task *, State, const char *);
const char *state_name(State);
bool tick(Run *);
J *summary(Run *);
J *snapshot(Run *);
bool restore_run(Run *, J *, char *);
bool control(Run *, Task *, const char *, int, char *);
void cancel_run(Run *, const char *);
void release(Run *, Task *);
void fail_task(Run *, Task *, const char *);
typedef struct {
    Task *next, *baseline, *via[MAX_TASKS];
    int effective;
    bool aged;
} Choice;
void choose_ready(Run *, Choice *);
void explain_choice(const Choice *, J *);
void dispatch(Run *, const Choice *);
int peer_sources(Run *, Task *, Task **);
void work_poll(Run *, Task *);
void stop_worker(Run *, Task *);
bool worker_signal(Task *, bool);
void request_termination(Run *,Task *);
void peer_step(Run *, Task *);
bool peer_ready(Run *, Task *);
bool admits(Run *, Task *, Task *);
const char *blocked_by(Run *, Task *, Task *);
void wait_reason(Run *, Task *, const char *, const char *);
void sample_pool(Pool *, const char *);
int allowance(Run *, Task *);
void pool_init(Pool *, int, int, int);
void pool_free(Pool *);
bool inference_configure(Pool *, const char *, const char *, const char *);
const char *backend_url(Pool *, int);
const char *inference_limit(Pool *, Task *, Task *);
bool inference_prepare(Pool *, Task *);
bool route(Run *, Task *, bool);
J *route_info(Pool *, Task *);
J *inference_status(Pool *);
void inference_feedback(Run *, Task *, J *);
J *doctor(const char *);
bool group_valid(const char *);
bool group_enter(Run *, Task *, char *);
bool group_freeze(Task *, bool);
bool drain_group(const char *,const char *,const char *,uint64_t);
J *group_info(Task *);
void group_remove(Run *, Task *);
J *operate(Task *, J *, J *, const char *, bool);
J *model_job(Task *, J *, J *, const char *, bool);
bool configured(void);
J *configured_model(void);
J *model_metrics(J *);
typedef struct {
    char bytes[2][TOOL_LIMIT+1];
    size_t size[2];
    bool overflow;
} ToolOutput;
bool tool_append(ToolOutput *,int,const char *,size_t);
J *tool_result(ToolOutput *,int);
bool find_bwrap(char *,size_t);
J *sandbox(J *, J *, J *, bool, bool);
J *repository(Task *, J *, const char *, bool);
bool valid_tool(J *);
J *make_goal(const char *, J *, const char *, int, char *);
int run_cli(int, char **);
int daemon_cli(int, char **);
int client_cli(int, char **);
J *client_exchange(agentos_client *,J *,int,agentos_event_fn,void *);
void tree(J *, const char *, int);
int query_log(const char *, const char *, const char *);
J *child_spec(Task *, const char *, const char *, J *, J *);
J *plan_reply(Task *, J *, int);
J *json_reply(char *);
char *completion(Task *, const char *, const char *, J *, bool, J **, char *);
bool optnum(const char *, double, double, bool, double *);
bool launch_option(J *, const char *, const char *);
void launch_worker(Run *, Task *);
const char *block_key(Block *);
char *default_path(const char *);
int unix_socket(const char *, bool);
#endif
