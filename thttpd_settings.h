/* Central user settings for thttpd 2.26-L2K.
 * Edit this file, then run ./configure && make.
 * Existing -C configfile options remain supported as runtime overrides.
 * PHP source protection remains active even if PHP_ENABLED=0.
 */
#ifndef THTTPD_SETTINGS_H
#define THTTPD_SETTINGS_H

/* Default daemon settings; command line and -C override these. */
#define THTTPD_DEFAULT_PORT 80
#define THTTPD_DEFAULT_DIR ((char*)0)
#define THTTPD_DEFAULT_USER "nobody"
#define THTTPD_DEFAULT_CGI_PATTERN "/cgi-bin/*"
#define THTTPD_DEFAULT_CGI_LIMIT 50
#define THTTPD_DEFAULT_CHROOT 0
#define THTTPD_DEFAULT_VHOST 0
#define THTTPD_DEFAULT_DEBUG 0

/* A transparent TLS relay never sanitizes HTTP headers. Reserve a distinct
 * loopback source for its backend connections; never trust XFF from it. */
#define THTTPD_TLS_RELAY_SOURCE "127.0.0.2"

/* DDoS and PHP runtime options live in thttpd.conf. */
#include "runtime_settings.h"
#endif
