// bobi-rdmad engine: links, targets, initiators, the paced connection queue.
// Contract: ../PROTOCOL.md.
#pragma once

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <functional>
#include <future>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <vector>
#include <mxl/fabrics.h>
#include <mxl/flow.h>
#include <mxl/mxl.h>
#include "json.hpp"
#include "perf.hpp"

namespace rdmad
{
    using Clock = std::chrono::steady_clock;

    // How data threads wait (README « Progress modes », measured 2026-11-29):
    //  hybrid   : initiators wait on the source's futex (woken by the producer's commit) and settle
    //             completions lazily; ALL continuous targets of the daemon are polled by ONE shared
    //             thread that never sleeps (a sleeping receiver at 0.125 ms batches is refused
    //             batches: RNR). Discrete (video) flows behave as in blocking mode.
    //  blocking : futex / interrupt waits everywhere, one thread per target.
    //  busy     : non-blocking polling, one core per data thread.
    enum class Progress { Blocking, Busy, Hybrid };
    char const* toString(Progress p);

    struct Options
    {
        std::string ifaceAddr;
        std::string provider = "verbs";
        std::string domain = "/dev/shm/mxl";
        std::string socket;
        int paceMs = 200;
        int connectTimeoutMs = 5000;
        Progress progress = Progress::Hybrid;
        int postGapUs = 90;         // min gap between a transfer's completion and the next post (README « RNR »)
        int targetProgress = -1;    // -1: same as progress; else a Progress value for target threads
        int cpuDmaLatencyUs = -1;   // >= 0: hold /dev/cpu_dma_latency at that value (PM QoS)
        int spinUs = 0;             // hybrid initiator: spin window around the expected data (0 = futex wait only)
        int rtPriority = 0;         // > 0: SCHED_FIFO for data threads (needs CAP_SYS_NICE)
        int bundleMarginUs = 100;   // packer slack = largest source commit batch + this
        int bundleMaxSlackUs = 0;   // > 0 caps the packer slack (0 = no cap)
        bool packInInitiator = true; // the bundle's initiator thread runs the packer (else own thread)
        std::string logLevel = "info";
        bool busy() const { return progress == Progress::Busy; }
    };

    // Serializes every connection-state operation of the daemon and keeps at least `pace`
    // between the END of one and the START of the next. FIFO (ticket) so that a synchronous
    // setup from a control request cannot be starved by a long queue, nor jump more than one op.
    class Pacer
    {
    public:
        explicit Pacer(std::chrono::milliseconds pace) : _pace(pace) {}

        template<typename F>
        auto run(char const* op, std::string const& subject, F&& fn) -> decltype(fn())
        {
            Clock::time_point until{};
            {
                std::unique_lock<std::mutex> lk(_m);
                auto const ticket = _next++;
                _cv.wait(lk, [&] { return _serving == ticket; });
                if (_any) until = _lastEnd + _pace;
            }
            // From here on this caller owns the pacer until Release runs (serving == ticket).
            std::this_thread::sleep_until(until);
            struct Release
            {
                Pacer& p;
                ~Release()
                {
                    std::lock_guard<std::mutex> g(p._m);
                    p._lastEnd = Clock::now();
                    p._any = true;
                    ++p._serving;
                    p._cv.notify_all();
                }
            } rel{*this};
            logOp(op, subject);
            return fn();
        }

    private:
        void logOp(char const* op, std::string const& subject);

        std::mutex _m;
        std::condition_variable _cv;
        std::uint64_t _next = 0;
        std::uint64_t _serving = 0;
        bool _any = false;
        Clock::time_point _lastEnd{};
        std::chrono::milliseconds _pace;
    };

    // FIFO of operations run by ONE worker thread, plus delayed operations (retries).
    class OpQueue
    {
    public:
        using Op = std::function<void()>;
        void start();
        void stop();
        void push(Op op);
        void pushAfter(Clock::duration delay, Op op);
        void clearDelayed();
        std::size_t depth();
        void waitIdle();

    private:
        void worker();
        std::mutex _m;
        std::condition_variable _cv;
        std::deque<Op> _q;
        std::multimap<Clock::time_point, Op> _delayed;
        bool _stop = false;
        bool _running = false;
        std::thread _th;
    };

    enum class LinkState { Queued, Connecting, Connected, Error, Removing };
    enum class Role { Target, Initiator };
    char const* toString(LinkState s);

    class Engine;
    struct Initiator;
    struct Target;
    struct Packer;
    struct Unpacker;

