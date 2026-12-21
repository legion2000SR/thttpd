/* mmc.h - header file for mmap cache package
**
** Copyright © 1998,2014 by Jef Poskanzer <jef@mail.acme.com>.
** All rights reserved.
**
** Redistribution and use in source and binary forms, with or without
** modification, are permitted provided that the following conditions
** are met:
** 1. Redistributions of source code must retain the above copyright
**    notice, this list of conditions and the following disclaimer.
** 2. Redistributions in binary form must reproduce the above copyright
**    notice, this list of conditions and the following disclaimer in the
**    documentation and/or other materials provided with the distribution.
**
** THIS SOFTWARE IS PROVIDED BY THE AUTHOR AND CONTRIBUTORS ``AS IS'' AND
** ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
** IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
** ARE DISCLAIMED.  IN NO EVENT SHALL THE AUTHOR OR CONTRIBUTORS BE LIABLE
** FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
** DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS
** OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION)
** HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
** LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY
** OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF
** SUCH DAMAGE.
*/

#ifndef _MMC_H_
#define _MMC_H_

/* Default crossover; medium files are eligible only for busy prefork
 * configurations. Keep the backing-FD threshold in sync at worker startup. */
#ifndef THTTPD_SENDFILE_THRESHOLD
#define THTTPD_SENDFILE_THRESHOLD (256 * 1024)
#endif
#define THTTPD_MEDIUM_SENDFILE_THRESHOLD (64 * 1024)

/* Hard limits for process-private static response snapshots. Files larger
 * than the per-file limit, or files that do not fit the worker budget,
 * are served from a verified open descriptor instead. */
#ifndef THTTPD_SNAPSHOT_FILE_LIMIT
#define THTTPD_SNAPSHOT_FILE_LIMIT (8U * 1024U * 1024U)
#endif
#ifndef THTTPD_SNAPSHOT_WORKER_LIMIT
#define THTTPD_SNAPSHOT_WORKER_LIMIT (64U * 1024U * 1024U)
#endif

/* Open a regular file and verify its identity against the authorised stat.
 * Caller owns the returned fd. Returns -1 on error. */
int mmc_open_verified(const char* filename, const struct stat* expected);

/* Returns a pinned snapshot or NULL. On budget rejection only, sets
 * *stream_required to 1; all other failures leave it zero. */
void* mmc_map(char* filename, struct stat* sbP, struct timeval* nowP,
              int* stream_required);

/* Done with an mmap()ed area that was returned by mmc_map().
** If you have a stat buffer on the file, pass it in, otherwise pass 0.
** Same for the current time.
*/
void mmc_unmap( void* addr, struct stat* sbP, struct timeval* nowP );

#ifdef __linux__
/* Enable medium-file backing descriptors before serving requests. */
void mmc_enable_medium_sendfile(void);

/* Borrow a validated large-file descriptor while the caller holds the map.
 * Never close the returned fd; mmc_unmap() releases the map reference. */
int mmc_get_cached_fd(void* addr, struct stat* sbP);
#endif

/* Clean up the mmc package, freeing any unused storage.
** This should be called periodically, say every five minutes.
** If you have the current time, pass it in, otherwise pass 0.
*/
void mmc_cleanup( struct timeval* nowP );

/* Free all storage, usually in preparation for exitting. */
void mmc_term( void );

/* Generate debugging statistics syslog message. */
void mmc_logstats( long secs );

#endif /* _MMC_H_ */
