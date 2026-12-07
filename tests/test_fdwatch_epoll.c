/* Linux fdwatch regression: bounded ready batches and stale fd recycling.
 * This is intentionally standalone and links to the real fdwatch backend.
 */
#include "config.h"
#include "fdwatch.h"
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

#ifdef HAVE_EPOLL
enum { READY_PIPES = 1300 };
static int pipes[READY_PIPES][2];
static unsigned char seen[READY_PIPES];

static void fail(const char *message)
{
    fprintf(stderr, "fdwatch epoll test: %s\n", message);
    exit(1);
}

int main(void)
{
    int i, ready, passes = 0, count = 0;
    int old[2], replacement[2], old_read_fd;
    void *client;

    fdwatch_set_capacity(4096);
    if (fdwatch_get_nfiles() < 2 * READY_PIPES + 16) {
        puts("fdwatch epoll: skipped (descriptor limit too low)");
        return 0;
    }
    for (i = 0; i < READY_PIPES; ++i) {
        if (pipe(pipes[i]) != 0)
            fail("creating test pipe");
        fdwatch_add_fd(pipes[i][0], (void *)(uintptr_t)(i + 1), FDW_READ);
        if (write(pipes[i][1], "a", 1) != 1)
            fail("making pipe readable");
    }

    /* More descriptors must be ready than fit in one epoll event batch. */
    while (count < READY_PIPES && ++passes < 8) {
        ready = fdwatch(1000);
        if (ready <= 0 || ready > 1024)
            fail("bad event batch size or missing ready events");
        while ((client = fdwatch_get_next_client_data()) != (void *)-1) {
            char byte;
            i = (int)(uintptr_t)client - 1;
            if (i < 0 || i >= READY_PIPES || seen[i])
                fail("duplicate or invalid event data");
            if (!fdwatch_check_fd(pipes[i][0]))
                fail("readable fd not reported readable");
            if (read(pipes[i][0], &byte, 1) != 1)
                fail("reading ready pipe");
            seen[i] = 1;
            ++count;
            fdwatch_del_fd(pipes[i][0]);
            close(pipes[i][0]);
            close(pipes[i][1]);
        }
    }
    if (count != READY_PIPES || passes < 2)
        fail("ready event batching lost events");

    /* Retire a descriptor after epoll_wait but before consuming its event.
     * Reuse its numeric fd for a new client.  The buffered stale event must
     * not be dispatched with the new client's pointer. */
    if (pipe(old) != 0)
        fail("creating stale event pipe");
    old_read_fd = old[0];
    fdwatch_add_fd(old[0], (void *)(uintptr_t)1, FDW_READ);
    if (write(old[1], "b", 1) != 1 || fdwatch(1000) != 1)
        fail("preparing stale event");
    fdwatch_retire_closing_fd(old[0]);
    close(old[0]);
    close(old[1]);
    if (pipe(replacement) != 0 || replacement[0] != old_read_fd)
        fail("reusing retired descriptor");
    fdwatch_add_fd(replacement[0],
                   (void *)(uintptr_t)(READY_PIPES + 1), FDW_READ);
    if (fdwatch_get_next_client_data() != (void *)-1)
        fail("stale event delivered to reused descriptor");
    if (write(replacement[1], "c", 1) != 1 || fdwatch(1000) != 1)
        fail("new client readiness not observed");
    client = fdwatch_get_next_client_data();
    if ((uintptr_t)client != READY_PIPES + 1 ||
        !fdwatch_check_fd(replacement[0]))
        fail("new owner got wrong readiness/data");
    fdwatch_del_fd(replacement[0]);
    close(replacement[0]);
    close(replacement[1]);

    puts("fdwatch epoll: bounded batches and stale fd reuse passed");
    return 0;
}
#else
int main(void) { puts("fdwatch epoll: skipped (not enabled)"); return 0; }
#endif
