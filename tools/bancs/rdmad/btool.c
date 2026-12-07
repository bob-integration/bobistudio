// Audio-bundle bench helper for bobi-rdmad (tools/bancs/rdmad), 2026-11-29. Runs in the bobi-compute image.
//
//   btool prod DURATION_S DEF.json:GRAIN:CODE ...
//       one process, N continuous float32 flows on the TAI grid; flow k is written in blocks of its
//       own GRAIN samples (flow options maxSyncBatchSizeHint = maxCommitBatchSizeHint = GRAIN).
//       Sample at ABSOLUTE index j of channel c = (CODE + c) * 100000 + j % 100000 (exact in float32).
//   btool check DURATION_S FLOW_ID:CODE ...
//       reads each flow from its head on, checks EVERY sample index in order: value as above (ok),
//       0.0 (silence) or anything else (bad); a jump of the head past the ring = lost. Records the
//       delay now_TAI - time(head) at each head change and the silence runs (first index, length).
//       Prints one JSON line per flow at the end.
//
// build: gcc -O2 -march=x86-64-v2 -I inc -o btool btool.c -L inc -lmxl -lm -Wl,-rpath,/usr/local/lib
#include <math.h>
#include <mxl/flow.h>
#include <mxl/mxl.h>
#include <mxl/time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <time.h>

#define DOMAIN "/dev/shm/mxl"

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

static float expect(int code, int c, uint64_t j) { return (float)((code + c) * 100000 + (int)(j % 100000)); }

static int prod(double dur, int n, char** specs)
{
    mxlInstance inst = mxlCreateInstance(DOMAIN, "");
    if (!inst) { fprintf(stderr, "mxlCreateInstance failed\n"); return 1; }
    mxlFlowWriter* ws = calloc(n, sizeof *ws);
    size_t* grain = calloc(n, sizeof *grain);
    int* code = calloc(n, sizeof *code);
    size_t* chans = calloc(n, sizeof *chans);
    size_t fine = 0;
    for (int i = 0; i < n; i++) {
        char path[512];
        if (sscanf(specs[i], "%511[^:]:%zu:%d", path, &grain[i], &code[i]) != 3) { fprintf(stderr, "bad spec %s\n", specs[i]); return 2; }
        char* def = slurp(path);
        if (!def) { fprintf(stderr, "cannot read %s\n", path); return 1; }
        char opts[128];
        snprintf(opts, sizeof opts, "{\"maxSyncBatchSizeHint\": %zu, \"maxCommitBatchSizeHint\": %zu}", grain[i], grain[i]);
        mxlFlowConfigInfo info;
        bool created = false;
        mxlStatus st = mxlCreateFlowWriter(inst, def, opts, &ws[i], &info, &created);
        if (st != MXL_STATUS_OK) { fprintf(stderr, "mxlCreateFlowWriter(%s) -> %d\n", path, (int)st); return 1; }
        chans[i] = info.continuous.channelCount;
        if (!fine || grain[i] < fine) fine = grain[i];
        free(def);
    }
    mxlRational rate = {48000, 1};
    uint64_t idx = mxlGetCurrentIndex(&rate) / 480 * 480; // multiple of every grain used (6, 48, 480)
    uint64_t t_end = mxlGetTime() + (uint64_t)(dur * 1e9);
    unsigned long ticks = 0, skipped = 0, errors = 0;
    while (mxlGetTime() < t_end) {
        uint64_t due = mxlIndexToTimestamp(&rate, idx + fine);
        uint64_t now = mxlGetTime();
        if (now < due) mxlSleepUntil(due);
        else if (now - due > 2000000ULL) { // more than 2 ms late: jump (counted)
            uint64_t cur = mxlGetCurrentIndex(&rate) / 480 * 480;
            if (cur > idx) {
                fprintf(stderr, "skip at=%llu from=%llu to=%llu late_us=%llu\n", (unsigned long long)now,
                        (unsigned long long)idx, (unsigned long long)cur, (unsigned long long)((now - due) / 1000));
                skipped += (cur - idx) / fine; idx = cur; continue;
            }
        }
        uint64_t end = idx + fine;
        for (int i = 0; i < n; i++) {
            if (end % grain[i]) continue;
            mxlMutableWrappedMultiBufferSlice s;
            if (mxlFlowWriterOpenSamples(ws[i], end, grain[i], &s) != MXL_STATUS_OK) { errors++; continue; }
            uint64_t j0 = end - grain[i];
            for (size_t c = 0; c < s.count && c < chans[i]; c++) {
                size_t k = 0;
                for (int fr = 0; fr < 2; fr++) {
                    float* dst = (float*)((char*)s.base.fragments[fr].pointer + c * s.stride);
                    size_t m = s.base.fragments[fr].size / sizeof(float);
                    for (size_t q = 0; q < m; q++, k++) dst[q] = expect(code[i], (int)c, j0 + k);
                }
            }
            if (mxlFlowWriterCommitSamples(ws[i]) != MXL_STATUS_OK) errors++;
        }
        idx = end;
        ticks++;
    }
    printf("{\"prod\": true, \"ticks\": %lu, \"skipped\": %lu, \"errors\": %lu, \"flows\": %d}\n", ticks, skipped, errors, n);
    for (int i = 0; i < n; i++) mxlReleaseFlowWriter(inst, ws[i]);
    mxlDestroyInstance(inst);
    return 0;
}

