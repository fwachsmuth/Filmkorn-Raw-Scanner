#pragma once
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif
typedef void (*FKProgress)(void *, const char *, int, int, const char *);
typedef struct {
    int total, restoreCount, eligible, ready, unsupported, damaged, width, folders, targets, recursive,
        subfolders, noFrames, useFramesChild, pending, recovery, writable;
    int64_t bytes, available, needed, recoveryBytes;
    const char *error, *issues, *limit;
} FKResult;
void *fk_create(void);
void fk_free(void *);
void fk_cancel(void *);
void fk_reset(void *);
enum { FK_CHECK, FK_DESTINATION, FK_COPY, FK_CORRECT, FK_RESTORE };
FKResult fk_run(void *, int, int, const char *, const char *, FKProgress, void *);
#ifdef __cplusplus
}
#endif
