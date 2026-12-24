#ifndef AGENTOS_CLIENT_H
#define AGENTOS_CLIENT_H
#ifdef __cplusplus
extern "C" {
#endif

/* Synchronous Unix socket client. NULL selects the daemon's default socket.
 * Each operation opens a fresh connection. Use one handle per caller.
 * Free each returned JSON string with free(). NULL means a client or service
 * error. A completed workflow can still have status FAILED or CANCELLED.
 * The borrowed error text and timeout flag refer to the most recent call. */
typedef struct agentos_client agentos_client;
agentos_client *agentos_client_new(const char *socket_path);
void agentos_client_free(agentos_client *client);
const char *agentos_error(const agentos_client *client);
int agentos_timed_out(const agentos_client *client);

/* Supply JSON objects as UTF-8 strings. options may be NULL, or contain
 * request_id, policy, peer_wait, workers and other submission options.
 * submit returns the entire acknowledgement including id and any reused flag.
 * A wait timeout of zero blocks indefinitely. Timing out never cancels a job. */
char *agentos_status(agentos_client *client);
char *agentos_validate(agentos_client *client,const char *workflow,const char *options);
char *agentos_submit(agentos_client *client,const char *workflow,const char *options);
char *agentos_wait(agentos_client *client,const char *id,int timeout_seconds);
char *agentos_result(agentos_client *client,const char *id);
char *agentos_cancel(agentos_client *client,const char *id);
char *agentos_run(agentos_client *client,const char *workflow,const char *options);
char *agentos_request(agentos_client *client,const char *request_json,int timeout_seconds);

/* Only events with seq > after are delivered. The event string is borrowed
 * until the callback returns. Return nonzero to stop watching locally.
 * watch returns 0 on completion, 1 on early stop and -1 on error. */
typedef int (*agentos_event_fn)(const char *event_json,void *user);
int agentos_watch(agentos_client *client,const char *id,int after,agentos_event_fn callback,void *user);

#ifdef __cplusplus
}
#endif
#endif
