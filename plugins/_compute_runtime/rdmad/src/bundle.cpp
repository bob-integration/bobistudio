// bobi-rdmad audio bundles: packer (source) and unpacker (destination). See bundle.hpp.
#include "bundle.hpp"
#include <algorithm>
#include <cstring>
#include <mxl/time.h>
#include "log.hpp"

namespace rdmad
{
    namespace
    {
        // A packer more than this behind real time jumps to the present (counted in `skipped`).
        constexpr std::uint64_t kMaxBehindNs = 100'000'000ULL;
        // Longest single blocking wait of a data thread (commands and stop flags are checked between).
        constexpr std::uint64_t kMaxWaitNs = 20'000'000ULL;

        template<typename S>
        void gatherT(S const& s, std::size_t ch, std::uint8_t* dst)
        {
            auto const* p0 = static_cast<std::uint8_t const*>(s.base.fragments[0].pointer) + ch * s.stride;
            auto const* p1 = static_cast<std::uint8_t const*>(s.base.fragments[1].pointer) + ch * s.stride;
            std::memcpy(dst, p0, s.base.fragments[0].size);
            if (s.base.fragments[1].size) std::memcpy(dst + s.base.fragments[0].size, p1, s.base.fragments[1].size);
        }
    }

    char const* toString(SlotState s)
    {
        switch (s)
        {
            case SlotState::Ok:       return "ok";
            case SlotState::Absent:   return "absent";
            case SlotState::Late:     return "late";
            case SlotState::Invalid:  return "invalid";
            case SlotState::Mismatch: return "mismatch";
        }
        return "unknown";
    }

    void SlotCounters::setState(SlotState s)
    {
        if (state.load(std::memory_order_relaxed) == static_cast<int>(s)) return;
        state.store(static_cast<int>(s), std::memory_order_relaxed);
        stateSinceNs.store(mxlGetTime(), std::memory_order_relaxed);
    }

    std::size_t sliceBytes(mxlWrappedMultiBufferSlice const& s) { return s.base.fragments[0].size + s.base.fragments[1].size; }
    void gatherChannel(mxlWrappedMultiBufferSlice const& s, std::size_t ch, std::uint8_t* dst) { gatherT(s, ch, dst); }

    void scatterChannel(mxlMutableWrappedMultiBufferSlice const& s, std::size_t ch, std::uint8_t const* src)
    {
        auto* p0 = static_cast<std::uint8_t*>(s.base.fragments[0].pointer) + ch * s.stride;
        auto* p1 = static_cast<std::uint8_t*>(s.base.fragments[1].pointer) + ch * s.stride;
        std::memcpy(p0, src, s.base.fragments[0].size);
        if (s.base.fragments[1].size) std::memcpy(p1, src + s.base.fragments[0].size, s.base.fragments[1].size);
    }

    void zeroChannel(mxlMutableWrappedMultiBufferSlice const& s, std::size_t ch)
    {
        std::memset(static_cast<std::uint8_t*>(s.base.fragments[0].pointer) + ch * s.stride, 0, s.base.fragments[0].size);
        if (s.base.fragments[1].size) std::memset(static_cast<std::uint8_t*>(s.base.fragments[1].pointer) + ch * s.stride, 0, s.base.fragments[1].size);
    }

    SourceReader::~SourceReader()
    {
        if (reader) mxlReleaseFlowReader(inst, reader);
    }

    OutFlow::~OutFlow()
    {
        if (writer) mxlReleaseFlowWriter(inst, writer);
    }

    // ───────────────────────────── Packer ─────────────────────────────

    Packer::~Packer()
    {
        stop = true;
        if (th.joinable()) th.join();
        _cur.reset();
        _latest.reset();
        _retired.clear();
        if (writer) mxlReleaseFlowWriter(eng.instance(), writer);
    }

    std::shared_ptr<PackTable const> Packer::table()
    {
        std::lock_guard<std::mutex> g(_cfgMu);
        return _latest;
    }

