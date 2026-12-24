#ifndef AGENTOS_TRACE_H
#define AGENTOS_TRACE_H
#include "agentos.h"

J *telecom_segments(J *);
J *mobile_step(J *,J *);
bool retail_init(const char *);
void retail_close(void);
J *retail_segments(J *);
J *store_step(J *,J *);
J *trace_workflow(J *);
J *trace_job(Task *);
bool trace_check(Run *,int *,int *,int *);
#endif
