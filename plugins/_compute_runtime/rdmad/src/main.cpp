// bobi-rdmad: one long-lived process per RDMA interface replicating MXL flows between nodes
// (libmxl-fabrics), driven through a local control socket. Contract: ../PROTOCOL.md.
//
//   daemon : bobi-rdmad --iface-addr IP [--provider verbs|tcp] [--domain DIR] --socket PATH
//                       [--pace-ms 200] [--connect-timeout-ms 5000] [--progress hybrid|blocking|busy]
//                       [--target-progress M] [--spin-us 0] [--post-gap-us 90] [--cpu-dma-latency-us N]
//                       [--rt-priority N] [--bundle-margin-us 100] [--bundle-max-slack-us 0]
//                       [--pack-driver initiator|thread] [--log-level debug|info|warn|error]
//   client : bobi-rdmad --ctl PATH '<json request>'   (exit 0 ok, 1 not ok, 2 unreachable)
//            bobi-rdmad --ctl PATH -                  (request read from stdin: a target_info at a
//                                                      0.125 ms audio batch is over the 128 KB argument limit)
#include <atomic>
#include <cerrno>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <poll.h>
#include <string>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <thread>
#include <fcntl.h>
#include <unistd.h>
#include "engine.hpp"
#include "json.hpp"
#include "log.hpp"

namespace
{
    constexpr std::size_t kMaxRequest = 4 * 1024 * 1024;
    constexpr int kMaxClients = 64;

    void usage()
    {
        std::fprintf(stderr,
            "usage: bobi-rdmad --iface-addr IP --socket PATH [--provider verbs|tcp] [--domain DIR]\n"
            "                  [--pace-ms N] [--connect-timeout-ms N] [--progress hybrid|blocking|busy] [--spin-us N]\n"
            "                  [--post-gap-us N] [--target-progress M] [--cpu-dma-latency-us N] [--rt-priority N] [--bundle-margin-us N] [--bundle-max-slack-us N] [--pack-driver initiator|thread]\n"
            "                  [--log-level L]\n"
            "       bobi-rdmad --ctl PATH '<json request>' | -   (- = request on stdin)\n");
    }

    bool fillAddr(std::string const& path, sockaddr_un& sa)
    {
        std::memset(&sa, 0, sizeof sa);
        sa.sun_family = AF_UNIX;
        if (path.size() >= sizeof sa.sun_path) return false;
        std::memcpy(sa.sun_path, path.c_str(), path.size());
        return true;
    }

