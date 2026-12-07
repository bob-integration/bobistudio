// Test helper for bobi-rdmad (tools/bancs/rdmad), 2026-11-28. Runs inside the bobi-compute image.
//
//   rdtool prod-video DEF.json DURATION_S          sliced video producer (TAI grid, progressive commit,
//                                                  maxSyncBatchSizeHint 2): every byte of grain i = i & 0xff
//   rdtool prod-audio GRAIN DURATION_S DEF.json... audio producer, N flows, batches of GRAIN samples:
//                                                  sample j of channel c = c*100000 + j%100000 (float32)
//   rdtool check FLOW_ID DURATION_S                reads a (replica) flow and verifies that content;
//                                                  prints one JSON line
//
// build: gcc -O2 -march=x86-64-v2 -I inc -o rdtool rdtool.c -L inc -lmxl -Wl,-rpath,/usr/local/lib
#include <mxl/flow.h>
#include <mxl/mxl.h>
#include <mxl/time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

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

static int prod_video(const char* defPath, double dur)
{
    mxlInstance inst = mxlCreateInstance(DOMAIN, "");
    char* def = slurp(defPath);
    if (!inst || !def) { fprintf(stderr, "init failed\n"); return 1; }
    mxlFlowWriter w;
    mxlFlowConfigInfo cfg;
    bool created;
    mxlStatus st = mxlCreateFlowWriter(inst, def, "{\"maxSyncBatchSizeHint\": 2}", &w, &cfg, &created);
    if (st != MXL_STATUS_OK) { fprintf(stderr, "mxlCreateFlowWriter -> %d\n", (int)st); return 1; }
    mxlRational rate = cfg.common.grainRate;
    uint64_t gi = mxlGetCurrentIndex(&rate);
    uint64_t tEnd = mxlGetTime() + (uint64_t)(dur * 1e9);
    unsigned long grains = 0, errors = 0;
    fprintf(stderr, "prod-video: sliceSize %u, batch %u\n", cfg.discrete.sliceSizes[0], cfg.common.maxSyncBatchSizeHint);
    while (mxlGetTime() < tEnd) {
        mxlSleepUntil(mxlIndexToTimestamp(&rate, gi));
        mxlGrainInfo info;
        uint8_t* p;
        if (mxlFlowWriterOpenGrain(w, gi, &info, &p) != MXL_STATUS_OK) { errors++; gi++; continue; }
        uint32_t ss = info.grainSize / info.totalSlices;
        uint64_t period = 1000000000ULL * rate.denominator / rate.numerator;
        // Spread the slices over ~half a frame, two by two, like a real sliced producer.
        for (uint16_t s = 0; s < info.totalSlices; s++) {
            memset(p + (size_t)s * ss, (int)(gi & 0xff), ss);
            if ((s & 1) == 1 || s + 1 == info.totalSlices) {
                info.validSlices = s + 1;
                info.flags = 0;
                if (s + 1 == info.totalSlices) {
                    if (mxlFlowWriterCommitGrain(w, &info) != MXL_STATUS_OK) errors++;
                } else {
                    if (mxlFlowWriterCommitGrain(w, &info) != MXL_STATUS_OK) errors++;
                    mxlFlowWriterOpenGrain(w, gi, &info, &p);
                    mxlSleepForNs(period / 2 / info.totalSlices * 2);
                }
            }
        }
        grains++;
        gi++;
        uint64_t cur = mxlGetCurrentIndex(&rate);
        if (cur > gi) gi = cur;
    }
    printf("{\"grains\": %lu, \"errors\": %lu}\n", grains, errors);
    mxlReleaseFlowWriter(inst, w);
    mxlDestroyInstance(inst);
    return 0;
}

