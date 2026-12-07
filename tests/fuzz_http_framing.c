/* Coverage-guided fuzzing of thttpd's incremental request-boundary parser.
 *
 * Build with clang's libFuzzer, ASan and UBSan. This exercises the actual
 * httpd_got_request() implementation, not a copied parser.
 * Header field interpretation is tested separately by black-box regression.
 */
#include <stdio.h>
#include <sys/stat.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "libhttpd.h"

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size)
{
    httpd_conn hc;
    size_t pos = 0;
    size_t chunk;
    int result = GR_NO_REQUEST;

    if (size > 16384)
        return 0;

    memset(&hc, 0, sizeof hc);
    hc.read_buf = (char *)malloc(size + 1);
    if (hc.read_buf == NULL)
        return 0;
    memcpy(hc.read_buf, data, size);
    hc.read_buf[size] = '\0';
    hc.checked_state = CHST_FIRSTWORD;

    /* Alternate input chunk lengths and preserve parser state across calls.
     * This catches bugs obscured by always supplying complete messages. */
    while (pos < size && result == GR_NO_REQUEST) {
        chunk = 1 + (size_t)(data[pos] % 23);
        if (chunk > size - pos)
            chunk = size - pos;
        pos += chunk;
        hc.read_idx = pos;
        result = httpd_got_request(&hc);
    }

    if (result != GR_GOT_REQUEST && result != GR_BAD_REQUEST &&
        result != GR_NO_REQUEST)
        abort();
    if (hc.checked_idx > hc.read_idx)
        abort();

    free(hc.read_buf);
    return 0;
}
