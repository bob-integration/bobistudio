// Bounded, line-oriented logging to stderr (docker logs). UTC wall time with milliseconds.
#pragma once

#include <cstdarg>
#include <cstdio>
#include <ctime>
#include <mutex>
#include <string>
#include <sys/time.h>

namespace logx
{
    enum Level { Debug = 0, Info = 1, Warn = 2, Error = 3 };

    inline Level& level()
    {
        static Level l = Info;
        return l;
    }

    inline bool parseLevel(std::string const& s, Level& out)
    {
        if (s == "debug") out = Debug;
        else if (s == "info") out = Info;
        else if (s == "warn" || s == "warning") out = Warn;
        else if (s == "error") out = Error;
        else return false;
        return true;
    }

    inline void write(Level l, char const* fmt, ...) __attribute__((format(printf, 2, 3)));

    inline void write(Level l, char const* fmt, ...)
    {
        if (l < level()) return;
        static std::mutex m;
        static char const* names[] = {"DEBUG", "INFO", "WARN", "ERROR"};
        char msg[2048];
        va_list ap;
        va_start(ap, fmt);
        std::vsnprintf(msg, sizeof msg, fmt, ap);
        va_end(ap);
        timeval tv;
        gettimeofday(&tv, nullptr);
        tm t;
        gmtime_r(&tv.tv_sec, &t);
        char ts[32];
        std::strftime(ts, sizeof ts, "%Y-%m-%dT%H:%M:%S", &t);
        std::lock_guard<std::mutex> lk(m);
        std::fprintf(stderr, "%s.%03ldZ %-5s %s\n", ts, static_cast<long>(tv.tv_usec / 1000), names[l], msg);
        std::fflush(stderr);
    }
}

#define LOGD(...) ::logx::write(::logx::Debug, __VA_ARGS__)
#define LOGI(...) ::logx::write(::logx::Info, __VA_ARGS__)
#define LOGW(...) ::logx::write(::logx::Warn, __VA_ARGS__)
#define LOGE(...) ::logx::write(::logx::Error, __VA_ARGS__)
