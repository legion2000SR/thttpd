/* Private, read-only local monitoring for the HTTP worker pool. */
#ifndef THTTPD_ADMIN_METRICS_H
#define THTTPD_ADMIN_METRICS_H
#include <stdint.h>
#include <sys/types.h>

int admin_metrics_shared_init(void);
void admin_metrics_accepted(int worker_slot);
void admin_metrics_completed(long long sent, int worker_slot);
void admin_metrics_reset_worker(int worker_slot);
int admin_metrics_listen(const char *path);
void admin_metrics_serve(int fd, unsigned worker_count, pid_t supervisor_pid);
void admin_metrics_cleanup(int fd, const char *path);
#endif