static int prod_audio(size_t grain, double dur, int n, char** defs)
{
    mxlInstance inst = mxlCreateInstance(DOMAIN, "");
    if (!inst) return 1;
    mxlFlowWriter* ws = calloc(n, sizeof *ws);
    char opts[128];
    snprintf(opts, sizeof opts, "{\"maxCommitBatchSizeHint\": %zu, \"maxSyncBatchSizeHint\": %zu}", grain, grain);
    for (int i = 0; i < n; i++) {
        char* def = slurp(defs[i]);
        mxlFlowConfigInfo cfg;
        bool created;
        mxlStatus st = def ? mxlCreateFlowWriter(inst, def, opts, &ws[i], &cfg, &created) : MXL_ERR_INVALID_ARG;
        if (st != MXL_STATUS_OK) { fprintf(stderr, "mxlCreateFlowWriter(%s) -> %d\n", defs[i], (int)st); return 1; }
        free(def);
    }
    mxlRational rate = {48000, 1};
    uint64_t idx = mxlGetCurrentIndex(&rate) / grain * grain;
    uint64_t tEnd = mxlGetTime() + (uint64_t)(dur * 1e9);
    unsigned long blocks = 0, skipped = 0, errors = 0;
    while (mxlGetTime() < tEnd) {
        uint64_t due = mxlIndexToTimestamp(&rate, idx + grain);
        uint64_t now = mxlGetTime();
        if (now < due) mxlSleepUntil(due);
        else if (now - due > (uint64_t)(grain * 1e9 / 48000)) {
            uint64_t cur = mxlGetCurrentIndex(&rate) / grain * grain - grain;
            if (cur > idx) skipped += (cur - idx) / grain;
            idx = cur;
        }
        for (int i = 0; i < n; i++) {
            mxlMutableWrappedMultiBufferSlice s;
            if (mxlFlowWriterOpenSamples(ws[i], idx + grain, grain, &s) != MXL_STATUS_OK) { errors++; continue; }
            for (size_t c = 0; c < s.count; c++) {
                uint64_t j = idx;
                for (int fr = 0; fr < 2; fr++) {
                    float* dst = (float*)((char*)s.base.fragments[fr].pointer + c * s.stride);
                    size_t k = s.base.fragments[fr].size / sizeof(float);
                    for (size_t q = 0; q < k; q++, j++) dst[q] = (float)(c * 100000 + j % 100000);
                }
            }
            if (mxlFlowWriterCommitSamples(ws[i]) != MXL_STATUS_OK) errors++;
        }
        idx += grain;
        blocks++;
    }
    printf("{\"blocks\": %lu, \"skipped\": %lu, \"errors\": %lu, \"flows\": %d}\n", blocks, skipped, errors, n);
    for (int i = 0; i < n; i++) mxlReleaseFlowWriter(inst, ws[i]);
    mxlDestroyInstance(inst);
    return 0;
}