    struct Link
    {
        int id = 0;
        Role role = Role::Target;
        std::string flowId;
        std::string signature;   // idempotence key
        // Guarded by Engine::_mu:
        LinkState state = LinkState::Queued;
        std::uint64_t sinceNs = 0;
        std::uint64_t errors = 0;
        std::string lastError;
        bool erased = false;
        // Initiator side
        std::shared_ptr<Initiator> ini;
        mxlFabricsTargetInfo targetInfo = nullptr;
        bool added = false;        // AddTarget succeeded and no RemoveTarget since
        bool probation = false;    // in a retry cycle: stays `error` until a healthy verdict
        bool retryPending = false; // a retry (remove/backoff/add) is scheduled
        int backoffS = 1;
        std::uint64_t accUnits = 0, accBytes = 0, markUnits = 0, markBytes = 0, frozenActivity = 0;
        // Target side
        std::shared_ptr<Target> tgt;
    };

    struct Target
    {
        Engine& eng;
        int linkId;
        mxlFlowWriter writer = nullptr;
        mxlFabricsTarget target = nullptr;
        mxlFabricsTargetInfo info = nullptr;
        std::string infoStr;
        mxlFlowConfigInfo cfg{};
        std::thread th;          // own receive thread (not used when polled by the shared Poller)
        std::mutex pollMu;       // held by the Poller while it polls this target
        std::atomic<bool> stop{false};
        std::atomic<std::uint64_t> units{0}, bytes{0}, lastActivityNs{0};
        std::atomic<int> tid{0};
        Histo rxDelay;      // local TAI at receive - TAI end time of the batch (one hop + producer lateness + clock offset)
        Histo interArrival; // continuous: time between two batches read

        explicit Target(Engine& e, int id) : eng(e), linkId(id) {}
        void run();
        bool pollOnce();
        void setUnpacker(std::shared_ptr<Unpacker> u);
        std::shared_ptr<Unpacker> unpacker();

    private:
        bool onSamples(std::uint64_t head, std::size_t count, Unpacker* up);
        void afterBatches(bool commitFailed);
        std::mutex _upMu;
        std::shared_ptr<Unpacker> _up;
        // Owned by the receiving thread (own thread or Poller).
        bool _healthy = false;
        int _backoffMs = 1000;
        std::uint64_t _retryAtNs = 0, _lastReadNs = 0;
    };

    // Shared receive poller: ONE thread polls every continuous target of the daemon (hybrid mode).
    class Poller
    {
    public:
        explicit Poller(Engine& e) : _eng(e) {}
        void add(std::shared_ptr<Target> t);
        void remove(Target* t);
        void stop();
        std::size_t size();
        std::atomic<int> tid{0};
        std::atomic<std::uint64_t> passes{0};

    private:
        void loop();
        Engine& _eng;
        std::mutex _mu;
        std::condition_variable _cv;
        std::vector<std::shared_ptr<Target>> _list;
        std::atomic<std::uint64_t> _ver{0};
        std::atomic<bool> _stop{false};
        std::thread _th;
    };

    struct Initiator
    {
        struct Cmd
        {
            bool add;
            mxlFabricsTargetInfo ti;
            std::shared_ptr<std::promise<int>> done; // 0 ok, 1 timeout, 2 API error
        };
        struct Wait
        {
            Clock::time_point deadline;
            std::shared_ptr<std::promise<int>> done;
        };

        Engine& eng;
        std::string flowId;
        mxlFlowReader reader = nullptr;
        mxlFabricsInitiator ini = nullptr;
        mxlFlowConfigInfo cfg{};
        std::thread th;
        std::atomic<bool> stop{false};
        std::atomic<std::uint64_t> units{0}, bytes{0}, lastActivityNs{0}, apiErrors{0};
        std::atomic<std::uint64_t> tooLate{0}, pendingAtPost{0};
        std::atomic<int> tid{0};
        Histo postLag;  // continuous: TAI time of the post - TAI end time of the batch
        Histo cplWait;  // time spent waiting for the previous transfer's completion before the next post
        Histo postInterval; // continuous: time between two posts
        EventRing slowEv;   // [head of the transfer, post TAI, completion seen TAI, previous post TAI] when > 1 ms
        Histo postCost; // continuous: CPU time of one post (TransferSamples + the liveness probe)
        int nLinks = 0;          // guarded by Engine::_mu
        bool destroying = false; // guarded by Engine::_mu

        Initiator(Engine& e, std::string id) : eng(e), flowId(std::move(id)) {}
        int command(bool add, mxlFabricsTargetInfo ti, int timeoutMs);
        void run();
        void setPacker(std::shared_ptr<Packer> p);
        std::shared_ptr<Packer> packer();

