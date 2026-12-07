// Bench PRODUCER in C (tools/bancs/rdma_audio_n), 2026-11-28. Replaces prod.py past ~16 flows:
// Python producers started skipping blocks at 32 flows on r620-2 and the bench measured itself.
// One process, N continuous audio flows (float32 per channel), one block of GRAIN samples per flow
// on the TAI grid. A producer late by more than one block jumps to the present slot and counts the
// skipped blocks. Sample value = channel index (rd.py checks the layout).
// usage: prodc GRAIN DURATION_S FLOWDEF.json...   (flowDefs written by banc.sh via bobimxl)
// build: gcc -O2 -march=x86-64-v2 -I inc -o prodc prodc.c -L inc -lmxl -Wl,-rpath,/usr/local/lib
#include <mxl/mxl.h>
#include <mxl/flow.h>
#include <mxl/time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static char* slurp(const char* path)
{
    FILE* f = fopen(path, "rb");
    if (!f) return NULL;
    fseek(f, 0, SEEK_END);
    long n = ftell(f);
    fseek(f, 0, SEEK_SET);
    char* s = malloc(n + 1);
    if (fread(s, 1, n, f) != (size_t)n) { fclose(f); free(s); return NULL; }
    s[n] = 0;
    fclose(f);
    return s;
}

int main(int argc, char** argv)
{
    if (argc < 4) { fprintf(stderr, "usage: prodc GRAIN DURATION_S FLOWDEF...\n"); return 2; }
    size_t grain = strtoul(argv[1], NULL, 10);
    double dur = atof(argv[2]);
    int n = argc - 3;
    mxlInstance inst = mxlCreateInstance("/dev/shm/mxl", "");
    if (!inst) { fprintf(stderr, "mxlCreateInstance failed\n"); return 1; }
    mxlFlowWriter* ws = calloc(n, sizeof *ws);
    size_t* chans = calloc(n, sizeof *chans);
    for (int i = 0; i < n; i++) {
        char* def = slurp(argv[3 + i]);
        if (!def) { fprintf(stderr, "cannot read %s\n", argv[3 + i]); return 1; }
        mxlFlowConfigInfo info;
        bool created = false;
        // MXL_SYNC_BATCH (same meaning as in bobimxl.py): RDMA sync batch hint in samples; unset =
        // SDK default, 10 ms of samples for audio (Instance.cpp, 2026-11-28).
        char opts[64]; const char* sb = getenv("MXL_SYNC_BATCH");
        if (sb && atoi(sb) > 0) snprintf(opts, sizeof opts, "{\"maxSyncBatchSizeHint\": %d}", atoi(sb));
        mxlStatus st = mxlCreateFlowWriter(inst, def, (sb && atoi(sb) > 0) ? opts : NULL, &ws[i], &info, &created);
        if (st != MXL_STATUS_OK) { fprintf(stderr, "mxlCreateFlowWriter(%s) -> %d\n", argv[3 + i], (int)st); return 1; }
        char* p = strstr(def, "\"channel_count\"");
        chans[i] = p ? strtoul(strchr(p, ':') + 1, NULL, 10) : 8;
        free(def);
    }
    mxlRational rate = {48000, 1};
    uint64_t idx = mxlGetCurrentIndex(&rate) / grain * grain;
    uint64_t t_end = mxlGetTime() + (uint64_t)(dur * 1e9);
    unsigned long written = 0, skipped = 0, errors = 0;
    while (mxlGetTime() < t_end) {
        uint64_t due = mxlIndexToTimestamp(&rate, idx + grain);
        uint64_t now = mxlGetTime();
        if (now < due) {
            mxlSleepUntil(due);
        } else if (now - due > (uint64_t)(grain * 1e9 / 48000)) {
            uint64_t cur = mxlGetCurrentIndex(&rate) / grain * grain - grain;
            if (cur > idx) skipped += (cur - idx) / grain;
            idx = cur;
        }
        for (int i = 0; i < n; i++) {
            mxlMutableWrappedMultiBufferSlice s;
            // C API index = ONE-PAST-THE-END: this writes samples [idx, idx + grain).
            if (mxlFlowWriterOpenSamples(ws[i], idx + grain, grain, &s) != MXL_STATUS_OK) { errors++; continue; }
            for (size_t c = 0; c < s.count && c < chans[i]; c++) {
                for (int fr = 0; fr < 2; fr++) {
                    float* dst = (float*)((char*)s.base.fragments[fr].pointer + c * s.stride);
                    size_t k = s.base.fragments[fr].size / sizeof(float);
                    for (size_t j = 0; j < k; j++) dst[j] = (float)c;
                }
            }
            if (mxlFlowWriterCommitSamples(ws[i]) != MXL_STATUS_OK) errors++;
        }
        idx += grain;
        written++;
    }
    printf("blocks %lu skipped %lu errors %lu flows %d\n", written, skipped, errors, n);
    for (int i = 0; i < n; i++) mxlReleaseFlowWriter(inst, ws[i]);
    mxlDestroyInstance(inst);
    return 0;
}
