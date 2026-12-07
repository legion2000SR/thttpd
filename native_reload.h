/* Strict, in-process configuration reload for live-safe settings. */
#ifndef THTTPD_NATIVE_RELOAD_H
#define THTTPD_NATIVE_RELOAD_H
int native_reload_init(const char *config_path);
int native_reload_apply(int *json_access, int *json_stats);
void native_reload_close(void);
#endif
