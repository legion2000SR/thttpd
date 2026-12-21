# Process this file with automake to produce Makefile.in

# Copyright � 1995,1998 by Jef Poskanzer <jef@mail.acme.com>.
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions
# are met:
# 1. Redistributions of source code must retain the above copyright
#    notice, this list of conditions and the following disclaimer.
# 2. Redistributions in binary form must reproduce the above copyright
#    notice, this list of conditions and the following disclaimer in the
#    documentation and/or other materials provided with the distribution.
# 
# THIS SOFTWARE IS PROVIDED BY THE AUTHOR AND CONTRIBUTORS ``AS IS'' AND
# ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED.  IN NO EVENT SHALL THE AUTHOR OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS
# OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION)
# HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
# LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY
# OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF
# SUCH DAMAGE.

ACLOCAL_AMFLAGS = -I m4

# Harden release binaries against code injection and memory corruption.
# Override CFLAGS/LDFLAGS for sanitizer builds as appropriate.
AM_CPPFLAGS = -D_FORTIFY_SOURCE=2
AM_CFLAGS = -fstack-protector-strong -fPIE -fno-strict-overflow
AM_LDFLAGS = -pie -Wl,-z,relro -Wl,-z,now -Wl,-z,noexecstack

DIST_SUBDIRS = cgi-src extras
SUBDIRS = cgi-src extras

man_MANS = thttpd.8

sbin_PROGRAMS = thttpd
thttpd_SOURCES = thttpd.c libhttpd.c http_framing.c admin_metrics.c native_reload.c server_control.c generation_supervisor.c fdwatch.c mmc.c timers.c match.c tdate_parse.c mime_encodings.h mime_types.h

# The TLS frontend is a separate executable; the original HTTP daemon remains
# free of OpenSSL dependencies, including when --with-openssl is selected.
if WITH_OPENSSL
sbin_PROGRAMS += thttpd-tls
thttpd_tls_SOURCES = tls_frontend.c
thttpd_tls_LDADD = -lssl -lcrypto
endif
EXTRA_DIST = tests/test_security_review.py tests/test_static_memory.py tests/test_http11_concurrency.py tests/benchmark_http11.py tests/test_cli_help.py admin_metrics.h native_reload.h server_control.h generation_supervisor.h tests/test_stage2_administration.py tests/test_keepalive.py tests/test_sendfile_cork.py tests/test_reload_config_domains.py tests/test_wordpress_fastcgi.py tests/test_real_php_fpm.py tests/test_wordpress_mariadb.py thttpd.8 TLS_README.md config.h match.h libhttpd.h fdwatch.h mmc.h timers.h tdate_parse.h runtime_settings.h php_config.h php_fastcgi.h proxy_xff.h ddos_config.h local_security_config.h thttpd_settings.h version.h tests/test_fdwatch_epoll.c