typedef struct {
    char id[64];
    int code;
    mxlFlowReader r;
    size_t chans, maxRead;
    uint64_t next, lastHead;
    unsigned long ok, zero, bad, lost, heads, runs;
    uint64_t firstBadIdx, runStart[16], runLen[16];
    int inRun;
    double* d;
    size_t nd, capd;
    float* tmp;
} Chk;

static int cmpd(const void* a, const void* b) { double x = *(const double*)a, y = *(const double*)b; return (x > y) - (x < y); }
static double pct(double* v, size_t n, double q) { if (!n) return -1; size_t k = (size_t)(q * (n - 1)); return v[k]; }

static int check(double dur, int n, char** specs)
{
    prctl(PR_SET_TIMERSLACK, 1UL, 0, 0, 0); // 20 µs polls must not become 70 µs
    mxlInstance inst = mxlCreateInstance(DOMAIN, "");
    if (!inst) return 1;
    Chk* cs = calloc(n, sizeof *cs);
    mxlRational rate = {48000, 1};
    for (int i = 0; i < n; i++) {
        Chk* c = &cs[i];
        if (sscanf(specs[i], "%63[^:]:%d", c->id, &c->code) != 2) return 2;
        uint64_t t0 = mxlGetTime();
        while (mxlCreateFlowReader(inst, c->id, "", &c->r) != MXL_STATUS_OK) {
            if (mxlGetTime() - t0 > 10000000000ULL) { fprintf(stderr, "flow %s absent\n", c->id); return 1; }
            mxlSleepForNs(50000000);
        }
        mxlFlowConfigInfo cfg;
        mxlFlowReaderGetConfigInfo(c->r, &cfg);
        c->chans = cfg.continuous.channelCount;
        mxlFlowReaderGetMaxReadLengthSamples(c->r, &c->maxRead);
        if (c->maxRead > 4800) c->maxRead = 4800;
        c->next = MXL_UNDEFINED_INDEX;
        c->firstBadIdx = MXL_UNDEFINED_INDEX;
        c->capd = 1 << 20;
        c->d = malloc(c->capd * sizeof(double));
        c->tmp = malloc(c->maxRead * sizeof(float));
    }
    uint64_t t_end = mxlGetTime() + (uint64_t)(dur * 1e9);
    while (mxlGetTime() < t_end) {
        for (int i = 0; i < n; i++) {
            Chk* c = &cs[i];
            mxlFlowRuntimeInfo rt;
            if (mxlFlowReaderGetRuntimeInfo(c->r, &rt) != MXL_STATUS_OK || rt.headIndex == MXL_UNDEFINED_INDEX) continue;
            uint64_t head = rt.headIndex;
            if (head == c->lastHead) continue;
            uint64_t now = mxlGetTime();
            if (c->next != MXL_UNDEFINED_INDEX && c->nd < c->capd) c->d[c->nd++] = ((double)now - (double)mxlIndexToTimestamp(&rate, head)) / 1e6;
            c->lastHead = head;
            c->heads++;
            if (c->next == MXL_UNDEFINED_INDEX) { c->next = head; continue; }
            if (head - c->next > c->maxRead * 4) { c->lost += head - c->next; c->next = head; continue; }
            while (c->next < head) {
                size_t cnt = head - c->next;
                if (cnt > c->maxRead) cnt = c->maxRead;
                mxlWrappedMultiBufferSlice s;
                mxlStatus st = mxlFlowReaderGetSamplesNonBlocking(c->r, c->next + cnt, cnt, &s);
                if (st != MXL_STATUS_OK) { c->lost += cnt; c->next += cnt; continue; }
                for (size_t k = 0; k < cnt; k++) {
                    uint64_t j = c->next + k;
                    int allZero = 1, allOk = 1;
                    for (size_t ch = 0; ch < c->chans; ch++) {
                        size_t f0 = s.base.fragments[0].size / sizeof(float);
                        const float* p = k < f0 ? (const float*)((const char*)s.base.fragments[0].pointer + ch * s.stride) + k
                                                : (const float*)((const char*)s.base.fragments[1].pointer + ch * s.stride) + (k - f0);
                        float v = *p;
                        if (v != 0.0f) allZero = 0;
                        if (v != expect(c->code, (int)ch, j)) allOk = 0;
                    }
                    if (allOk) { c->ok++; c->inRun = 0; }
                    else if (allZero) {
                        c->zero++;
                        if (!c->inRun) { if (c->runs < 16) { c->runStart[c->runs] = j; c->runLen[c->runs] = 0; } c->runs++; c->inRun = 1; }
                        if (c->runs <= 16) c->runLen[c->runs - 1]++;
                    } else { c->bad++; c->inRun = 0; if (c->firstBadIdx == MXL_UNDEFINED_INDEX) c->firstBadIdx = j; }
                }
                c->next += cnt;
            }
        }
        struct timespec ts = {0, 20000};
        nanosleep(&ts, NULL);
    }
    for (int i = 0; i < n; i++) {
        Chk* c = &cs[i];
        qsort(c->d, c->nd, sizeof(double), cmpd);
        printf("{\"flow\":\"%s\",\"code\":%d,\"ch\":%zu,\"ok\":%lu,\"zero\":%lu,\"bad\":%lu,\"lost\":%lu,\"first_bad\":%lld,"
               "\"delay_ms\":{\"p50\":%.3f,\"p99\":%.3f,\"p999\":%.3f,\"max\":%.3f,\"n\":%zu},\"silence_runs\":%lu,\"runs\":[",
            c->id, c->code, c->chans, c->ok, c->zero, c->bad, c->lost, c->firstBadIdx == MXL_UNDEFINED_INDEX ? -1LL : (long long)c->firstBadIdx,
            pct(c->d, c->nd, 0.5), pct(c->d, c->nd, 0.99), pct(c->d, c->nd, 0.999), c->nd ? c->d[c->nd - 1] : -1.0, c->nd, c->runs);
        for (unsigned long r = 0; r < c->runs && r < 16; r++) printf("%s[%llu,%llu]", r ? "," : "", (unsigned long long)c->runStart[r], (unsigned long long)c->runLen[r]);
        printf("]}\n");
    }
    return 0;
}

int main(int argc, char** argv)
{
    if (argc >= 4 && !strcmp(argv[1], "prod")) return prod(atof(argv[2]), argc - 3, argv + 3);
    if (argc >= 4 && !strcmp(argv[1], "check")) return check(atof(argv[2]), argc - 3, argv + 3);
    fprintf(stderr, "usage: btool prod DUR DEF:GRAIN:CODE... | check DUR FLOW_ID:CODE...\n");
    return 2;
}