    void Packer::publish(std::shared_ptr<PackTable const> t)
    {
        std::lock_guard<std::mutex> g(_cfgMu);
        // The driver may never have adopted the previous one: retire it here, the monitor frees it.
        if (_latest) _retired.push_back(_latest);
        _latest = std::move(t);
    }

    std::shared_ptr<SourceReader> Packer::openSource(std::string const& id, int srcChannel, int count, std::string& mismatch)
    {
        mismatch.clear();
        auto r = std::make_shared<SourceReader>();
        r->inst = eng.instance();
        if (mxlCreateFlowReader(r->inst, id.c_str(), "", &r->reader) != MXL_STATUS_OK)
        {
            r->reader = nullptr;
            return nullptr; // absent: the monitor retries
        }
        mxlFlowReaderGetConfigInfo(r->reader, &r->cfg);
        auto const& c = r->cfg;
        if (mxlIsDiscreteDataFormat(static_cast<int>(c.common.format))) mismatch = "source flow is not continuous (audio)";
        else if (static_cast<std::uint64_t>(c.common.grainRate.numerator) * rate.denominator != static_cast<std::uint64_t>(rate.numerator) * c.common.grainRate.denominator)
            mismatch = "source sample rate differs from the bundle's";
        else if (static_cast<std::uint64_t>(srcChannel) + static_cast<std::uint64_t>(count) > c.continuous.channelCount)
            mismatch = "source has " + std::to_string(c.continuous.channelCount) + " channel(s), slot needs [" + std::to_string(srcChannel) + ", " +
                       std::to_string(srcChannel + count) + ")";
        if (!mismatch.empty()) return nullptr;
        return r;
    }