    bool sendAll(int fd, std::string const& s)
    {
        std::size_t off = 0;
        while (off < s.size())
        {
            auto n = ::send(fd, s.data() + off, s.size() - off, MSG_NOSIGNAL);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) return false;
            off += static_cast<std::size_t>(n);
        }
        return true;
    }

    // Reads up to the first newline (or EOF). Returns false on error/timeout/oversize.
    bool readLine(int fd, std::string& out, bool untilEof)
    {
        char buf[65536];
        for (;;)
        {
            auto n = ::recv(fd, buf, sizeof buf, 0);
            if (n < 0 && errno == EINTR) continue;
            if (n < 0) return false;
            if (n == 0) return !out.empty() || untilEof;
            out.append(buf, static_cast<std::size_t>(n));
            if (out.size() > kMaxRequest) return false;
            auto nl = out.find('\n');
            if (nl != std::string::npos && !untilEof)
            {
                out.resize(nl);
                return true;
            }
        }
    }

    int runClient(std::string const& path, std::string const& request)
    {
        sockaddr_un sa;
        if (!fillAddr(path, sa))
        {
            std::fprintf(stderr, "bobi-rdmad: socket path too long\n");
            return 2;
        }
        int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
        if (fd < 0 || ::connect(fd, reinterpret_cast<sockaddr*>(&sa), sizeof sa) != 0)
        {
            std::fprintf(stderr, "bobi-rdmad: daemon unreachable at %s: %s\n", path.c_str(), std::strerror(errno));
            if (fd >= 0) ::close(fd);
            return 2;
        }
        timeval tv{60, 0};
        ::setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
        std::string req = request;
        if (req == "-")
        {
            req.clear();
            char buf[65536];
            std::size_t n;
            while ((n = std::fread(buf, 1, sizeof buf, stdin)) > 0)
            {
                req.append(buf, n);
                if (req.size() > kMaxRequest)
                {
                    std::fprintf(stderr, "bobi-rdmad: request on stdin is over %zu bytes\n", kMaxRequest);
                    ::close(fd);
                    return 1;
                }
            }
            while (!req.empty() && (req.back() == '\n' || req.back() == '\r' || req.back() == ' ')) req.pop_back();
            if (req.find('\n') != std::string::npos)
            {
                std::fprintf(stderr, "bobi-rdmad: the request on stdin must be ONE line of JSON\n");
                ::close(fd);
                return 1;
            }
        }
        while (!req.empty() && (req.back() == '\n' || req.back() == '\r')) req.pop_back();
        if (!sendAll(fd, req + "\n"))
        {
            std::fprintf(stderr, "bobi-rdmad: send failed: %s\n", std::strerror(errno));
            ::close(fd);
            return 2;
        }
        std::string reply;
        bool ok = readLine(fd, reply, true);
        ::close(fd);
        while (!reply.empty() && (reply.back() == '\n' || reply.back() == '\r')) reply.pop_back();
        if (!ok || reply.empty())
        {
            std::fprintf(stderr, "bobi-rdmad: no reply from daemon\n");
            return 2;
        }
        std::printf("%s\n", reply.c_str());
        try
        {
            auto v = json::parse(reply);
            auto okv = v.get("ok");
            return (okv && okv->type == json::Value::Type::Bool && okv->b) ? 0 : 1;
        }
        catch (...)
        {
            return 1;
        }
    }

    void mkdirs(std::string const& dir)
    {
        for (std::size_t i = 1; i <= dir.size(); ++i)
            if (i == dir.size() || dir[i] == '/') ::mkdir(dir.substr(0, i).c_str(), 0755);
    }

    // Control server: one short-lived thread per connection (bounded), one request per connection.
    class Server
    {
    public:
        Server(rdmad::Engine& e, std::string path) : _eng(e), _path(std::move(path)) {}

        bool start(std::string& err)
        {
            auto slash = _path.rfind('/');
            if (slash != std::string::npos && slash > 0) mkdirs(_path.substr(0, slash));
            sockaddr_un sa;
            if (!fillAddr(_path, sa))
            {
                err = "socket path too long";
                return false;
            }
            ::unlink(_path.c_str());
            _fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
            if (_fd < 0 || ::bind(_fd, reinterpret_cast<sockaddr*>(&sa), sizeof sa) != 0 || ::listen(_fd, 64) != 0)
            {
                err = std::string("cannot listen on ") + _path + ": " + std::strerror(errno);
                return false;
            }
            ::chmod(_path.c_str(), 0660);
            _th = std::thread([this] { loop(); });
            return true;
        }

        void stop()
        {
            _stop = true;
            if (_th.joinable()) _th.join();
            if (_fd >= 0) ::close(_fd);
            ::unlink(_path.c_str());
            // Let in-flight request threads finish (they hold a reference to the engine).
            for (int i = 0; i < 100 && _clients > 0; ++i) std::this_thread::sleep_for(std::chrono::milliseconds(50));
        }

    private:
        void loop()
        {
            while (!_stop)
            {
                pollfd p{_fd, POLLIN, 0};
                if (::poll(&p, 1, 200) <= 0) continue;
                int c = ::accept4(_fd, nullptr, nullptr, SOCK_CLOEXEC);
                if (c < 0) continue;
                if (_clients >= kMaxClients)
                {
                    sendAll(c, json::Obj().add("ok", false).add("error", "busy").add("detail", "too many concurrent requests").str() + "\n");
                    ::close(c);
                    continue;
                }
                ++_clients;
                std::thread([this, c] { serve(c); }).detach();
            }
        }

        void serve(int c)
        {
            timeval tv{10, 0};
            ::setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
            std::string line;
            std::string reply;
            if (readLine(c, line, false)) reply = _eng.handle(line);
            else reply = json::Obj().add("ok", false).add("error", "bad_request").add("detail", "no request line").str();
            sendAll(c, reply + "\n");
            ::close(c);
            --_clients;
        }

        rdmad::Engine& _eng;
        std::string _path;
        int _fd = -1;
        std::thread _th;
        std::atomic<bool> _stop{false};
        std::atomic<int> _clients{0};
    };
}

