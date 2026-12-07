// bobi-rdmad: per-thread timing helpers (latency histograms, thread identity, scheduling knobs).
// Every histogram has ONE writer thread (relaxed atomics) and any number of readers (status).
#pragma once

#include <array>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <atomic>
#include <climits>
#include <cstdint>
#include <cstdio>
#include <ctime>
#include <string>
#include <sched.h>
#include <sys/prctl.h>
#include <sys/syscall.h>
#include <unistd.h>
#include "json.hpp"

namespace rdmad
{
    // Microsecond histogram: 1 µs buckets below 1024 µs, 16 µs buckets up to 17.4 ms, one overflow.
    class Histo
    {
    public:
        static constexpr std::size_t kFine = 1024, kCoarse = 1024, kN = kFine + kCoarse + 1;

        void add(std::int64_t ns)
        {
            if (ns < 0) ns = 0;
            auto us = static_cast<std::uint64_t>(ns / 1000);
            std::size_t b = us < kFine ? us : (us - kFine) / 16 < kCoarse ? kFine + (us - kFine) / 16 : kN - 1;
            _b[b].store(_b[b].load(std::memory_order_relaxed) + 1, std::memory_order_relaxed);
            if (static_cast<std::uint64_t>(ns) > _max.load(std::memory_order_relaxed)) _max.store(static_cast<std::uint64_t>(ns), std::memory_order_relaxed);
            _n.store(_n.load(std::memory_order_relaxed) + 1, std::memory_order_relaxed);
        }

        // Reset from another thread: a concurrent add() may survive or be lost, which is fine for stats.
        void reset()
        {
            for (auto& b : _b) b.store(0, std::memory_order_relaxed);
            _max.store(0, std::memory_order_relaxed);
            _n.store(0, std::memory_order_relaxed);
        }

        std::uint64_t count() const { return _n.load(std::memory_order_relaxed); }

        // {"n":..,"p50":..,"p99":..,"p999":..,"max":..} in µs (bucket lower bounds), or null when empty.
        std::string json() const
        {
            std::array<std::uint64_t, kN> c;
            std::uint64_t n = 0;
            for (std::size_t i = 0; i < kN; ++i) n += (c[i] = _b[i].load(std::memory_order_relaxed));
            if (n == 0) return "null";
            auto q = [&](double f)
            {
                auto want = static_cast<std::uint64_t>(f * static_cast<double>(n));
                if (want >= n) want = n - 1;
                std::uint64_t acc = 0;
                for (std::size_t i = 0; i < kN; ++i)
                {
                    acc += c[i];
                    if (acc > want) return i < kFine ? static_cast<double>(i) : static_cast<double>(kFine + (i - kFine) * 16);
                }
                return static_cast<double>(kFine + kCoarse * 16);
            };
            char buf[200];
            std::snprintf(buf, sizeof buf, "{\"n\":%llu,\"p1\":%.0f,\"p50\":%.0f,\"p99\":%.0f,\"p999\":%.0f,\"max\":%.1f}",
                static_cast<unsigned long long>(n), q(0.01), q(0.5), q(0.99), q(0.999), static_cast<double>(_max.load(std::memory_order_relaxed)) / 1000.0);
            return buf;
        }

    private:
        std::array<std::atomic<std::uint32_t>, kN> _b{};
        std::atomic<std::uint64_t> _max{0}, _n{0};
    };

    inline int currentTid() { return static_cast<int>(::syscall(SYS_gettid)); }

    // {"tid":..,"cpu":..,"run_ms":..,"wait_ms":..} from /proc/self/task/<tid>: which CPU the thread
    // last ran on, the time it ran and the time it was RUNNABLE BUT NOT RUNNING (schedstat). A high
    // wait_ms is CPU contention (another thread, possibly real-time, on the same CPU).
    inline std::string threadJson(int tid)
    {
        if (tid <= 0) return "null";
        unsigned long long run = 0, wait = 0;
        int cpu = -1;
        char path[64];
        std::snprintf(path, sizeof path, "/proc/self/task/%d/schedstat", tid);
        if (FILE* f = std::fopen(path, "r"))
        {
            if (std::fscanf(f, "%llu %llu", &run, &wait) != 2) run = wait = 0;
            std::fclose(f);
        }
        std::snprintf(path, sizeof path, "/proc/self/task/%d/stat", tid);
        if (FILE* f = std::fopen(path, "r"))
        {
            char buf[1024];
            auto n = std::fread(buf, 1, sizeof buf - 1, f);
            buf[n] = 0;
            std::fclose(f);
            // Field 39 (processor), counted after the ')' that closes the command name.
            if (char* p = std::strrchr(buf, ')'))
            {
                int field = 2;
                for (char* s = p + 1; *s; ++s)
                    if (*s == ' ' && ++field == 39)
                    {
                        cpu = std::atoi(s + 1);
                        break;
                    }
            }
        }
        char out[160];
        std::snprintf(out, sizeof out, "{\"tid\":%d,\"cpu\":%d,\"run_ms\":%.1f,\"wait_ms\":%.1f}", tid, cpu, run / 1e6, wait / 1e6);
        return out;
    }

