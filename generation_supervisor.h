/* Master/worker generation lifecycle for full native configuration reload. */
#ifndef THTTPD_GENERATION_SUPERVISOR_H
#define THTTPD_GENERATION_SUPERVISOR_H
int generation_master_start(int argc, char **argv, const char *executable,
                            const char *config, const char *pidfile, int debug);
/* Notify parent only when a worker has installed its listening descriptors. */
void generation_worker_ready(int fd);
void generation_worker_supervisor_close(int fd);
#endif