int main(int argc, char** argv)
{
    rdmad::Options o;
    std::string ctlPath, ctlReq;
    for (int i = 1; i < argc; ++i)
    {
        std::string a = argv[i];
        auto next = [&]() -> std::string
        {
            if (i + 1 >= argc)
            {
                usage();
                std::exit(2);
            }
            return argv[++i];
        };
        if (a == "--ctl")
        {
            ctlPath = next();
            ctlReq = next();
        }
        else if (a == "--iface-addr") o.ifaceAddr = next();
        else if (a == "--provider") o.provider = next();
        else if (a == "--domain") o.domain = next();
        else if (a == "--socket") o.socket = next();
        else if (a == "--pace-ms") o.paceMs = std::atoi(next().c_str());
        else if (a == "--connect-timeout-ms") o.connectTimeoutMs = std::atoi(next().c_str());
        else if (a == "--progress")
        {
            auto v = next();
            if (v == "blocking") o.progress = rdmad::Progress::Blocking;
            else if (v == "busy") o.progress = rdmad::Progress::Busy;
            else if (v == "hybrid") o.progress = rdmad::Progress::Hybrid;
            else
            {
                usage();
                return 2;
            }
        }
        else if (a == "--post-gap-us") o.postGapUs = std::atoi(next().c_str());
        else if (a == "--cpu-dma-latency-us") o.cpuDmaLatencyUs = std::atoi(next().c_str());
        else if (a == "--target-progress")
        {
            auto v = next();
            if (v == "blocking") o.targetProgress = static_cast<int>(rdmad::Progress::Blocking);
            else if (v == "busy") o.targetProgress = static_cast<int>(rdmad::Progress::Busy);
            else if (v == "hybrid") o.targetProgress = static_cast<int>(rdmad::Progress::Hybrid);
            else
            {
                usage();
                return 2;
            }
        }
        else if (a == "--spin-us") o.spinUs = std::atoi(next().c_str());
        else if (a == "--rt-priority") o.rtPriority = std::atoi(next().c_str());
        else if (a == "--bundle-margin-us") o.bundleMarginUs = std::atoi(next().c_str());
        else if (a == "--bundle-max-slack-us") o.bundleMaxSlackUs = std::atoi(next().c_str());
        else if (a == "--pack-driver")
        {
            auto v = next();
            if (v != "initiator" && v != "thread")
            {
                usage();
                return 2;
            }
            o.packInInitiator = (v == "initiator");
        }
        else if (a == "--log-level") o.logLevel = next();
        else if (a == "--version")
        {
            std::printf("bobi-rdmad %s\n", BOBI_RDMAD_VERSION);
            return 0;
        }
        else
        {
            usage();
            return 2;
        }
    }
    if (!ctlPath.empty()) return runClient(ctlPath, ctlReq);

    if (o.ifaceAddr.empty() || o.socket.empty() || o.paceMs < 0 || o.connectTimeoutMs <= 0 || o.spinUs < 0 || o.spinUs > 10000 || o.postGapUs < 0 || o.postGapUs > 10000 || o.rtPriority < 0 ||
        o.rtPriority > 99 || o.bundleMarginUs < 0 || o.bundleMaxSlackUs < 0 || !logx::parseLevel(o.logLevel, logx::level()))
    {
        usage();
        return 2;
    }
    // Library logs: one notch quieter than ours unless the operator set MXL_LOG_LEVEL.
    if (!std::getenv("MXL_LOG_LEVEL")) ::setenv("MXL_LOG_LEVEL", logx::level() == logx::Debug ? "info" : "warn", 1);

    // Signals are taken synchronously by the main thread; every thread inherits the mask.
    sigset_t set;
    sigemptyset(&set);
    sigaddset(&set, SIGTERM);
    sigaddset(&set, SIGINT);
    pthread_sigmask(SIG_BLOCK, &set, nullptr);
    std::signal(SIGPIPE, SIG_IGN);

    // PM QoS (2026-11-29): a data thread that sleeps between 0.125 ms batches lets its CPU enter
    // C6 (exit latency 104-133 µs on r620-2 / dell-1): it then wakes after the next batch has
    // already landed, which the target cannot afford (RNR, see README). Held while the fd is open,
    // released by the kernel when the daemon exits. Needs --device /dev/cpu_dma_latency.
    int qosFd = -1;
    if (o.cpuDmaLatencyUs >= 0)
    {
        qosFd = ::open("/dev/cpu_dma_latency", O_WRONLY | O_CLOEXEC);
        std::int32_t v = o.cpuDmaLatencyUs;
        if (qosFd < 0 || ::write(qosFd, &v, sizeof v) != static_cast<ssize_t>(sizeof v))
            LOGW("cannot hold /dev/cpu_dma_latency at %d us (%s): CPUs may sleep deeper than a batch", o.cpuDmaLatencyUs, std::strerror(errno));
        else
            LOGI("PM QoS: cpu_dma_latency held at %d us", o.cpuDmaLatencyUs);
    }
    LOGI("bobi-rdmad %s starting: iface %s provider %s domain %s socket %s", BOBI_RDMAD_VERSION, o.ifaceAddr.c_str(), o.provider.c_str(),
        o.domain.c_str(), o.socket.c_str());
    rdmad::Engine eng(o);
    std::string err;
    if (!eng.start(err))
    {
        LOGE("startup failed: %s", err.c_str());
        eng.finish();
        return 1;
    }
    Server srv(eng, o.socket);
    if (!srv.start(err))
    {
        LOGE("startup failed: %s", err.c_str());
        eng.finish();
        return 1;
    }
    LOGI("ready");

    timespec ts{0, 200'000'000};
    while (!eng.shutdownRequested)
    {
        int s = sigtimedwait(&set, nullptr, &ts);
        if (s == SIGTERM || s == SIGINT)
        {
            LOGI("signal %d received", s);
            break;
        }
    }
    LOGI("shutting down: draining all links through the paced queue");
    eng.drain();
    srv.stop();
    eng.finish();
    LOGI("exit 0");
    return 0;
}