static int check(const char* flowId, double dur)
{
    mxlInstance inst = mxlCreateInstance(DOMAIN, "");
    mxlFlowReader r;
    uint64_t t0 = mxlGetTime();
    mxlStatus st = MXL_ERR_FLOW_NOT_FOUND;
    while (mxlGetTime() - t0 < 5000000000ULL && (st = mxlCreateFlowReader(inst, flowId, "", &r)) != MXL_STATUS_OK) mxlSleepForNs(50000000);
    if (st != MXL_STATUS_OK) { printf("{\"error\": \"no reader (%d)\"}\n", (int)st); return 1; }
    mxlFlowConfigInfo cfg;
    mxlFlowReaderGetConfigInfo(r, &cfg);
    mxlRational rate = cfg.common.grainRate;
    uint64_t tEnd = mxlGetTime() + (uint64_t)(dur * 1e9);
    unsigned long checked = 0, bad = 0, stalls = 0, misses = 0, events = 0;
    double dmax = 0, dsum = 0;
    uint64_t lastHead = MXL_UNDEFINED_INDEX, firstHead = MXL_UNDEFINED_INDEX, lastChange = mxlGetTime();
    int discrete = mxlIsDiscreteDataFormat((int)cfg.common.format);
    while (mxlGetTime() < tEnd) {
        mxlFlowRuntimeInfo rt;
        mxlFlowReaderGetRuntimeInfo(r, &rt);
        uint64_t now = mxlGetTime();
        if (rt.headIndex == lastHead || rt.headIndex == MXL_UNDEFINED_INDEX) {
            if (now - lastChange > 100000000ULL && lastHead != MXL_UNDEFINED_INDEX) { stalls++; lastChange = now; }
            mxlSleepForNs(discrete ? 2000000 : 500000);
            continue;
        }
        lastChange = now;
        if (firstHead == MXL_UNDEFINED_INDEX) firstHead = rt.headIndex;
        if (discrete) {
            // Check the previous grain (the head one may still be in flight slice by slice).
            uint64_t gi = rt.headIndex - 1;
            mxlGrainInfo info;
            uint8_t* p;
            if (mxlFlowReaderGetGrain(r, gi, 0, &info, &p) == MXL_STATUS_OK) {
                int ok = info.validSlices == info.totalSlices;
                for (uint32_t k = 0; ok && k < info.grainSize; k += 4093) ok = p[k] == (uint8_t)(gi & 0xff);
                if (ok) ok = p[info.grainSize - 1] == (uint8_t)(gi & 0xff);
                checked++;
                if (!ok) bad++;
                double d = (now - mxlIndexToTimestamp(&rate, gi)) / 1e6;
                dsum += d;
                events++;
                if (d > dmax) dmax = d;
            } else misses++;
        } else {
            uint64_t head = rt.headIndex;
            size_t n = (lastHead == MXL_UNDEFINED_INDEX || head - lastHead > 960) ? 960 : head - lastHead;
            mxlWrappedMultiBufferSlice s;
            if (mxlFlowReaderGetSamplesNonBlocking(r, head, n, &s) == MXL_STATUS_OK) {
                for (size_t c = 0; c < s.count; c++) {
                    uint64_t j = head - n;
                    for (int fr = 0; fr < 2; fr++) {
                        const float* src = (const float*)((const char*)s.base.fragments[fr].pointer + c * s.stride);
                        size_t k = s.base.fragments[fr].size / sizeof(float);
                        for (size_t q = 0; q < k; q++, j++) {
                            checked++;
                            if (src[q] != (float)(c * 100000 + j % 100000)) bad++;
                        }
                    }
                }
                double d = (now - mxlIndexToTimestamp(&rate, head)) / 1e6;
                dsum += d;
                events++;
                if (d > dmax) dmax = d;
            } else misses++;
        }
        lastHead = rt.headIndex;
    }
    double advance = (lastHead != MXL_UNDEFINED_INDEX && firstHead != MXL_UNDEFINED_INDEX) ? (double)(lastHead - firstHead) : 0;
    printf("{\"flow\": \"%s\", \"kind\": \"%s\", \"head_advance\": %.0f, \"rate_per_s\": %.1f, \"checked\": %lu, \"bad\": %lu, "
           "\"misses\": %lu, \"stalls_100ms\": %lu, \"delay_ms_mean\": %.2f, \"delay_ms_max\": %.2f}\n",
        flowId, discrete ? "video" : "audio", advance, advance / dur, checked, bad, misses, stalls,
        events ? dsum / events : 0.0, dmax);
    mxlReleaseFlowReader(inst, r);
    mxlDestroyInstance(inst);
    return bad ? 3 : 0;
}

int main(int argc, char** argv)
{
    if (argc >= 4 && !strcmp(argv[1], "prod-video")) return prod_video(argv[2], atof(argv[3]));
    if (argc >= 5 && !strcmp(argv[1], "prod-audio")) return prod_audio(strtoul(argv[2], NULL, 10), atof(argv[3]), argc - 4, argv + 4);
    if (argc >= 4 && !strcmp(argv[1], "check")) return check(argv[2], atof(argv[3]));
    fprintf(stderr, "usage: rdtool prod-video DEF DUR | prod-audio GRAIN DUR DEF... | check FLOW_ID DUR\n");
    return 2;
}
