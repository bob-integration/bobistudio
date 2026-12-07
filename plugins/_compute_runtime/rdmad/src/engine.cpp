// bobi-rdmad engine. See ../PROTOCOL.md for the contract and ../README.md for the design notes.
#include "engine.hpp"
#include <algorithm>
#include <cstdlib>
#include <cstring>
#include <sched.h>
#include <mxl/time.h>
#include "bundle.hpp"
#include "log.hpp"

namespace rdmad
{
    namespace
    {
        constexpr auto kVerdictWindow = std::chrono::seconds(2);
        constexpr std::uint64_t kVerdictMinTransfers = 5;
        constexpr int kMaxBackoffS = 30;
        // Every transfer waits for its completion (progress returns OK) before the next one, as
        // mxl-fabrics-demo does. Measured 2026-11-28 on dell-1 (mlx4): posting the next audio batch
        // after a 1 ms progress budget instead fills the send queue (EAGAIN) and corrupts the
        // replica (33584 bad samples in 3 s). The bound only matters for a target stuck connecting.
        constexpr auto kTransferBound = std::chrono::milliseconds(500);

        std::uint64_t nowNs() { return mxlGetTime(); }

        std::string err(char const* code, std::string const& detail)
        {
            return json::Obj().add("ok", false).add("error", code).add("detail", detail).str();
        }

        std::string str(json::Value const& req, char const* key)
        {
            auto v = req.get(key);
            return (v && v->isString()) ? v->str : std::string{};
        }

        bool intField(json::Value const& req, char const* key, long& out)
        {
            auto v = req.get(key);
            if (!v || !v->isNumber() || v->num != static_cast<double>(static_cast<long>(v->num))) return false;
            out = static_cast<long>(v->num);
            return true;
        }

        // Optional JSON object option: absent/null -> "", object -> canonical text, else invalid.
        bool optObject(json::Value const& req, char const* key, std::string& out)
        {
            auto v = req.get(key);
            if (!v || v->isNull()) { out.clear(); return true; }
            if (!v->isObject()) return false;
            out = json::dump(*v);
            return true;
        }

        std::string lower(std::string s)
        {
            std::transform(s.begin(), s.end(), s.begin(), [](unsigned char c) { return std::tolower(c); });
            return s;
        }

        std::string targetInfoString(mxlFabricsTargetInfo ti)
        {
            std::size_t n = 0;
            if (mxlFabricsTargetInfoToString(ti, nullptr, &n) != MXL_STATUS_OK || n == 0) return {};
            std::string s(n, '\0');
            if (mxlFabricsTargetInfoToString(ti, s.data(), &n) != MXL_STATUS_OK) return {};
            while (!s.empty() && s.back() == '\0') s.pop_back();
            return s;
        }

        bool sleepInterruptible(std::atomic<bool> const& stop, std::chrono::milliseconds d)
        {
            auto end = Clock::now() + d;
            while (!stop && Clock::now() < end) std::this_thread::sleep_for(std::chrono::milliseconds(50));
            return !stop;
        }
    }

    char const* toString(Progress p)
    {
        switch (p)
        {
            case Progress::Blocking: return "blocking";
            case Progress::Busy:     return "busy";
            case Progress::Hybrid:   return "hybrid";
        }
        return "unknown";
    }

    char const* toString(LinkState s)
    {
        switch (s)
        {
            case LinkState::Queued:     return "queued";
            case LinkState::Connecting: return "connecting";
            case LinkState::Connected:  return "connected";
            case LinkState::Error:      return "error";
            case LinkState::Removing:   return "removing";
        }
        return "unknown";
    }

    // ───────────────────────────── Pacer / OpQueue ─────────────────────────────

