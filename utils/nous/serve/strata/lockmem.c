// LD_PRELOAD for the Strata engine: lock every page as it is first touched. With vm.compact_unevictable_allowed=0
// Linux then never moves the expert weights the GPU reads, so the amdgpu driver has no reason to pause the GPU.
#define _GNU_SOURCE
#include <stdio.h>
#include <string.h>
#include <errno.h>
#include <sys/mman.h>
extern char *program_invocation_short_name;
__attribute__((constructor)) static void lock_all(void) {
    if (strcmp(program_invocation_short_name, "strata")) return;   // the engine only, not the Python server
    if (mlockall(MCL_CURRENT | MCL_FUTURE | MCL_ONFAULT)) fprintf(stderr, "lockmem: mlockall failed: %s\n", strerror(errno));
    else fprintf(stderr, "lockmem: memory locked\n");
}