    private:
        // Everything below is owned by the initiator thread.
        void service();
        void progressUntil(Clock::time_point deadline);
        void afterTransfer(bool probe = true);
        void fulfil(int result);
        void detectorTick();
        void transferNotReady();
        mxlStatus progress(int timeoutMs);
        void runDiscrete();
        void runContinuous();
        bool completePrevious(std::uint64_t postNs);

        std::uint64_t _lastCplNs = 0;
        std::uint64_t _prevPostNs = 0, _lastHead = 0; // diagnostics // TAI time the previous transfer was seen complete
        std::mutex _pkMu;
        std::shared_ptr<Packer> _packer;
        std::mutex _cm;
        std::deque<Cmd> _cmds;
        std::vector<Wait> _waits;
        int _added = 0;
        Clock::time_point _winStart = Clock::now();
        std::uint64_t _winTransfers = 0, _winPending = 0;
        int _notReadyRun = 0;
    };

    class Engine
    {
    public:
        explicit Engine(Options o);
        bool start(std::string& err);
        std::string handle(std::string const& line);
        void drain();
        void finish();

        std::atomic<bool> shutdownRequested{false};
        Options const opt;

        // Called from worker threads.
        void onVerdict(Initiator* ini, bool healthy);
        void onTargetData(int linkId);
        void onTargetError(int linkId, std::string const& why);
        void onInitiatorError(Initiator* ini, std::string const& why);
        bool blocking() const { return _blocking; }
        Progress targetMode() const { return opt.targetProgress >= 0 ? static_cast<Progress>(opt.targetProgress) : opt.progress; }
        bool blockingCapable() const { return _caps.flags & MXL_FABRICS_IFACE_CAP_BLOCKING_OPERATIONS; }
        bool busyMode() const { return opt.busy(); }
        bool hybridMode() const { return opt.progress == Progress::Hybrid; }
        mxlInstance instance() const { return _inst; }

    private:
        friend struct Initiator;
        friend struct Target;

        std::string opPing();
        std::string opStatus(json::Value const& req);
        std::string opTargetAdd(json::Value const& req);
        std::string opTargetRemove(json::Value const& req);
        std::string opInitiatorAdd(json::Value const& req);
        std::string opInitiatorRemove(json::Value const& req);
        std::string opBundleAdd(json::Value const& req);
        std::string opBundleSlotSet(json::Value const& req);
        std::string opBundleSlotClear(json::Value const& req);
        std::string opBundleRemove(json::Value const& req);
        std::string opUnbundleAdd(json::Value const& req);
        std::string opUnbundleOutSet(json::Value const& req);
        std::string opUnbundleOutClear(json::Value const& req);
        std::string opUnbundleRemove(json::Value const& req);
        std::string opUnbundleOutMove(json::Value const& req);
        std::string bundlesJsonLocked();
        std::string perfJson(Link const& l);
        void maintainBundles();
        void stopBundles();

        void setState(Link& l, LinkState s, bool quiet = false);
        void failLink(std::shared_ptr<Link> const& l, std::string const& why);
        void scheduleAdd(std::shared_ptr<Link> const& l, Clock::duration delay);
        void addTargetOp(std::shared_ptr<Link> l);
        void removeInitiatorLinkOp(std::shared_ptr<Link> l, bool forRetry);
        void destroyInitiatorOp(std::shared_ptr<Initiator> ini);
        void removeTargetOp(std::shared_ptr<Link> l);
        std::string linkJson(Link const& l);
        void monitor();
        mxlFabricsInterfaceConfig ifaceConfig(char const* service) const;

        mxlInstance _inst = nullptr;
        mxlFabricsInstance _fab = nullptr;
        mxlFabricsProvider _provider = MXL_FABRICS_PROVIDER_VERBS;
        mxlFabricsInterfaceCaps _caps{};
        bool _blocking = true;
        Clock::time_point _t0 = Clock::now();

        std::mutex _mu;
        std::map<int, std::shared_ptr<Link>> _links;
        std::map<std::string, std::shared_ptr<Initiator>> _inits;
        std::set<int> _adding;
        std::set<std::string> _creatingFlows;
        bool _shuttingDown = false;
        std::map<int, std::shared_ptr<Packer>> _packers;     // bundle_id -> packer (source side)
        std::map<int, std::shared_ptr<Unpacker>> _unpackers; // bundle_id -> unpacker (destination side)
        std::vector<std::shared_ptr<Packer>> _deadPackers;   // removed, released by the monitor when unused
        std::vector<std::shared_ptr<Unpacker>> _deadUnpackers;
        std::mutex _bundleOpMu;                              // serializes bundle/unbundle control ops (taken before _mu)

        Pacer _pacer;
        OpQueue _queue;
        Poller _poller{*this};
        std::thread _monitor;
        std::atomic<bool> _monitorStop{false};
    };
}