    std::uint64_t Packer::slackFor(std::vector<PackRange> const& ranges) const
    {
        std::uint64_t commit = 0;
        for (auto const& r : ranges)
            if (r.rd) commit = std::max<std::uint64_t>(commit, std::max<std::uint32_t>(1, r.rd->cfg.common.maxCommitBatchSizeHint));
        // Commit batch duration of the slowest source, in ns, rounded up.
        std::uint64_t ns = commit == 0 ? 0
                                       : (commit * 1'000'000'000ULL * static_cast<std::uint64_t>(rate.denominator) + static_cast<std::uint64_t>(rate.numerator) - 1) /
                                             static_cast<std::uint64_t>(rate.numerator);
        ns += static_cast<std::uint64_t>(eng.opt.bundleMarginUs) * 1000ULL;
        if (eng.opt.bundleMaxSlackUs > 0) ns = std::min<std::uint64_t>(ns, static_cast<std::uint64_t>(eng.opt.bundleMaxSlackUs) * 1000ULL);
        return ns;
    }

    void Packer::maintain()
    {
        std::vector<std::shared_ptr<PackTable const>> drop;
        {
            std::lock_guard<std::mutex> g(_cfgMu);
            // Keep the last retired one: the driver can still hold the table it replaced.
            if (_retired.size() > 1) drop.assign(_retired.begin(), _retired.end() - 1);
            if (_retired.size() > 1) _retired.erase(_retired.begin(), _retired.end() - 1);
        }
        drop.clear(); // released here, on the monitor thread
        auto t = table();
        if (!t) return;
        auto n = std::make_shared<PackTable>(*t);
        bool changed = false;
        for (auto& r : n->ranges)
        {
            bool retry = !r.rd || r.rd->invalid.load(std::memory_order_relaxed);
            if (!retry) continue;
            std::string mm;
            auto rd = openSource(r.srcFlowId, r.srcChannel, r.count, mm);
            if (rd || mm != r.mismatch || (r.rd && !rd))
            {
                if (rd) LOGI("bundle %d: slot %d source %s %s", bundleId, r.slot, r.srcFlowId.c_str(), r.rd ? "reopened (recreated)" : "opened");
                else if (!mm.empty() && mm != r.mismatch) LOGW("bundle %d: slot %d source %s: %s", bundleId, r.slot, r.srcFlowId.c_str(), mm.c_str());
                r.rd = rd;
                r.mismatch = mm;
                r.ctr->setState(rd ? SlotState::Ok : (mm.empty() ? SlotState::Absent : SlotState::Mismatch));
                changed = true;
            }
        }
        if (!changed) return;
        n->slackNs = slackFor(n->ranges);
        publish(n);
    }

    std::uint64_t Packer::nextDueNs()
    {
        // Racy read for the initiator's wait computation only.
        if (_next == 0) return 0;
        return mxlIndexToTimestamp(&rate, _next);
    }

    void Packer::beginBatch(std::uint64_t now)
    {
        {
            std::lock_guard<std::mutex> g(_cfgMu);
            if (_latest != _cur)
            {
                if (_cur) _retired.push_back(_cur);
                _cur = _latest;
            }
        }
        if (_lastCommitted == MXL_UNDEFINED_INDEX)
            _next = (mxlTimestampToIndex(&rate, now) / batch + 1) * batch;
        else
            _next = _lastCommitted + batch;
        if (now > mxlIndexToTimestamp(&rate, _next) + kMaxBehindNs)
        {
            auto cur = mxlTimestampToIndex(&rate, now) / batch * batch;
            if (cur > _next)
            {
                skipped += (cur - _next) / batch;
                _next = cur;
            }
        }
        _deadline = mxlIndexToTimestamp(&rate, _next) + (_cur ? _cur->slackNs : 0);
        auto st = mxlFlowWriterOpenSamples(writer, _next, batch, &_out);
        if (st != MXL_STATUS_OK)
        {
            // Only possible if someone else writes the bundle flow ahead of us: skip forward.
            ++writeErrors;
            _lastCommitted = _next;
            return;
        }
        _filled.assign(_cur ? _cur->ranges.size() : 0, 0);
        // Ranges without a usable source are silence right away: they never hold the batch.
        if (_cur)
            for (std::size_t k = 0; k < _cur->ranges.size(); ++k)
            {
                auto const& r = _cur->ranges[k];
                if (!r.rd || r.rd->invalid.load(std::memory_order_relaxed)) _filled[k] = 2;
            }
        _tmp.resize(_out.base.fragments[0].size + _out.base.fragments[1].size);
        _open = true;
    }

    // Tries to copy range k for the open batch; timeoutNs > 0 blocks (futex) up to that long.
    // Returns true when the range is settled (data copied, or silence decided).
    bool Packer::pollRange(std::size_t k, std::uint64_t timeoutNs)
    {
        auto const& r = _cur->ranges[k];
        mxlWrappedMultiBufferSlice s;
        auto st = timeoutNs ? mxlFlowReaderGetSamples(r.rd->reader, _next, batch, timeoutNs, &s) : mxlFlowReaderGetSamplesNonBlocking(r.rd->reader, _next, batch, &s);
        if (st == MXL_STATUS_OK)
        {
            if (sliceBytes(s) != _tmp.size())
            {
                _filled[k] = 2; // sample word size differs: cannot happen with float32 flows
                r.ctr->setState(SlotState::Mismatch);
                return true;
            }
            for (int c = 0; c < r.count; ++c)
            {
                gatherChannel(s, static_cast<std::size_t>(r.srcChannel + c), _tmp.data());
                scatterChannel(_out, static_cast<std::size_t>(r.slot + c), _tmp.data());
            }
            _filled[k] = 1;
            r.ctr->lastIndex.store(_next, std::memory_order_relaxed);
            r.ctr->setState(SlotState::Ok);
            return true;
        }
        if (st == MXL_ERR_OUT_OF_RANGE_TOO_EARLY || st == MXL_ERR_TIMEOUT || st == MXL_ERR_INTERRUPTED) return false;
        if (st == MXL_ERR_FLOW_INVALID)
        {
            r.rd->invalid = true; // recreated by its producer: the monitor reopens it by flow id
            r.ctr->setState(SlotState::Invalid);
        }
        _filled[k] = 2; // TOO_LATE (we are behind the source's history) or a read error: silence
        return true;
    }

    void Packer::finishBatch(std::uint64_t now)
    {
        if (_cur)
        {
            for (std::size_t k = 0; k < _cur->ranges.size(); ++k)
            {
                if (_filled[k] == 1) continue;
                auto const& r = _cur->ranges[k];
                if (_filled[k] == 0)
                {
                    ++r.ctr->late;
                    r.ctr->setState(SlotState::Late);
                }
                ++r.ctr->silence;
                for (int c = 0; c < r.count; ++c) zeroChannel(_out, static_cast<std::size_t>(r.slot + c));
            }
            for (std::uint32_t c = 0; c < channels; ++c)
                if (c >= _cur->covered.size() || !_cur->covered[c]) zeroChannel(_out, c);
        }
        else
            for (std::uint32_t c = 0; c < channels; ++c) zeroChannel(_out, c);
        if (mxlFlowWriterCommitSamples(writer) != MXL_STATUS_OK) ++writeErrors;
        commitLag.add(static_cast<std::int64_t>(now) - static_cast<std::int64_t>(mxlIndexToTimestamp(&rate, _next)));
        _lastCommitted = _next;
        _open = false;
        ++units;
        lastActivityNs.store(now, std::memory_order_relaxed);
    }

    // One bounded step of the packer. Busy: never waits (the caller spins). Hybrid: sleeps until the
    // batch is due minus --spin-us, spins until due plus --spin-us, then waits on the late sources'
    // futex until the deadline. Blocking: futex waits only.
    void Packer::driveOnce(Progress mode)
    {
        std::unique_lock<std::mutex> lk(_driveMu, std::try_to_lock);
        if (!lk.owns_lock()) return;
        auto now = mxlGetTime();
        if (!_open)
        {
            beginBatch(now);
            if (!_open) return;
        }
        auto const due = mxlIndexToTimestamp(&rate, _next);
        auto const spin = static_cast<std::uint64_t>(eng.opt.spinUs) * 1000ULL;
        if (mode == Progress::Hybrid && now + spin < due)
        {
            lk.unlock();
            sleepUntilTai(std::min<std::uint64_t>(due - spin, now + kMaxWaitNs));
            return;
        }
        bool all = true;
        for (std::size_t k = 0; k < _filled.size(); ++k)
            if (_filled[k] == 0 && !pollRange(k, 0)) all = false;
        now = mxlGetTime();
        if (all || now >= _deadline)
        {
            finishBatch(now);
            return;
        }
        if (mode == Progress::Busy) return;
        if (mode == Progress::Hybrid && now < due + spin) return; // spin window
        for (std::size_t k = 0; k < _filled.size(); ++k)
            if (_filled[k] == 0)
            {
                pollRange(k, std::min(_deadline - now, kMaxWaitNs));
                break;
            }
    }

    void Packer::start()
    {
        th = std::thread([this] { threadMain(); });
    }

    void Packer::threadMain()
    {
        tuneDataThread(eng.opt.rtPriority);
        tid = currentTid();
        while (!stop)
        {
            if (adopted.load(std::memory_order_relaxed))
            {
                std::this_thread::sleep_for(std::chrono::milliseconds(5));
                continue;
            }
            auto const before = units.load(std::memory_order_relaxed);
            driveOnce(eng.opt.progress);
            if (units.load(std::memory_order_relaxed) == before && eng.opt.progress != Progress::Blocking) cpuRelax();
        }
    }

    std::string Packer::json()
    {
        auto t = table();
        std::string slots = "[";
        if (t)
        {
            bool first = true;
            for (auto const& r : t->ranges)
            {
                if (!first) slots += ",";
                first = false;
                auto li = r.ctr->lastIndex.load(std::memory_order_relaxed);
                slots += json::Obj()
                             .add("slot", r.slot)
                             .add("count", r.count)
                             .add("flow_id", r.srcFlowId)
                             .add("src_channel", r.srcChannel)
                             .add("state", toString(static_cast<SlotState>(r.ctr->state.load(std::memory_order_relaxed))))
                             .raw("detail", r.mismatch.empty() ? "null" : json::quote(r.mismatch))
                             .add("commit_batch", static_cast<unsigned long>(r.rd ? r.rd->cfg.common.maxCommitBatchSizeHint : 0))
                             .add("late", static_cast<unsigned long long>(r.ctr->late.load()))
                             .add("silence", static_cast<unsigned long long>(r.ctr->silence.load()))
                             .raw("last_index", li == MXL_UNDEFINED_INDEX ? "null" : std::to_string(li))
                             .str();
            }
        }
        slots += "]";
        return json::Obj()
            .add("bundle_id", bundleId)
            .add("role", "pack")
            .add("flow_id", flowId)
            .add("channels", static_cast<unsigned long>(channels))
            .add("batch", static_cast<unsigned long>(batch))
            .add("slack_us", static_cast<unsigned long long>(t ? t->slackNs / 1000 : 0))
            .add("driver", adopted ? "initiator" : "thread")
            .raw("slots", slots)
            .add("units", static_cast<unsigned long long>(units.load()))
            .add("skipped", static_cast<unsigned long long>(skipped.load()))
            .add("write_errors", static_cast<unsigned long long>(writeErrors.load()))
            .raw("commit_lag_us", commitLag.json())
            .raw("thread", threadJson(tid))
            .add("last_activity_ns", static_cast<unsigned long long>(lastActivityNs.load()))
            .str();
    }

    // ───────────────────────────── Unpacker ─────────────────────────────

    std::shared_ptr<UnpackTable const> Unpacker::table()
    {
        std::lock_guard<std::mutex> g(_cfgMu);
        return _latest;
    }

    void Unpacker::publish(std::shared_ptr<UnpackTable const> t)
    {
        std::lock_guard<std::mutex> g(_cfgMu);
        if (_latest) _retired.push_back(_latest);
        _latest = std::move(t);
    }

    void Unpacker::maintain()
    {
        std::vector<std::shared_ptr<UnpackTable const>> drop;
        std::lock_guard<std::mutex> g(_cfgMu);
        if (_retired.size() > 1)
        {
            drop.assign(_retired.begin(), _retired.end() - 1);
            _retired.erase(_retired.begin(), _retired.end() - 1);
        }
    }

    void Unpacker::onBatch(std::uint64_t head, std::size_t count, mxlMutableWrappedMultiBufferSlice const& in)
    {
        std::lock_guard<std::mutex> lk(_driveMu);
        {
            std::lock_guard<std::mutex> g(_cfgMu);
            if (_latest != _cur)
            {
                if (_cur) _retired.push_back(_cur);
                _cur = _latest;
            }
        }
        ++units;
        lastActivityNs.store(mxlGetTime(), std::memory_order_relaxed);
        if (!_cur || _cur->ranges.empty() || count == 0) return;
        mxlWrappedMultiBufferSlice src;
        std::memcpy(&src, &in, sizeof src);
        std::size_t const bytes = sliceBytes(src);
        if (_tmp.size() < bytes) _tmp.resize(bytes);
        std::size_t const ws = bytes / count; // bytes per sample of one channel
        for (std::size_t j = 0; j < _cur->outs.size(); ++j)
        {
            auto& o = *_cur->outs[j];
            std::lock_guard<std::mutex> wl(o.wmu);
            bool const defined = o.lastIndex != MXL_UNDEFINED_INDEX;
            if (o.owner != this)
            {
                // Live move: take the out flow over at the first batch contiguous with (or already
                // covered by) what the current owner wrote; never leave a gap.
                if (o.candidate != this) continue;
                // Ahead with a gap: wait for the owner to catch up. Behind or level: take over now and
                // write from the owner's last index on (the batches it already wrote are skipped).
                if (defined && head - count > o.lastIndex) continue;
                o.owner = this;
                o.candidate = nullptr;
                o.switchedAt = defined ? o.lastIndex : head - count;
                o.switchedToBundle = bundleId;
                for (auto const& r : _cur->ranges)
                    if (r.out.get() == &o) o.switchedToSlot = r.slot;
            }
            if (defined && head <= o.lastIndex) continue; // already written (resent batch, or the old owner was first)
            // Skip the part of the batch the previous owner already wrote (batches of other sizes).
            std::size_t skip = (defined && head - count < o.lastIndex) ? static_cast<std::size_t>(o.lastIndex - (head - count)) : 0;
            mxlMutableWrappedMultiBufferSlice os;
            if (mxlFlowWriterOpenSamples(o.writer, head, count - skip, &os) != MXL_STATUS_OK ||
                (os.base.fragments[0].size + os.base.fragments[1].size) != (count - skip) * ws)
            {
                ++writeErrors;
                continue;
            }
            // A gap in the replica (missed batches): the MXL writer zeroes the skipped samples at
            // commit; count it as silence on the slots of this out flow.
            std::uint64_t gapBatches = 0;
            if (defined && head - count > o.lastIndex)
                gapBatches = (head - count - o.lastIndex + (batch ? batch : 1) - 1) / (batch ? batch : 1);
            for (auto const& r : _cur->ranges)
            {
                if (r.out.get() != &o) continue;
                for (int c = 0; c < r.count; ++c)
                {
                    gatherChannel(src, static_cast<std::size_t>(r.slot + c), _tmp.data());
                    scatterChannel(os, static_cast<std::size_t>(r.outChannel + c), _tmp.data() + skip * ws);
                }
                if (gapBatches) r.ctr->silence += gapBatches;
                r.ctr->lastIndex.store(head, std::memory_order_relaxed);
            }
            auto const& cov = _cur->covered[j];
            for (std::size_t c = 0; c < o.cfg.continuous.channelCount; ++c)
                if (c >= cov.size() || !cov[c]) zeroChannel(os, c);
            if (mxlFlowWriterCommitSamples(o.writer) != MXL_STATUS_OK) ++writeErrors;
            o.lastIndex = head;
        }
    }

    std::string Unpacker::json()
    {
        auto t = table();
        std::string slots = "[";
        if (t)
        {
            bool first = true;
            for (auto const& r : t->ranges)
            {
                if (!first) slots += ",";
                first = false;
                auto li = r.ctr->lastIndex.load(std::memory_order_relaxed);
                char const* writing;
                {
                    std::lock_guard<std::mutex> wl(r.out->wmu);
                    writing = r.out->owner == this ? "yes" : (r.out->candidate == this ? "moving_in" : "no");
                }
                slots += json::Obj()
                             .add("slot", r.slot)
                             .add("count", r.count)
                             .add("flow_id", r.out->flowId)
                             .add("out_channel", r.outChannel)
                             .add("writing", writing)
                             .add("late", 0)
                             .add("silence", static_cast<unsigned long long>(r.ctr->silence.load()))
                             .raw("last_index", li == MXL_UNDEFINED_INDEX ? "null" : std::to_string(li))
                             .str();
            }
        }
        slots += "]";
        return json::Obj()
            .add("bundle_id", bundleId)
            .add("role", "unpack")
            .add("flow_id", flowId)
            .add("channels", static_cast<unsigned long>(channels))
            .add("batch", static_cast<unsigned long>(batch))
            .raw("slots", slots)
            .add("units", static_cast<unsigned long long>(units.load()))
            .add("write_errors", static_cast<unsigned long long>(writeErrors.load()))
            .add("last_activity_ns", static_cast<unsigned long long>(lastActivityNs.load()))
            .str();
    }
}
