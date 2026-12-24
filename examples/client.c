/* Minimal client. No CLI subprocess, daemon headers or JSON library required. */
#include <agentos_client.h>
#include <stdio.h>
#include <stdlib.h>

int main(int argc,char **argv) {
    if (argc>2) { fprintf(stderr,"usage: %s [socket]\n",argv[0]); return 2; }
    agentos_client *client=agentos_client_new(argc==2?argv[1]:NULL);
    if (!client) return 2;
    const char *workflow="{\"tasks\":[{\"id\":\"hello\",\"op\":\"sleep\",\"args\":{\"seconds\":0.01}}]}";
    char *out=agentos_run(client,workflow,"{\"workers\":1}");
    int rc=out?0:1;
    if (out) puts(out);
    else fprintf(stderr,"%s\n",agentos_error(client));
    free(out);
    agentos_client_free(client);
    return rc;
}