    void Pacer::logOp(char const* op, std::string const& subject)
    {
        auto ms = std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now().time_since_epoch()).count();
        LOGI("conn-op %s %s mono_ms=%lld", op, subject.c_str(), static_cast<long long>(ms));
    }

    void OpQueue::start() { _th = std::thread([this] { worker(); }); }

    void OpQueue::stop()
    {
        {
            std::lock_guard<std::mutex> g(_m);
            _stop = true;
        }
        _cv.notify_all();
        if (_th.joinable()) _th.join();
    }

    void OpQueue::push(Op op)
    {
        {
            std::lock_guard<std::mutex> g(_m);
            _q.push_back(std::move(op));
        }
        _cv.notify_all();
    }

    void OpQueue::pushAfter(Clock::duration delay, Op op)
    {
        {
            std::lock_guard<std::mutex> g(_m);
            _delayed.emplace(Clock::now() + delay, std::move(op));
        }
        _cv.notify_all();
    }

    void OpQueue::clearDelayed()
    {
        std::lock_guard<std::mutex> g(_m);
        _delayed.clear();
    }

    std::size_t OpQueue::depth()
    {
        std::lock_guard<std::mutex> g(_m);
        return _q.size() + _delayed.size() + (_running ? 1 : 0);
    }

    void OpQueue::waitIdle()
    {
        std::unique_lock<std::mutex> lk(_m);
        _cv.wait(lk, [&] { return _q.empty() && !_running; });
    }

    void OpQueue::worker()
    {
        std::unique_lock<std::mutex> lk(_m);
        for (;;)
        {
            auto const now = Clock::now();
            while (!_delayed.empty() && _delayed.begin()->first <= now)
            {
                _q.push_back(std::move(_delayed.begin()->second));
                _delayed.erase(_delayed.begin());
            }
            if (_stop) return;
            if (_q.empty())
            {
                if (_delayed.empty()) _cv.wait(lk);
                else _cv.wait_until(lk, _delayed.begin()->first);
                continue;
            }
            auto op = std::move(_q.front());
            _q.pop_front();
            _running = true;
            lk.unlock();
            try
            {
                op();
            }
            catch (std::exception const& e)
            {
                LOGE("queued operation threw: %s", e.what());
            }
            lk.lock();
            _running = false;
            _cv.notify_all();
        }
    }

    // ───────────────────────────── Target ─────────────────────────────

    void Target::setUnpacker(std::shared_ptr<Unpacker> u)
    {
        std::lock_guard<std::mutex> g(_upMu);
        _up = std::move(u);
    }

    std::shared_ptr<Unpacker> Target::unpacker()
    {
        std::lock_guard<std::mutex> g(_upMu);
        return _up;
    }

    // One received batch of a continuous flow: open + commit (the payload is already in place,
    // written by the remote initiator), then the audio-bundle split if this flow is a bundle.
    bool Target::onSamples(std::uint64_t head, std::size_t count, Unpacker* up)
    {
        auto const now = nowNs();
        rxDelay.add(static_cast<std::int64_t>(now) - static_cast<std::int64_t>(mxlIndexToTimestamp(&cfg.common.grainRate, head)));
        if (_lastReadNs) interArrival.add(static_cast<std::int64_t>(now - _lastReadNs));
        _lastReadNs = now;
        mxlMutableWrappedMultiBufferSlice slice;
        if (mxlFlowWriterOpenSamples(writer, head, count, &slice) != MXL_STATUS_OK) return false;
        if (mxlFlowWriterCommitSamples(writer) != MXL_STATUS_OK) return false;
        ++units;
        bytes += (slice.base.fragments[0].size + slice.base.fragments[1].size) * slice.count;
        if (up) up->onBatch(head, count, slice);
        return true;
    }

    void Target::afterBatches(bool commitFailed)
    {
        lastActivityNs = nowNs();
        if (commitFailed)
        {
            _healthy = false;
            eng.onTargetError(linkId, "open/commit on the replica flow failed");
        }
        else if (!_healthy)
        {
            // Engine lock only on a state change, not once per 0.125 ms batch.
            _healthy = true;
            _backoffMs = 1000;
            eng.onTargetData(linkId);
        }
    }

    // Shared poller (hybrid mode, continuous flows): one non-blocking pass. Returns true if a
    // batch was read. Never sleeps: a failing target is retried after its backoff.
    bool Target::pollOnce()
    {
        if (stop) return false;
        if (_retryAtNs && nowNs() < _retryAtNs) return false;
        auto up = unpacker();
        std::uint64_t head = 0;
        std::size_t count = 0;
        bool any = false, commitFailed = false;
        auto st = mxlFabricsTargetReadSamplesNonBlocking(target, &head, &count);
        while (st == MXL_STATUS_OK)
        {
            any = true;
            if (!onSamples(head, count, up.get())) commitFailed = true;
            st = mxlFabricsTargetReadSamplesNonBlocking(target, &head, &count);
        }
        if (any) afterBatches(commitFailed);
        if (st == MXL_STATUS_OK || st == MXL_ERR_NOT_READY || st == MXL_ERR_TIMEOUT || st == MXL_ERR_INTERRUPTED)
        {
            _retryAtNs = 0;
            return any;
        }
        _healthy = false;
        eng.onTargetError(linkId, "target read failed with status " + std::to_string(static_cast<int>(st)));
        _retryAtNs = nowNs() + static_cast<std::uint64_t>(_backoffMs) * 1'000'000ULL;
        _backoffMs = std::min(_backoffMs * 2, kMaxBackoffS * 1000);
        return any;
    }

    // Own receive thread: discrete flows, and continuous flows in blocking or busy mode.
    void Target::run()
    {
        tuneDataThread(eng.opt.rtPriority);
        tid = currentTid();
        bool const discrete = mxlIsDiscreteDataFormat(static_cast<int>(cfg.common.format));
        bool const busy = eng.targetMode() == Progress::Busy;
        bool const blocking = !busy && eng.blockingCapable();
        std::uint64_t lastGrain = MXL_UNDEFINED_INDEX;
        std::uint16_t lastValid = 0;
        std::uint64_t slicesBytes = 0;
        for (int p = 0; p < MXL_MAX_PLANES_PER_GRAIN; ++p) slicesBytes += cfg.discrete.sliceSizes[p];

        // One received completion: open + commit, as mxl-fabrics-demo does.
        auto handleGrain = [&](std::uint64_t gi) -> bool
        {
            mxlGrainInfo info;
            std::uint8_t* payload = nullptr;
            if (mxlFlowWriterOpenGrain(writer, gi, &info, &payload) != MXL_STATUS_OK) return false;
            if (mxlFlowWriterCommitGrain(writer, &info) != MXL_STATUS_OK) return false;
            std::uint16_t prev = (gi == lastGrain) ? lastValid : 0;
            if (info.validSlices > prev) bytes += static_cast<std::uint64_t>(info.validSlices - prev) * slicesBytes;
            bool complete = (info.flags & MXL_GRAIN_FLAG_INVALID) || info.validSlices >= info.totalSlices;
            if (complete && !(gi == lastGrain && lastValid >= info.totalSlices)) ++units;
            lastGrain = gi;
            lastValid = info.validSlices;
            return true;
        };

        while (!stop)
        {
            mxlStatus st;
            bool any = false, commitFailed = false;
            if (discrete)
            {
                std::uint64_t gi = 0;
                st = blocking ? mxlFabricsTargetReadGrain(target, 200, &gi) : mxlFabricsTargetReadGrainNonBlocking(target, &gi);
                // Two-phase drain (docs/Fabrics.md §11): empty the CQ first, our per-grain work is tiny.
                while (st == MXL_STATUS_OK && !stop)
                {
                    any = true;
                    if (!handleGrain(gi)) commitFailed = true;
                    st = mxlFabricsTargetReadGrainNonBlocking(target, &gi);
                }
            }
            else
            {
                auto up = unpacker();
                std::uint64_t head = 0;
                std::size_t count = 0;
                st = blocking ? mxlFabricsTargetReadSamples(target, 200, &head, &count) : mxlFabricsTargetReadSamplesNonBlocking(target, &head, &count);
                while (st == MXL_STATUS_OK && !stop)
                {
                    any = true;
                    if (!onSamples(head, count, up.get())) commitFailed = true;
                    st = mxlFabricsTargetReadSamplesNonBlocking(target, &head, &count);
                }
            }
            if (any) afterBatches(commitFailed);
            if (st == MXL_ERR_NOT_READY || st == MXL_ERR_TIMEOUT || st == MXL_ERR_INTERRUPTED)
            {
                if (!blocking)
                {
                    if (busy) sched_yield();
                    else std::this_thread::sleep_for(std::chrono::microseconds(500));
                }
                continue;
            }
            if (st != MXL_STATUS_OK)
            {
                // Persistent target error (e.g. invalid state): report once, retry reading with backoff.
                _healthy = false;
                eng.onTargetError(linkId, "target read failed with status " + std::to_string(static_cast<int>(st)));
                sleepInterruptible(stop, std::chrono::milliseconds(_backoffMs));
                _backoffMs = std::min(_backoffMs * 2, kMaxBackoffS * 1000);
            }
        }
    }

    // ───────────────────────────── Poller ─────────────────────────────

    void Poller::add(std::shared_ptr<Target> t)
    {
        std::lock_guard<std::mutex> g(_mu);
        if (!_th.joinable()) _th = std::thread([this] { loop(); });
        _list.push_back(std::move(t));
        ++_ver;
        _cv.notify_all();
    }

    void Poller::remove(Target* t)
    {
        t->stop = true;
        {
            std::lock_guard<std::mutex> g(_mu);
            _list.erase(std::remove_if(_list.begin(), _list.end(), [&](auto const& x) { return x.get() == t; }), _list.end());
            ++_ver;
        }
        // Wait for a pass that may be inside this target; later passes see `stop`.
        std::lock_guard<std::mutex> g(t->pollMu);
    }

    void Poller::stop()
    {
        {
            std::lock_guard<std::mutex> g(_mu);
            _stop = true;
            _cv.notify_all();
        }
        if (_th.joinable()) _th.join();
    }

    std::size_t Poller::size()
    {
        std::lock_guard<std::mutex> g(_mu);
        return _list.size();
    }

    // ONE thread polls every continuous target of the daemon without sleeping (README « Progress
    // modes »: a target thread that sleeps between 0.125 ms batches lets batches land before it
    // re-posts its single receive buffer: RNR, milliseconds lost, measured 2026-11-29). With only
    // slow flows (batch period >= 500 µs) it sleeps 50 µs between idle passes instead.
    void Poller::loop()
    {
        tuneDataThread(_eng.opt.rtPriority);
        tid = currentTid();
        std::vector<std::shared_ptr<Target>> local;
        std::uint64_t seen = ~0ULL;
        std::int64_t minPeriod = 0;
        for (;;)
        {
            if (_ver.load(std::memory_order_acquire) != seen)
            {
                std::unique_lock<std::mutex> lk(_mu);
                _cv.wait(lk, [&] { return _stop || !_list.empty(); });
                if (_stop) return;
                local = _list;
                seen = _ver.load();
                minPeriod = INT64_MAX;
                for (auto const& t : local)
                {
                    t->tid = tid.load();
                    auto const& c = t->cfg.common;
                    if (c.grainRate.numerator)
                        minPeriod = std::min<std::int64_t>(minPeriod, static_cast<std::int64_t>(std::max<std::uint32_t>(1, c.maxSyncBatchSizeHint)) * 1'000'000'000LL *
                                                                          c.grainRate.denominator / c.grainRate.numerator);
                }
            }
            else if (_stop.load(std::memory_order_relaxed))
                return;
            bool any = false;
            for (auto const& t : local)
            {
                std::lock_guard<std::mutex> g(t->pollMu);
                any |= t->pollOnce();
            }
            ++passes;
            if (any) continue;
            if (minPeriod >= 500'000) std::this_thread::sleep_for(std::chrono::microseconds(50));
            else cpuRelax();
        }
    }

    // ───────────────────────────── Initiator ─────────────────────────────

    int Initiator::command(bool add, mxlFabricsTargetInfo ti, int timeoutMs)
    {
        auto p = std::make_shared<std::promise<int>>();
        auto f = p->get_future();
        {
            std::lock_guard<std::mutex> g(_cm);
            _cmds.push_back(Cmd{add, ti, p});
        }
        // The thread enforces the connect timeout itself; the margin covers one blocked read.
        if (f.wait_for(std::chrono::milliseconds(timeoutMs + 1500)) != std::future_status::ready) return 1;
        return f.get();
    }

    void Initiator::fulfil(int result)
    {
        for (auto& w : _waits) w.done->set_value(result);
        _waits.clear();
        // A settled connection phase opens a fresh verdict window.
        _winStart = Clock::now();
        _winTransfers = _winPending = 0;
    }

    mxlStatus Initiator::progress(int timeoutMs)
    {
        if (eng.blocking() && timeoutMs > 0)
            return mxlFabricsInitiatorMakeProgressBlocking(ini, static_cast<std::uint16_t>(std::min(timeoutMs, 60000)));
        return mxlFabricsInitiatorMakeProgressNonBlocking(ini);
    }

    // Commands (AddTarget / RemoveTarget) run HERE, on the thread that owns the initiator, so the
    // initiator object is only ever touched by one thread. The paced queue waits for their result.
    void Initiator::service()
    {
        std::deque<Cmd> cmds;
        {
            std::lock_guard<std::mutex> g(_cm);
            cmds.swap(_cmds);
        }
        for (auto& c : cmds)
        {
            mxlStatus st = c.add ? mxlFabricsInitiatorAddTarget(ini, c.ti) : mxlFabricsInitiatorRemoveTarget(ini, c.ti);
            if (st != MXL_STATUS_OK)
            {
                // RemoveTarget of a target the library already evicted is not an error for us.
                c.done->set_value(c.add ? 2 : 0);
                continue;
            }
            _added += c.add ? 1 : -1;
            _waits.push_back(Wait{Clock::now() + std::chrono::milliseconds(eng.opt.connectTimeoutMs), c.done});
        }
        if (_waits.empty()) return;
        auto st = mxlFabricsInitiatorMakeProgressNonBlocking(ini);
        if (st == MXL_STATUS_OK)
        {
            fulfil(0);
            return;
        }
        auto const now = Clock::now();
        for (auto it = _waits.begin(); it != _waits.end();)
        {
            if (now >= it->deadline)
            {
                it->done->set_value(1);
                it = _waits.erase(it);
            }
            else
                ++it;
        }
    }

    void Initiator::progressUntil(Clock::time_point deadline)
    {
        for (;;)
        {
            auto remaining = std::chrono::duration_cast<std::chrono::milliseconds>(deadline - Clock::now()).count();
            auto st = progress(static_cast<int>(std::max<long long>(remaining, 0)));
            if (st == MXL_STATUS_OK)
            {
                if (!_waits.empty()) fulfil(0);
                return;
            }
            if (st != MXL_ERR_NOT_READY && st != MXL_ERR_INTERRUPTED)
            {
                ++apiErrors;
                eng.onInitiatorError(this, "make progress failed with status " + std::to_string(static_cast<int>(st)));
                return;
            }
            if (Clock::now() >= deadline) return;
            if (!eng.blocking())
            {
                if (eng.busyMode()) sched_yield();
                else std::this_thread::sleep_for(std::chrono::microseconds(50));
            }
        }
    }

    // Liveness probe. The public API exposes no per-target state, but one thing is observable:
    // right after a transfer is queued, a connected target ALWAYS has writes in flight (the
    // completion needs the remote acknowledgement, FI_DELIVERY_COMPLETE), so an immediate
    // non-blocking progress returns NOT_READY. When every target is disconnected or idle the
    // transfer is a no-op and progress returns OK at once. Counting both over a window gives a
    // verdict for the initiator as a whole (exact when the initiator serves one link).
    void Initiator::afterTransfer(bool probe)
    {
        lastActivityNs = nowNs();
        if (!probe)
        {
            detectorTick();
            return;
        }
        auto st = mxlFabricsInitiatorMakeProgressNonBlocking(ini);
        if (_added > 0 && _waits.empty())
        {
            ++_winTransfers;
            if (st == MXL_ERR_NOT_READY) ++_winPending;
        }
        detectorTick();
    }

    // The send queue is full (the library logs every such attempt): let completions drain, retry
    // at most every 10 ms, and after ~20 consecutive refusals declare the initiator's targets dead,
    // which removes them (paced) and stops the attempts.
    void Initiator::transferNotReady()
    {
        progressUntil(Clock::now() + kTransferBound);
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
        if (++_notReadyRun == 20)
        {
            eng.onVerdict(this, false);
            _notReadyRun = 0;
        }
    }

    void Initiator::detectorTick()
    {
        if (_added <= 0 || !_waits.empty())
        {
            _winStart = Clock::now();
            _winTransfers = _winPending = 0;
            return;
        }
        if (Clock::now() - _winStart < kVerdictWindow) return;
        if (_winTransfers >= kVerdictMinTransfers) eng.onVerdict(this, _winPending > 0);
        _winStart = Clock::now();
        _winTransfers = _winPending = 0;
    }

    void Initiator::run()
    {
        if (mxlIsDiscreteDataFormat(static_cast<int>(cfg.common.format)))
        {
            tuneDataThread(eng.opt.rtPriority);
            tid = currentTid();
            runDiscrete();
        }
        else
            runContinuous();
        // Release callers still waiting on a command.
        fulfil(1);
        std::lock_guard<std::mutex> g(_cm);
        for (auto& c : _cmds) c.done->set_value(2);
        _cmds.clear();
    }

    // Reference: tools/mxl-fabrics-demo/demo.cpp AppInitator::runDiscrete, with the slice-reset
    // patch (cursor restarts on every grain change). The wait for completion after each transfer is
    // bounded by kTransferBound instead of the demo's 2 s.
    void Initiator::runDiscrete()
    {
        auto const rate = cfg.common.grainRate;
        std::uint16_t const batch = static_cast<std::uint16_t>(std::max<std::uint32_t>(1, cfg.common.maxSyncBatchSizeHint));
        std::uint64_t sliceBytes = 0;
        for (int p = 0; p < MXL_MAX_PLANES_PER_GRAIN; ++p) sliceBytes += cfg.discrete.sliceSizes[p];

        std::uint64_t gi = mxlGetCurrentIndex(&rate);
        std::uint16_t start = 0, end = batch;
        while (!stop)
        {
            service();
            mxlGrainInfo info;
            std::uint8_t* payload = nullptr;
            mxlStatus st;
            if (eng.busyMode()) st = mxlFlowReaderGetGrainSliceNonBlocking(reader, gi, end, &info, &payload);
            else st = mxlFlowReaderGetGrainSlice(reader, gi, end, _waits.empty() ? 100'000'000ULL : 5'000'000ULL, &info, &payload);

            if (st == MXL_ERR_OUT_OF_RANGE_TOO_LATE)
            {
                gi = mxlGetCurrentIndex(&rate);
                start = 0;
                end = batch;
                continue;
            }
            if (st == MXL_ERR_OUT_OF_RANGE_TOO_EARLY || st == MXL_ERR_TIMEOUT)
            {
                if (eng.busyMode()) sched_yield();
                detectorTick();
                continue;
            }
            if (st != MXL_STATUS_OK)
            {
                ++apiErrors;
                eng.onInitiatorError(this, "source read failed with status " + std::to_string(static_cast<int>(st)));
                std::this_thread::sleep_for(std::chrono::milliseconds(20));
                continue;
            }

            if (info.flags & MXL_GRAIN_FLAG_INVALID)
            {
                // Invalid grain: only its header goes over the wire.
                if (mxlFabricsInitiatorTransferGrain(ini, gi, 0, 0) == MXL_STATUS_OK)
                {
                    ++units;
                    afterTransfer();
                    progressUntil(Clock::now() + kTransferBound);
                }
                ++gi;
                start = 0;
                end = batch;
                continue;
            }

            st = mxlFabricsInitiatorTransferGrain(ini, gi, start, info.validSlices);
            if (st == MXL_ERR_NOT_READY)
            {
                transferNotReady();
                continue;
            }
            _notReadyRun = 0;
            if (st != MXL_STATUS_OK)
            {
                ++apiErrors;
                eng.onInitiatorError(this, "transfer failed with status " + std::to_string(static_cast<int>(st)));
                std::this_thread::sleep_for(std::chrono::milliseconds(20));
                continue;
            }
            bytes += static_cast<std::uint64_t>(info.validSlices - start) * sliceBytes;
            afterTransfer();
            progressUntil(Clock::now() + kTransferBound);

            if (info.validSlices < info.totalSlices)
            {
                start = info.validSlices;
                end = static_cast<std::uint16_t>(std::min<std::uint32_t>(start + batch, info.totalSlices));
                continue;
            }
            ++units;
            ++gi;
            start = 0;
            end = batch;
        }
    }

    void Initiator::setPacker(std::shared_ptr<Packer> p)
    {
        std::lock_guard<std::mutex> g(_pkMu);
        if (_packer) _packer->adopted = false;
        _packer = std::move(p);
        if (_packer) _packer->adopted = true;
    }

    std::shared_ptr<Packer> Initiator::packer()
    {
        std::lock_guard<std::mutex> g(_pkMu);
        return _packer;
    }

    // One transfer in flight at most (README « Transfers wait for completion »): settle the previous
    // one before posting the next. Normally it completed long ago (one hop ≈ 15 µs, a batch period is
    // 125 µs at 6 samples); a long wait here is a slow ACK (receiver not re-posting: RNR) or a dead
    // target.
    bool Initiator::completePrevious(std::uint64_t postNs)
    {
        auto const t0 = nowNs();
        auto st = mxlFabricsInitiatorMakeProgressNonBlocking(ini);
        if (st == MXL_STATUS_OK)
        {
            cplWait.add(0);
            if (!_waits.empty()) fulfil(0);
            return true; // complete since an earlier check: _lastCplNs is older than now
        }
        ++pendingAtPost;
        if (eng.hybridMode())
        {
            auto const spinEnd = t0 + 4ULL * static_cast<std::uint64_t>(eng.opt.spinUs) * 1000ULL;
            while (st == MXL_ERR_NOT_READY && nowNs() < spinEnd)
            {
                cpuRelax();
                st = mxlFabricsInitiatorMakeProgressNonBlocking(ini);
            }
            if (st == MXL_STATUS_OK && !_waits.empty()) fulfil(0);
        }
        if (st == MXL_ERR_NOT_READY || st == MXL_ERR_INTERRUPTED) progressUntil(Clock::now() + kTransferBound);
        _lastCplNs = nowNs();
        cplWait.add(static_cast<std::int64_t>(_lastCplNs - t0));
        if (_lastCplNs - postNs > 1'000'000) slowEv.add(_lastHead, postNs, _lastCplNs, _prevPostNs);
        return true;
    }

    // Reference: demo.cpp AppInitator::runContinuous. Batches of the source's
    // maxSyncBatchSizeHint samples; the read index is the END of the batch (flow.h).
    // Progress modes (2026-11-29, README « Progress modes »):
    //  busy     : poll the source, post, spin until the completion (one core per thread);
    //  blocking : futex wait on the source (woken by the producer's commit), post, and settle the
    //             completion lazily just before the next post;
    //  hybrid   : like blocking (futex, lazy completion); with --spin-us > 0 (default 0) it first
    //             sleeps until the data is expected minus --spin-us and spins across that time.
    //  All modes: --post-gap-us between two posts (RNR, README « Progress modes »).
    // With an audio bundle on this flow (packer adopted), waiting for the source = running the packer.
    void Initiator::runContinuous()
    {
        tuneDataThread(eng.opt.rtPriority);
        tid = currentTid();
        auto const rate = cfg.common.grainRate;
        std::size_t const batch = std::max<std::uint32_t>(1, cfg.common.maxSyncBatchSizeHint);
        auto const mode = eng.opt.progress;
        auto const spin = static_cast<std::uint64_t>(eng.opt.spinUs) * 1000ULL;
        bool const lazy = mode != Progress::Busy;
        // Post gap, capped at 3/4 of a batch period so that catch-up stays faster than real time.
        std::uint64_t const periodNs = rate.numerator ? batch * 1'000'000'000ULL * static_cast<std::uint64_t>(rate.denominator) / static_cast<std::uint64_t>(rate.numerator) : 0;
        std::uint64_t const gapNs = std::min<std::uint64_t>(static_cast<std::uint64_t>(eng.opt.postGapUs) * 1000ULL, periodNs * 3 / 4);
        mxlFlowRuntimeInfo rt;
        mxlFlowReaderGetRuntimeInfo(reader, &rt);
        std::uint64_t head = (rt.headIndex == MXL_UNDEFINED_INDEX) ? mxlGetCurrentIndex(&rate) : rt.headIndex;
        bool inflight = false;
        std::uint64_t postNs = 0;
        WindowMin readyMin(8192); // ns between a batch's due time and its availability at the source
        while (!stop)
        {
            service();
            mxlWrappedMultiBufferSlice slice;
            auto st = mxlFlowReaderGetSamplesNonBlocking(reader, head, batch, &slice);
            if (st == MXL_ERR_OUT_OF_RANGE_TOO_LATE)
            {
                ++tooLate;
                mxlFlowReaderGetRuntimeInfo(reader, &rt);
                head = rt.headIndex;
                continue;
            }
            if (st == MXL_ERR_OUT_OF_RANGE_TOO_EARLY || st == MXL_ERR_TIMEOUT)
            {
                detectorTick();
                if (auto pk = packer())
                {
                    pk->driveOnce(mode);
                    continue;
                }
                if (mode == Progress::Busy)
                {
                    sched_yield();
                    continue;
                }
                // Keep the completion queue drained while waiting (cheap, and keeps cplWait honest).
                if (inflight && mxlFabricsInitiatorMakeProgressNonBlocking(ini) == MXL_STATUS_OK)
                {
                    inflight = false; // completed at some unknown earlier time: no gap from here
                    cplWait.add(0);
                    if (!_waits.empty()) fulfil(0);
                }
                std::uint64_t const cap = _waits.empty() ? 20'000'000ULL : 2'000'000ULL;
                auto const now = nowNs();
                if (mode == Progress::Hybrid && spin > 0)
                {
                    // Centre the spin window on when the data REALLY shows up: due time + the
                    // smallest readiness lag seen recently (the producer's own lateness).
                    auto const due = static_cast<std::int64_t>(mxlIndexToTimestamp(&rate, head)) + (readyMin.known() ? readyMin.get() : 0);
                    auto const n = static_cast<std::int64_t>(now);
                    if (n + static_cast<std::int64_t>(spin) < due)
                    {
                        sleepUntilTai(static_cast<std::uint64_t>(std::min<std::int64_t>(due - static_cast<std::int64_t>(spin), n + static_cast<std::int64_t>(cap))));
                        continue;
                    }
                    if (n < due + static_cast<std::int64_t>(spin))
                    {
                        cpuRelax();
                        continue;
                    }
                }
                // Futex wait: woken by the producer's commit of a sync batch, or the cap.
                mxlFlowReaderGetSamples(reader, head, batch, cap, &slice);
                continue;
            }
            if (st != MXL_STATUS_OK)
            {
                ++apiErrors;
                eng.onInitiatorError(this, "source read failed with status " + std::to_string(static_cast<int>(st)));
                std::this_thread::sleep_for(std::chrono::milliseconds(20));
                continue;
            }
            readyMin.add(static_cast<std::int64_t>(nowNs()) - static_cast<std::int64_t>(mxlIndexToTimestamp(&rate, head)));
            if (inflight)
            {
                completePrevious(postNs);
                inflight = false;
            }
            // Never two posts closer than --post-gap-us (catch-up after a late batch): the target
            // must poll its queue (re-posting its single receive buffer) between two batches, or
            // the second is refused (RNR NAK) and retried by the NIC only milliseconds later.
            // Measured from the later of the previous post and the previous completion SEEN while
            // waiting for it: after an RNR the completion comes milliseconds late, and posting
            // right behind it would land before the target re-posted, again (a cascade).
            if (gapNs && postNs)
                while (nowNs() < std::max(postNs, _lastCplNs) + gapNs) cpuRelax();
            if (postNs) postInterval.add(static_cast<std::int64_t>(nowNs() - postNs));
            _prevPostNs = postNs;
            postNs = nowNs();
            _lastHead = head;
            postLag.add(static_cast<std::int64_t>(postNs) - static_cast<std::int64_t>(mxlIndexToTimestamp(&rate, head)));
            st = mxlFabricsInitiatorTransferSamples(ini, head, batch);
            if (st == MXL_ERR_NOT_READY)
            {
                transferNotReady();
                continue;
            }
            _notReadyRun = 0;
            if (st != MXL_STATUS_OK)
            {
                ++apiErrors;
                eng.onInitiatorError(this, "transfer failed with status " + std::to_string(static_cast<int>(st)));
                std::this_thread::sleep_for(std::chrono::milliseconds(20));
                continue;
            }
            ++units;
            bytes += (slice.base.fragments[0].size + slice.base.fragments[1].size) * slice.count;
            // Continuous flows: the liveness probe (one progress call, a few µs on an R620) on one
            // transfer in 8 is plenty for a 2 s verdict window at any audio batch.
            afterTransfer(!lazy || (units & 7) == 0 || !_waits.empty());
            postCost.add(static_cast<std::int64_t>(nowNs() - postNs));
            head += batch;
            if (lazy) inflight = true;
            else
            {
                auto const t0 = nowNs();
                progressUntil(Clock::now() + kTransferBound);
                _lastCplNs = nowNs();
                cplWait.add(static_cast<std::int64_t>(_lastCplNs - t0));
            }
        }
    }

    // ───────────────────────────── Engine ─────────────────────────────

    Engine::Engine(Options o)
        : opt(std::move(o))
        , _pacer(std::chrono::milliseconds(opt.paceMs))
    {}

    mxlFabricsInterfaceConfig Engine::ifaceConfig(char const* service) const
    {
        mxlFabricsInterfaceConfig c{};
        c.version = MXL_FABRICS_API_VERSION;
        c.provider = _provider;
        c.caps = _caps;
        c.address.node = opt.ifaceAddr.c_str();
        c.address.service = service;
        c.attr = nullptr;
        return c;
    }

    bool Engine::start(std::string& e)
    {
        if (mxlFabricsProviderFromString(opt.provider.c_str(), &_provider) != MXL_STATUS_OK)
        {
            e = "unknown provider '" + opt.provider + "'";
            return false;
        }
        _inst = mxlCreateInstance(opt.domain.c_str(), "");
        if (!_inst)
        {
            e = "mxlCreateInstance failed for domain " + opt.domain;
            return false;
        }
        if (auto st = mxlFabricsCreateInstance(_inst, nullptr, &_fab); st != MXL_STATUS_OK)
        {
            e = "mxlFabricsCreateInstance failed with status " + std::to_string(static_cast<int>(st));
            return false;
        }
        mxlFabricsInterfaceConfig q{};
        q.version = MXL_FABRICS_API_VERSION;
        q.provider = _provider;
        q.address.node = opt.ifaceAddr.c_str();
        mxlFabricsInterfaceList* list = nullptr;
        auto st = mxlFabricsGetInterfaces(_fab, &q, &list);
        if (st != MXL_STATUS_OK || !list)
        {
            e = "no " + opt.provider + " interface with address " + opt.ifaceAddr + " (status " + std::to_string(static_cast<int>(st)) + ")";
            if (list) mxlFabricsFreeInterfaceList(list);
            return false;
        }
        _caps = list->interface.caps;
        mxlFabricsFreeInterfaceList(list);
        _blocking = !opt.busy() && (_caps.flags & MXL_FABRICS_IFACE_CAP_BLOCKING_OPERATIONS);
        LOGI("interface %s provider=%s caps=0x%llx progress=%s%s target_progress=%s spin_us=%d post_gap_us=%d rt_priority=%d pace_ms=%d connect_timeout_ms=%d", opt.ifaceAddr.c_str(),
            opt.provider.c_str(), static_cast<unsigned long long>(_caps.flags), toString(opt.progress),
            (!opt.busy() && !_blocking) ? " (provider without blocking waits: polling)" : "", toString(targetMode()), opt.spinUs, opt.postGapUs, opt.rtPriority, opt.paceMs, opt.connectTimeoutMs);
        _queue.start();
        _monitor = std::thread([this] { monitor(); });
        return true;
    }

    void Engine::setState(Link& l, LinkState s, bool quiet)
    {
        if (l.state == s) return;
        // Initiator link counters only advance while connected (accUnits + live delta).
        if (l.role == Role::Initiator && l.ini)
        {
            if (l.state == LinkState::Connected)
            {
                l.accUnits += l.ini->units - l.markUnits;
                l.accBytes += l.ini->bytes - l.markBytes;
                l.frozenActivity = l.ini->lastActivityNs;
            }
            if (s == LinkState::Connected)
            {
                l.markUnits = l.ini->units;
                l.markBytes = l.ini->bytes;
            }
        }
        if (quiet) LOGD("link %d %s -> %s", l.id, toString(l.state), toString(s));
        else LOGI("link %d (%s %s) %s -> %s", l.id, l.role == Role::Target ? "target" : "initiator", l.flowId.c_str(), toString(l.state), toString(s));
        l.state = s;
        l.sinceNs = nowNs();
    }

    std::string Engine::linkJson(Link const& l)
    {
        std::uint64_t units = 0, bytes = 0, act = 0;
        if (l.role == Role::Target && l.tgt)
        {
            units = l.tgt->units;
            bytes = l.tgt->bytes;
            act = l.tgt->lastActivityNs;
        }
        else if (l.role == Role::Initiator && l.ini)
        {
            units = l.accUnits;
            bytes = l.accBytes;
            act = l.frozenActivity;
            if (l.state == LinkState::Connected)
            {
                units += l.ini->units - l.markUnits;
                bytes += l.ini->bytes - l.markBytes;
                act = l.ini->lastActivityNs;
            }
        }
        return json::Obj()
            .add("link_id", l.id)
            .add("role", l.role == Role::Target ? "target" : "initiator")
            .add("flow_id", l.flowId)
            .add("state", toString(l.state))
            .add("since_ns", static_cast<unsigned long long>(l.sinceNs))
            .add("grains_or_batches", static_cast<unsigned long long>(units))
            .add("bytes", static_cast<unsigned long long>(bytes))
            .add("errors", static_cast<unsigned long long>(l.errors))
            .raw("last_error", l.lastError.empty() ? "null" : json::quote(l.lastError))
            .add("last_activity_ns", static_cast<unsigned long long>(act))
            .raw("perf", perfJson(l))
            .str();
    }

    // Diagnostics (not part of the contract): timing histograms in µs and the data thread's CPU.
    std::string Engine::perfJson(Link const& l)
    {
        if (l.role == Role::Target && l.tgt)
            return json::Obj()
                .raw("rx_delay_us", l.tgt->rxDelay.json())
                .raw("inter_arrival_us", l.tgt->interArrival.json())
                .raw("thread", threadJson(l.tgt->tid))
                .str();
        if (l.role == Role::Initiator && l.ini)
            return json::Obj()
                .raw("post_lag_us", l.ini->postLag.json())
                .raw("cpl_wait_us", l.ini->cplWait.json())
                .raw("post_cost_us", l.ini->postCost.json())
                .raw("post_interval_us", l.ini->postInterval.json())
                .raw("slow_events", l.ini->slowEv.json())
                .add("too_late", static_cast<unsigned long long>(l.ini->tooLate.load()))
                .add("pending_at_post", static_cast<unsigned long long>(l.ini->pendingAtPost.load()))
                .raw("thread", threadJson(l.ini->tid))
                .str();
        return "null";
    }

    std::string Engine::handle(std::string const& line)
    {
        json::Value req;
        try
        {
            req = json::parse(line);
        }
        catch (std::exception const& ex)
        {
            return err("bad_request", ex.what());
        }
        if (!req.isObject()) return err("bad_request", "request must be a JSON object");
        auto op = str(req, "op");
        try
        {
            if (op == "ping") return opPing();
            if (op == "status") return opStatus(req);
            if (op == "target.add") return opTargetAdd(req);
            if (op == "target.remove") return opTargetRemove(req);
            if (op == "initiator.add") return opInitiatorAdd(req);
            if (op == "initiator.remove") return opInitiatorRemove(req);
            if (op == "bundle.add") return opBundleAdd(req);
            if (op == "bundle.slot.set") return opBundleSlotSet(req);
            if (op == "bundle.slot.clear") return opBundleSlotClear(req);
            if (op == "bundle.remove") return opBundleRemove(req);
            if (op == "unbundle.add") return opUnbundleAdd(req);
            if (op == "unbundle.out.set") return opUnbundleOutSet(req);
            if (op == "unbundle.out.clear") return opUnbundleOutClear(req);
            if (op == "unbundle.out.move") return opUnbundleOutMove(req);
            if (op == "unbundle.remove") return opUnbundleRemove(req);
            if (op == "shutdown")
            {
                shutdownRequested = true;
                return json::Obj().add("ok", true).add("draining", true).str();
            }
        }
        catch (std::exception const& ex)
        {
            return err("internal", ex.what());
        }
        return err("bad_request", "unknown op '" + op + "'");
    }

    std::string Engine::opPing()
    {
        std::size_t n;
        {
            std::lock_guard<std::mutex> g(_mu);
            n = _links.size();
        }
        auto up = std::chrono::duration_cast<std::chrono::seconds>(Clock::now() - _t0).count();
        return json::Obj()
            .add("ok", true)
            .add("version", BOBI_RDMAD_VERSION)
            .add("iface_addr", opt.ifaceAddr)
            .add("provider", opt.provider)
            .add("uptime_s", static_cast<long long>(up))
            .add("links", static_cast<unsigned long>(n))
            .add("queue_depth", static_cast<unsigned long>(_queue.depth()))
            .str();
    }

    std::string Engine::opStatus(json::Value const& req)
    {
        if (auto r = req.get("perf_reset"); r && r->type == json::Value::Type::Bool && r->b)
        {
            std::lock_guard<std::mutex> g(_mu);
            for (auto const& [_, l] : _links)
            {
                if (l->tgt)
                {
                    l->tgt->rxDelay.reset();
                    l->tgt->interArrival.reset();
                }
                if (l->ini)
                {
                    l->ini->postLag.reset();
                    l->ini->cplWait.reset();
                    l->ini->postCost.reset();
                    l->ini->postInterval.reset();
                }
            }
            for (auto const& [_, p] : _packers) p->commitLag.reset();
        }
        long id = 0;
        bool one = req.get("link_id") && !req.get("link_id")->isNull();
        if (one && !intField(req, "link_id", id)) return err("bad_request", "link_id must be an integer");
        std::lock_guard<std::mutex> g(_mu);
        std::string arr = "[";
        if (one)
        {
            auto it = _links.find(static_cast<int>(id));
            if (it == _links.end()) return err("unknown_link", "no link " + std::to_string(id));
            arr += linkJson(*it->second);
        }
        else
        {
            bool first = true;
            for (auto const& [_, l] : _links)
            {
                if (!first) arr += ",";
                first = false;
                arr += linkJson(*l);
            }
        }
        arr += "]";
        auto out = json::Obj().add("ok", true).raw("links", arr);
        if (!one) out.raw("bundles", bundlesJsonLocked());
        return out.str();
    }

    // ── target.add: synchronous (flow writer + target setup), returns the TargetInfo ──
    std::string Engine::opTargetAdd(json::Value const& req)
    {
        long id = 0, service = 0;
        if (!intField(req, "link_id", id)) return err("bad_request", "link_id (integer) is required");
        auto flowId = lower(str(req, "flow_id"));
        if (flowId.empty()) return err("bad_request", "flow_id (string) is required");
        if (req.get("service") && !req.get("service")->isNull() && (!intField(req, "service", service) || service < 0 || service > 65535))
            return err("bad_request", "service must be a port number (0 = any)");
        std::string flowOptions, fabricsOptions;
        if (!optObject(req, "flow_options", flowOptions)) return err("bad_request", "flow_options must be an object or null");
        if (!optObject(req, "fabrics_options", fabricsOptions)) return err("bad_request", "fabrics_options must be an object or null");
        auto sig = flowId + "|" + std::to_string(service) + "|" + flowOptions + "|" + fabricsOptions;

        {
            std::lock_guard<std::mutex> g(_mu);
            if (_shuttingDown) return err("shutting_down", "daemon is draining");
            if (auto it = _links.find(static_cast<int>(id)); it != _links.end())
            {
                auto& l = *it->second;
                if (l.role != Role::Target || l.signature != sig) return err("exists", "link " + std::to_string(id) + " exists with other parameters");
                if (l.state == LinkState::Removing) return err("busy", "link " + std::to_string(id) + " is being removed");
                return json::Obj().add("ok", true).add("target_info", l.tgt->infoStr).add("existing", true).str();
            }
            if (_adding.count(static_cast<int>(id))) return err("busy", "link " + std::to_string(id) + " is being added");
            _adding.insert(static_cast<int>(id));
        }
        struct Unmark
        {
            Engine& e;
            int id;
            ~Unmark()
            {
                std::lock_guard<std::mutex> g(e._mu);
                e._adding.erase(id);
            }
        } unmark{*this, static_cast<int>(id)};

        // Flow definition: the existing flow's own definition if there is one, else the request's.
        std::string flowDef;
        {
            std::vector<char> buf(64 * 1024);
            std::size_t n = buf.size();
            auto st = mxlGetFlowDef(_inst, flowId.c_str(), buf.data(), &n);
            if (st == MXL_ERR_STRLEN)
            {
                buf.resize(n);
                st = mxlGetFlowDef(_inst, flowId.c_str(), buf.data(), &n);
            }
            if (st == MXL_STATUS_OK) flowDef.assign(buf.data(), strnlen(buf.data(), n));
        }
        if (flowDef.empty())
        {
            auto fd = req.get("flow_def");
            if (!fd || !fd->isObject()) return err("bad_request", "flow " + flowId + " does not exist and no flow_def object was given");
            auto fid = fd->get("id");
            if (!fid || !fid->isString() || lower(fid->str) != flowId) return err("bad_request", "flow_def.id does not match flow_id");
            flowDef = json::dump(*fd);
        }

        auto t = std::make_shared<Target>(*this, static_cast<int>(id));
        bool created = false;
        auto st = mxlCreateFlowWriter(_inst, flowDef.c_str(), flowOptions.empty() ? nullptr : flowOptions.c_str(), &t->writer, &t->cfg, &created);
        if (st != MXL_STATUS_OK) return err("flow_open_failed", "mxlCreateFlowWriter failed with status " + std::to_string(static_cast<int>(st)));

        auto serviceStr = std::to_string(service);
        std::string setupErr;
        _pacer.run("target.setup", "link=" + std::to_string(id),
            [&]
            {
                auto s = mxlFabricsCreateTarget(_fab, &t->target);
                if (s != MXL_STATUS_OK)
                {
                    setupErr = "mxlFabricsCreateTarget failed with status " + std::to_string(static_cast<int>(s));
                    t->target = nullptr;
                    return;
                }
                mxlFabricsTargetConfig tc{};
                tc.version = MXL_FABRICS_API_VERSION;
                tc.interface = ifaceConfig(service ? serviceStr.c_str() : nullptr);
                tc.writer = t->writer;
                s = mxlFabricsTargetSetup(t->target, &tc, fabricsOptions.empty() ? nullptr : fabricsOptions.c_str(), &t->info);
                if (s != MXL_STATUS_OK)
                {
                    setupErr = "mxlFabricsTargetSetup failed with status " + std::to_string(static_cast<int>(s));
                    mxlFabricsDestroyTarget(_fab, t->target);
                    t->target = nullptr;
                    t->info = nullptr;
                }
            });
        if (!setupErr.empty())
        {
            mxlReleaseFlowWriter(_inst, t->writer);
            return err("setup_failed", setupErr);
        }
        t->infoStr = targetInfoString(t->info);

        auto l = std::make_shared<Link>();
        l->id = static_cast<int>(id);
        l->role = Role::Target;
        l->flowId = flowId;
        l->signature = sig;
        l->tgt = t;
        l->sinceNs = nowNs();
        {
            std::lock_guard<std::mutex> g(_mu);
            l->state = LinkState::Connecting;
            _links[l->id] = l;
        }
        LOGI("link %d (target %s) created, flow %s, waiting for an initiator", l->id, flowId.c_str(), created ? "created" : "reused");
        {
            std::lock_guard<std::mutex> g(_mu);
            for (auto const& [_, u] : _unpackers)
                if (u->flowId == flowId) t->setUnpacker(u);
        }
        // Continuous flows in hybrid mode: the shared poller; everything else: its own thread.
        if (targetMode() == Progress::Hybrid && !mxlIsDiscreteDataFormat(static_cast<int>(t->cfg.common.format))) _poller.add(t);
        else t->th = std::thread([t] { t->run(); });
        return json::Obj().add("ok", true).add("target_info", t->infoStr).str();
    }

    std::string Engine::opTargetRemove(json::Value const& req)
    {
        long id = 0;
        if (!intField(req, "link_id", id)) return err("bad_request", "link_id (integer) is required");
        std::lock_guard<std::mutex> g(_mu);
        auto it = _links.find(static_cast<int>(id));
        if (it == _links.end()) return json::Obj().add("ok", true).add("absent", true).str();
        auto l = it->second;
        if (l->role != Role::Target) return err("unknown_link", "link " + std::to_string(id) + " is an initiator link");
        if (l->state != LinkState::Removing)
        {
            setState(*l, LinkState::Removing);
            _queue.push([this, l] { removeTargetOp(l); });
        }
        return json::Obj().add("ok", true).add("queued", true).str();
    }

    void Engine::removeTargetOp(std::shared_ptr<Link> l)
    {
        auto t = l->tgt;
        t->stop = true;
        if (t->th.joinable()) t->th.join();
        else _poller.remove(t.get());
        _pacer.run("target.destroy", "link=" + std::to_string(l->id),
            [&]
            {
                if (auto st = mxlFabricsDestroyTarget(_fab, t->target); st != MXL_STATUS_OK)
                    LOGW("link %d: mxlFabricsDestroyTarget returned %d", l->id, static_cast<int>(st));
            });
        if (t->info) mxlFabricsFreeTargetInfo(t->info);
        mxlReleaseFlowWriter(_inst, t->writer);
        std::lock_guard<std::mutex> g(_mu);
        l->erased = true;
        _links.erase(l->id);
        LOGI("link %d (target) removed", l->id);
    }

    // ── initiator.add: initiator per source flow created synchronously, AddTarget queued ──
    std::string Engine::opInitiatorAdd(json::Value const& req)
    {
        long id = 0;
        if (!intField(req, "link_id", id)) return err("bad_request", "link_id (integer) is required");
        auto flowId = lower(str(req, "flow_id"));
        if (flowId.empty()) return err("bad_request", "flow_id (string) is required");
        auto tiStr = str(req, "target_info");
        if (tiStr.empty()) return err("bad_request", "target_info (string) is required");
        std::string fabricsOptions;
        if (!optObject(req, "fabrics_options", fabricsOptions)) return err("bad_request", "fabrics_options must be an object or null");
        auto sig = flowId + "|" + tiStr;

        std::shared_ptr<Initiator> ini;
        bool create = false;
        {
            std::lock_guard<std::mutex> g(_mu);
            if (_shuttingDown) return err("shutting_down", "daemon is draining");
            if (auto it = _links.find(static_cast<int>(id)); it != _links.end())
            {
                auto& l = *it->second;
                if (l.role != Role::Initiator || l.signature != sig) return err("exists", "link " + std::to_string(id) + " exists with other parameters");
                if (l.state == LinkState::Removing) return err("busy", "link " + std::to_string(id) + " is being removed");
                return json::Obj().add("ok", true).add("queued", true).add("existing", true).add("state", toString(l.state)).str();
            }
            if (_adding.count(static_cast<int>(id))) return err("busy", "link " + std::to_string(id) + " is being added");
            if (auto it = _inits.find(flowId); it != _inits.end())
            {
                if (it->second->destroying) return err("busy", "initiator of flow " + flowId + " is being destroyed, retry");
                ini = it->second;
            }
            else
            {
                if (_creatingFlows.count(flowId)) return err("busy", "initiator of flow " + flowId + " is being created, retry");
                _creatingFlows.insert(flowId);
                create = true;
            }
            _adding.insert(static_cast<int>(id));
        }
        struct Unmark
        {
            Engine& e;
            int id;
            std::string flow;
            bool create;
            ~Unmark()
            {
                std::lock_guard<std::mutex> g(e._mu);
                e._adding.erase(id);
                if (create) e._creatingFlows.erase(flow);
            }
        } unmark{*this, static_cast<int>(id), flowId, create};

        mxlFabricsTargetInfo ti = nullptr;
        if (mxlFabricsTargetInfoFromString(tiStr.c_str(), &ti) != MXL_STATUS_OK || !ti) return err("bad_request", "target_info cannot be parsed");

        if (create)
        {
            ini = std::make_shared<Initiator>(*this, flowId);
            auto st = mxlCreateFlowReader(_inst, flowId.c_str(), "", &ini->reader);
            if (st != MXL_STATUS_OK)
            {
                mxlFabricsFreeTargetInfo(ti);
                return err("flow_open_failed", "mxlCreateFlowReader failed with status " + std::to_string(static_cast<int>(st)));
            }
            mxlFlowReaderGetConfigInfo(ini->reader, &ini->cfg);
            // Completion queue depth of an audio initiator (2026-11-29): libmxl-fabrics sends one
            // scatter-gather entry per channel and fragment, split into ceil(entries / iov_limit)
            // writes, each one completed on the CQ. bnxt_re: iov_limit 6, so 64 channels = 11
            // writes, 22 at the ring wrap, over the SDK default depth of 8: with completions
            // read once per batch (hybrid, blocking) the CQ overran and every transfer failed
            // ("Work Request Flushed"). Default: room for the worst case, iov_limit 1.
            if (!mxlIsDiscreteDataFormat(static_cast<int>(ini->cfg.common.format)))
            {
                auto const depth = std::to_string(2 * (2 * static_cast<std::uint64_t>(ini->cfg.continuous.channelCount) + 1) + 16);
                bool has = false;
                if (!fabricsOptions.empty())
                    try
                    {
                        has = json::parse(fabricsOptions).get("cqDepth") != nullptr;
                    }
                    catch (...)
                    {
                    }
                if (!has)
                    fabricsOptions = fabricsOptions.empty() || fabricsOptions == "{}" ? "{\"cqDepth\": " + depth + "}"
                                                                                       : "{\"cqDepth\": " + depth + "," + fabricsOptions.substr(1);
            }
            std::string setupErr;
            _pacer.run("initiator.setup", "flow=" + flowId,
                [&]
                {
                    auto s = mxlFabricsCreateInitiator(_fab, &ini->ini);
                    if (s != MXL_STATUS_OK)
                    {
                        setupErr = "mxlFabricsCreateInitiator failed with status " + std::to_string(static_cast<int>(s));
                        ini->ini = nullptr;
                        return;
                    }
                    mxlFabricsInitiatorConfig ic{};
                    ic.version = MXL_FABRICS_API_VERSION;
                    ic.interface = ifaceConfig(nullptr);
                    ic.reader = ini->reader;
                    s = mxlFabricsInitiatorSetup(ini->ini, &ic, fabricsOptions.empty() ? nullptr : fabricsOptions.c_str());
                    if (s != MXL_STATUS_OK)
                    {
                        setupErr = "mxlFabricsInitiatorSetup failed with status " + std::to_string(static_cast<int>(s));
                        mxlFabricsDestroyInitiator(_fab, ini->ini);
                        ini->ini = nullptr;
                    }
                });
            if (!setupErr.empty())
            {
                mxlReleaseFlowReader(_inst, ini->reader);
                mxlFabricsFreeTargetInfo(ti);
                return err("setup_failed", setupErr);
            }
            LOGI("initiator for flow %s created (batch %u)", flowId.c_str(), ini->cfg.common.maxSyncBatchSizeHint);
            if (opt.packInInitiator)
            {
                std::lock_guard<std::mutex> g(_mu);
                for (auto const& [_, p] : _packers)
                    if (p->flowId == flowId)
                    {
                        ini->setPacker(p);
                        LOGI("initiator for flow %s drives the packer of bundle %d", flowId.c_str(), p->bundleId);
                    }
            }
            ini->th = std::thread([ini] { ini->run(); });
        }

        auto l = std::make_shared<Link>();
        l->id = static_cast<int>(id);
        l->role = Role::Initiator;
        l->flowId = flowId;
        l->signature = sig;
        l->ini = ini;
        l->targetInfo = ti;
        l->sinceNs = nowNs();
        {
            std::lock_guard<std::mutex> g(_mu);
            if (create) _inits[flowId] = ini;
            ini->nLinks++;
            _links[l->id] = l;
        }
        LOGI("link %d (initiator %s) queued", l->id, flowId.c_str());
        _queue.push([this, l] { addTargetOp(l); });
        return json::Obj().add("ok", true).add("queued", true).str();
    }

    void Engine::addTargetOp(std::shared_ptr<Link> l)
    {
        {
            std::lock_guard<std::mutex> g(_mu);
            if (l->erased || l->state == LinkState::Removing) return;
            setState(*l, LinkState::Connecting, l->probation);
        }
        int r = _pacer.run("initiator.add_target", "link=" + std::to_string(l->id),
            [&] { return l->ini->command(true, l->targetInfo, opt.connectTimeoutMs); });
        std::lock_guard<std::mutex> g(_mu);
        l->retryPending = false;
        if (r != 2) l->added = true;
        if (l->erased || l->state == LinkState::Removing) return;
        if (r == 0)
        {
            if (l->probation) setState(*l, LinkState::Error, true); // confirmed only by a healthy verdict
            else setState(*l, LinkState::Connected);
            return;
        }
        failLink(l, r == 1 ? "connection not established within connect_timeout_ms" : "AddTarget failed");
    }

    // Marks the link `error` (logged once per entry into error) and schedules a paced retry:
    // RemoveTarget now, AddTarget again after the backoff (1 s, 2 s, 4 s ... 30 s). Caller holds _mu.
    void Engine::failLink(std::shared_ptr<Link> const& l, std::string const& why)
    {
        if (l->retryPending || l->erased || l->state == LinkState::Removing) return;
        ++l->errors;
        l->lastError = why;
        if (!l->probation) LOGW("link %d (initiator %s) error: %s; retrying with backoff", l->id, l->flowId.c_str(), why.c_str());
        else LOGD("link %d retry failed: %s; next retry in %d s", l->id, why.c_str(), l->backoffS);
        setState(*l, LinkState::Error, l->probation);
        l->probation = true;
        l->retryPending = true;
        if (_shuttingDown) return;
        if (l->added) _queue.push([this, l] { removeInitiatorLinkOp(l, true); });
        else scheduleAdd(l, std::chrono::seconds(l->backoffS));
    }

    void Engine::scheduleAdd(std::shared_ptr<Link> const& l, Clock::duration delay)
    {
        l->backoffS = std::min(l->backoffS * 2, kMaxBackoffS);
        _queue.pushAfter(delay, [this, l] { addTargetOp(l); });
    }

    void Engine::onVerdict(Initiator* ini, bool healthy)
    {
        std::lock_guard<std::mutex> g(_mu);
        std::vector<std::shared_ptr<Link>> dead;
        for (auto const& [_, l] : _links)
        {
            if (l->role != Role::Initiator || l->ini.get() != ini || !l->added || l->retryPending) continue;
            if (l->state != LinkState::Connected && l->state != LinkState::Error) continue;
            if (healthy)
            {
                if (l->probation)
                {
                    l->probation = false;
                    setState(*l, LinkState::Connected);
                    LOGI("link %d recovered", l->id);
                }
                l->backoffS = 1;
            }
            else
                dead.push_back(l);
        }
        for (auto& l : dead) failLink(l, "no transfer completes: target gone or unreachable");
    }

    void Engine::onInitiatorError(Initiator* ini, std::string const& why)
    {
        // Not attributable to one link: counted on every link of the initiator, logged at most every 10 s.
        static std::mutex m;
        static std::map<Initiator*, Clock::time_point> last;
        bool log;
        {
            std::lock_guard<std::mutex> g(m);
            auto& t = last[ini];
            log = Clock::now() - t > std::chrono::seconds(10);
            if (log) t = Clock::now();
        }
        std::lock_guard<std::mutex> g(_mu);
        for (auto const& [_, l] : _links)
            if (l->ini.get() == ini)
            {
                ++l->errors;
                l->lastError = why;
            }
        if (log) LOGW("initiator %s: %s", ini->flowId.c_str(), why.c_str());
    }

    void Engine::onTargetData(int linkId)
    {
        std::lock_guard<std::mutex> g(_mu);
        auto it = _links.find(linkId);
        if (it == _links.end()) return;
        auto& l = *it->second;
        if (l.state == LinkState::Connecting || l.state == LinkState::Error) setState(l, LinkState::Connected);
    }

    void Engine::onTargetError(int linkId, std::string const& why)
    {
        std::lock_guard<std::mutex> g(_mu);
        auto it = _links.find(linkId);
        if (it == _links.end()) return;
        auto& l = *it->second;
        ++l.errors;
        l.lastError = why;
        if (l.state != LinkState::Error && l.state != LinkState::Removing)
        {
            LOGW("link %d (target) error: %s", l.id, why.c_str());
            setState(l, LinkState::Error);
        }
    }

    std::string Engine::opInitiatorRemove(json::Value const& req)
    {
        long id = 0;
        if (!intField(req, "link_id", id)) return err("bad_request", "link_id (integer) is required");
        std::lock_guard<std::mutex> g(_mu);
        auto it = _links.find(static_cast<int>(id));
        if (it == _links.end()) return json::Obj().add("ok", true).add("absent", true).str();
        auto l = it->second;
        if (l->role != Role::Initiator) return err("unknown_link", "link " + std::to_string(id) + " is a target link");
        if (l->state != LinkState::Removing)
        {
            setState(*l, LinkState::Removing);
            _queue.push([this, l] { removeInitiatorLinkOp(l, false); });
        }
        return json::Obj().add("ok", true).add("queued", true).str();
    }

    void Engine::removeInitiatorLinkOp(std::shared_ptr<Link> l, bool forRetry)
    {
        bool added;
        {
            std::lock_guard<std::mutex> g(_mu);
            if (l->erased) return;
            added = l->added;
        }
        bool commandPending = false;
        if (added)
        {
            int r = _pacer.run("initiator.remove_target", "link=" + std::to_string(l->id),
                [&] { return l->ini->command(false, l->targetInfo, opt.connectTimeoutMs); });
            if (r == 1) LOGW("link %d: connection shutdown not complete within connect_timeout_ms", l->id);
            commandPending = (r == 1);
        }
        std::lock_guard<std::mutex> g(_mu);
        l->added = false;
        if (forRetry && l->state != LinkState::Removing && !_shuttingDown)
        {
            scheduleAdd(l, std::chrono::seconds(l->backoffS));
            return;
        }
        if (l->state != LinkState::Removing) return; // retry cancelled by shutdown: the drain removes it
        l->erased = true;
        _links.erase(l->id);
        // If the initiator thread has not answered, it may still hold the TargetInfo: leak it.
        if (!commandPending) mxlFabricsFreeTargetInfo(l->targetInfo);
        l->targetInfo = nullptr;
        LOGI("link %d (initiator) removed", l->id);
        auto ini = l->ini;
        if (--ini->nLinks == 0)
        {
            ini->destroying = true;
            _queue.push([this, ini] { destroyInitiatorOp(ini); });
        }
    }

    void Engine::destroyInitiatorOp(std::shared_ptr<Initiator> ini)
    {
        ini->setPacker(nullptr); // the bundle's own packer thread takes over
        ini->stop = true;
        if (ini->th.joinable()) ini->th.join();
        _pacer.run("initiator.destroy", "flow=" + ini->flowId,
            [&]
            {
                if (auto st = mxlFabricsDestroyInitiator(_fab, ini->ini); st != MXL_STATUS_OK)
                    LOGW("initiator %s: mxlFabricsDestroyInitiator returned %d", ini->flowId.c_str(), static_cast<int>(st));
            });
        mxlReleaseFlowReader(_inst, ini->reader);
        std::lock_guard<std::mutex> g(_mu);
        _inits.erase(ini->flowId);
        LOGI("initiator for flow %s destroyed", ini->flowId.c_str());
    }

    // One stats line per link every 10 s at most, and only for links whose counters moved.
    void Engine::monitor()
    {
        std::map<int, std::uint64_t> lastUnits;
        while (!_monitorStop)
        {
            for (int i = 0; i < 100 && !_monitorStop; ++i)
            {
                std::this_thread::sleep_for(std::chrono::milliseconds(100));
                if (i % 10 == 9 && !_monitorStop) maintainBundles(); // reopen bundle sources, free retired tables (1 s)
            }
            if (_monitorStop) break;
            std::lock_guard<std::mutex> g(_mu);
            for (auto const& [id, l] : _links)
            {
                std::uint64_t u = 0, b = 0;
                if (l->tgt) { u = l->tgt->units; b = l->tgt->bytes; }
                else if (l->ini) { u = l->ini->units; b = l->ini->bytes; }
                auto& prev = lastUnits[id];
                if (u == prev) continue;
                LOGI("stats link %d %s %s units=%llu (+%llu/10s) bytes=%llu errors=%llu", id, l->tgt ? "target" : "initiator",
                    toString(l->state), static_cast<unsigned long long>(u), static_cast<unsigned long long>(u - prev),
                    static_cast<unsigned long long>(b), static_cast<unsigned long long>(l->errors));
                prev = u;
            }
            for (auto it = lastUnits.begin(); it != lastUnits.end();)
                it = _links.count(it->first) ? std::next(it) : lastUnits.erase(it);
        }
    }

    // Drain: every initiator link first (RemoveTarget, then initiator destroy), then every target,
    // all through the paced queue.
    void Engine::drain()
    {
        std::size_t ni = 0, nt = 0;
        {
            std::lock_guard<std::mutex> g(_mu);
            _shuttingDown = true;
            _queue.clearDelayed();
            for (auto const& [_, l] : _links)
            {
                if (l->role != Role::Initiator) continue;
                ++ni;
                if (l->state == LinkState::Removing) continue;
                setState(*l, LinkState::Removing);
                _queue.push([this, l] { removeInitiatorLinkOp(l, false); });
            }
        }
        LOGI("drain: %zu initiator link(s) first", ni);
        for (;;)
        {
            _queue.waitIdle();
            std::lock_guard<std::mutex> g(_mu);
            std::size_t pushed = 0;
            bool left = !_inits.empty();
            for (auto const& [_, l] : _links)
            {
                if (l->role != Role::Initiator) continue;
                left = true;
                // Still present after an idle queue: an add that raced the drain, or a retry the
                // drain cancelled. Queue its removal (the op is idempotent).
                if (l->state != LinkState::Removing) setState(*l, LinkState::Removing);
                _queue.push([this, l] { removeInitiatorLinkOp(l, false); });
                ++pushed;
            }
            for (auto const& [_, ini] : _inits)
                if (ini->nLinks == 0 && !ini->destroying)
                {
                    ini->destroying = true;
                    _queue.push([this, ini = ini] { destroyInitiatorOp(ini); });
                    ++pushed;
                }
            if (!left) break;
            if (pushed == 0)
            {
                LOGW("drain: initiators left but nothing to do, continuing with targets");
                break;
            }
        }
        {
            std::lock_guard<std::mutex> g(_mu);
            for (auto const& [_, l] : _links)
            {
                ++nt;
                if (l->state == LinkState::Removing) continue;
                setState(*l, LinkState::Removing);
                _queue.push([this, l] { removeTargetOp(l); });
            }
        }
        LOGI("drain: %zu target link(s) next", nt);
        _queue.waitIdle();
        stopBundles();
        LOGI("drain complete");
    }

    void Engine::finish()
    {
        _monitorStop = true;
        if (_monitor.joinable()) _monitor.join();
        _poller.stop();
        _queue.stop();
        if (_fab) mxlFabricsDestroyInstance(_fab);
        if (_inst) mxlDestroyInstance(_inst);
        _fab = nullptr;
        _inst = nullptr;
    }
}