    // Data-thread setup: 1 ns timer slack (a sleeping audio thread must wake on time; the default
    // 50 µs slack is a third of a 0.125 ms batch), and SCHED_FIFO when --rt-priority is given.
    inline void tuneDataThread(int rtPriority)
    {
        ::prctl(PR_SET_TIMERSLACK, 1UL, 0, 0, 0);
        if (rtPriority > 0)
        {
            sched_param sp{};
            sp.sched_priority = rtPriority;
            if (::sched_setscheduler(0, SCHED_FIFO, &sp) != 0)
            {
                static std::atomic<bool> warned{false};
                if (!warned.exchange(true)) std::fprintf(stderr, "WARN  SCHED_FIFO %d refused (needs CAP_SYS_NICE): data threads stay SCHED_OTHER\n", rtPriority);
            }
        }
    }

    // Absolute sleep on the TAI clock (the MXL time base, mxlGetTime()).
    inline void sleepUntilTai(std::uint64_t taiNs)
    {
        timespec ts{static_cast<time_t>(taiNs / 1'000'000'000ULL), static_cast<long>(taiNs % 1'000'000'000ULL)};
        while (::clock_nanosleep(CLOCK_TAI, TIMER_ABSTIME, &ts, nullptr) == EINTR) {}
    }

    inline void cpuRelax()
    {
#if defined(__x86_64__) || defined(__i386__)
        __builtin_ia32_pause();
#endif
    }
}

namespace rdmad
{
    // Minimum of a signal over the last 1..2 windows of N samples (cheap, single writer).
    class WindowMin
    {
    public:
        explicit WindowMin(int n = 4096) : _n(n) {}
        void add(std::int64_t v)
        {
            if (v < _cur) _cur = v;
            if (++_k >= _n)
            {
                _prev = _cur;
                _cur = kNone;
                _k = 0;
            }
        }
        bool known() const { return _prev != kNone || _cur != kNone; }
        std::int64_t get() const { return _prev < _cur ? _prev : _cur; }

    private:
        static constexpr std::int64_t kNone = INT64_MAX;
        int _n, _k = 0;
        std::int64_t _cur = kNone, _prev = kNone;
    };
}

namespace rdmad
{
    // Last few notable events (diagnostics, 2026-11-29): fixed ring of 4 u64 per event, one writer.
    class EventRing
    {
    public:
        void add(std::uint64_t a, std::uint64_t b, std::uint64_t c, std::uint64_t d)
        {
            auto i = _n.load(std::memory_order_relaxed);
            auto& e = _e[i % kN];
            e[0] = a; e[1] = b; e[2] = c; e[3] = d;
            _n.store(i + 1, std::memory_order_release);
        }
        std::string json() const
        {
            auto n = _n.load(std::memory_order_acquire);
            std::string out = "[";
            for (std::uint64_t i = n > kN ? n - kN : 0; i < n; ++i)
            {
                auto const& e = _e[i % kN];
                char b[128];
                std::snprintf(b, sizeof b, "%s[%llu,%llu,%llu,%llu]", out.size() > 1 ? "," : "", (unsigned long long)e[0], (unsigned long long)e[1],
                    (unsigned long long)e[2], (unsigned long long)e[3]);
                out += b;
            }
            return out + "]";
        }

    private:
        static constexpr std::uint64_t kN = 12;
        std::array<std::array<std::uint64_t, 4>, kN> _e{};
        std::atomic<std::uint64_t> _n{0};
    };
}
