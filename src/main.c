#include "agentos.h"

int main(int argc,char **argv) {
    const char *name=strrchr(argv[0],'/');
    name=name?name+1:argv[0];
    if (EQ(name,"agentosd")) return daemon_cli(argc,argv);
    if (EQ(name,"agentctl")) return client_cli(argc,argv);
    return run_cli(argc,argv);
}
