// bobi-rdmad: control ops of the audio bundles (PROTOCOL.md « Audio bundles »).
#include <algorithm>
#include <cstring>
#include <mxl/time.h>
#include "bundle.hpp"
#include "log.hpp"

namespace rdmad
{
    namespace
    {
        std::string err(char const* code, std::string const& detail)
        {
            return json::Obj().add("ok", false).add("error", code).add("detail", detail).str();
        }

        std::string lower(std::string s)
        {
            std::transform(s.begin(), s.end(), s.begin(), [](unsigned char c) { return std::tolower(c); });
            return s;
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

        // Optional integer field with a default.
        bool optInt(json::Value const& req, char const* key, long def, long& out)
        {
            auto v = req.get(key);
            if (!v || v->isNull())
            {
                out = def;
                return true;
            }
            return intField(req, key, out);
        }

        bool optObject(json::Value const& req, char const* key, std::string& out)
        {
            auto v = req.get(key);
            if (!v || v->isNull())
            {
                out.clear();
                return true;
            }
            if (!v->isObject()) return false;
            out = json::dump(*v);
            return true;
        }

        bool overlaps(int a, int na, int b, int nb) { return a < b + nb && b < a + na; }

        bool sameRate(mxlRational a, mxlRational b)
        {
            return static_cast<std::uint64_t>(a.numerator) * b.denominator == static_cast<std::uint64_t>(b.numerator) * a.denominator;
        }

        void finishPackTable(PackTable& t, std::uint32_t channels)
        {
            std::sort(t.ranges.begin(), t.ranges.end(), [](auto const& x, auto const& y) { return x.slot < y.slot; });
            t.covered.assign(channels, 0);
            for (auto const& r : t.ranges)
                for (int c = 0; c < r.count; ++c) t.covered[static_cast<std::size_t>(r.slot + c)] = 1;
        }

        void finishUnpackTable(UnpackTable& t)
        {
            std::sort(t.ranges.begin(), t.ranges.end(), [](auto const& x, auto const& y) { return x.slot < y.slot; });
            t.outs.clear();
            t.covered.clear();
            for (auto const& r : t.ranges)
            {
                auto it = std::find(t.outs.begin(), t.outs.end(), r.out);
                std::size_t j = static_cast<std::size_t>(it - t.outs.begin());
                if (it == t.outs.end())
                {
                    t.outs.push_back(r.out);
                    t.covered.emplace_back(r.out->cfg.continuous.channelCount, 0);
                }
                for (int c = 0; c < r.count; ++c) t.covered[j][static_cast<std::size_t>(r.outChannel + c)] = 1;
            }
        }

        // Common fields of slot ops: bundle range [slot, slot + count) inside the bundle.
        std::string slotRange(json::Value const& req, std::uint32_t channels, long& slot, long& count)
        {
            if (!intField(req, "slot", slot) || !intField(req, "count", count)) return "slot and count (integers) are required";
            if (slot < 0 || count < 1 || static_cast<unsigned long>(slot + count) > channels)
                return "slot range [" + std::to_string(slot) + ", " + std::to_string(slot + count) + ") is outside the bundle's " + std::to_string(channels) +
                       " channels";
            return {};
        }
    }

    // ── source side ──

    std::string Engine::opBundleAdd(json::Value const& req)
    {
        long id = 0;
        if (!intField(req, "bundle_id", id)) return err("bad_request", "bundle_id (integer) is required");
        auto flowId = lower(str(req, "flow_id"));
        if (flowId.empty()) return err("bad_request", "flow_id (string) is required");
        auto fd = req.get("flow_def");
        if (!fd || !fd->isObject()) return err("bad_request", "flow_def (object) is required");
        auto fid = fd->get("id");
        if (!fid || !fid->isString() || lower(fid->str) != flowId) return err("bad_request", "flow_def.id does not match flow_id");
        std::string flowOptions;
        if (!optObject(req, "flow_options", flowOptions)) return err("bad_request", "flow_options must be an object or null");
        auto flowDef = json::dump(*fd);
        auto sig = flowId + "|" + flowDef + "|" + flowOptions;

        std::lock_guard<std::mutex> op(_bundleOpMu);
        {
            std::lock_guard<std::mutex> g(_mu);
            if (_shuttingDown) return err("shutting_down", "daemon is draining");
            if (auto it = _packers.find(static_cast<int>(id)); it != _packers.end())
            {
                if (it->second->signature != sig) return err("exists", "bundle " + std::to_string(id) + " exists with other parameters");
                return json::Obj().add("ok", true).add("existing", true).add("channels", static_cast<unsigned long>(it->second->channels)).str();
            }
            for (auto const& [_, p] : _packers)
                if (p->flowId == flowId) return err("exists", "flow " + flowId + " is already packed by bundle " + std::to_string(p->bundleId));
        }
        auto p = std::make_shared<Packer>(*this, static_cast<int>(id));
        p->flowId = flowId;
        p->signature = sig;
        bool created = false;
        auto st = mxlCreateFlowWriter(_inst, flowDef.c_str(), flowOptions.empty() ? nullptr : flowOptions.c_str(), &p->writer, &p->cfg, &created);
        if (st != MXL_STATUS_OK)
        {
            p->writer = nullptr;
            return err("flow_open_failed", "mxlCreateFlowWriter failed with status " + std::to_string(static_cast<int>(st)));
        }
        if (mxlIsDiscreteDataFormat(static_cast<int>(p->cfg.common.format))) return err("bad_request", "a bundle must be a continuous (audio) flow");
        p->channels = p->cfg.continuous.channelCount;
        p->batch = std::max<std::uint32_t>(1, p->cfg.common.maxSyncBatchSizeHint);
        p->rate = p->cfg.common.grainRate;
        auto t = std::make_shared<PackTable>();
        finishPackTable(*t, p->channels);
        t->slackNs = p->slackFor(t->ranges);
        p->publish(t);
        p->start();
        {
            std::lock_guard<std::mutex> g(_mu);
            _packers[p->bundleId] = p;
            if (opt.packInInitiator)
                if (auto it = _inits.find(flowId); it != _inits.end() && !it->second->destroying) it->second->setPacker(p);
        }
        LOGI("bundle %d (pack) created: flow %s %s, %u ch, batch %u", p->bundleId, flowId.c_str(), created ? "created" : "reused", p->channels, p->batch);
        return json::Obj().add("ok", true).add("channels", static_cast<unsigned long>(p->channels)).add("batch", static_cast<unsigned long>(p->batch)).add("created", created).str();
    }

    std::string Engine::opBundleSlotSet(json::Value const& req)
    {
        long id = 0, slot = 0, count = 0, srcCh = 0;
        if (!intField(req, "bundle_id", id)) return err("bad_request", "bundle_id (integer) is required");
        auto src = lower(str(req, "src_flow_id"));
        if (src.empty()) return err("bad_request", "src_flow_id (string) is required");
        if (!optInt(req, "src_channel", 0, srcCh) || srcCh < 0) return err("bad_request", "src_channel must be an integer >= 0");
        std::lock_guard<std::mutex> op(_bundleOpMu);
        std::shared_ptr<Packer> p;
        {
            std::lock_guard<std::mutex> g(_mu);
            if (auto it = _packers.find(static_cast<int>(id)); it != _packers.end()) p = it->second;
        }
        if (!p) return err("unknown_link", "no bundle " + std::to_string(id) + " (pack) on this daemon");
        if (auto e = slotRange(req, p->channels, slot, count); !e.empty()) return err("bad_request", e);
        auto t = p->table();
        auto n = std::make_shared<PackTable>();
        bool replaced = false;
        for (auto const& r : t->ranges)
        {
            if (r.slot == slot && r.count == count)
            {
                if (r.srcFlowId == src && r.srcChannel == srcCh)
                    return json::Obj()
                        .add("ok", true)
                        .add("existing", true)
                        .add("state", toString(static_cast<SlotState>(r.ctr->state.load())))
                        .str();
                replaced = true; // same slot range, new source: switched at the next batch
                continue;
            }
            if (overlaps(r.slot, r.count, static_cast<int>(slot), static_cast<int>(count)))
                return err("exists", "slots [" + std::to_string(r.slot) + ", " + std::to_string(r.slot + r.count) + ") of bundle " + std::to_string(id) +
                                         " are taken by " + r.srcFlowId);
            n->ranges.push_back(r);
        }
        PackRange nr;
        nr.slot = static_cast<int>(slot);
        nr.count = static_cast<int>(count);
        nr.srcChannel = static_cast<int>(srcCh);
        nr.srcFlowId = src;
        nr.ctr = std::make_shared<SlotCounters>();
        nr.rd = p->openSource(src, nr.srcChannel, nr.count, nr.mismatch);
        nr.ctr->setState(nr.rd ? SlotState::Ok : (nr.mismatch.empty() ? SlotState::Absent : SlotState::Mismatch));
        if (!nr.mismatch.empty()) LOGW("bundle %d: slot %ld source %s: %s", p->bundleId, slot, src.c_str(), nr.mismatch.c_str());
        auto state = toString(static_cast<SlotState>(nr.ctr->state.load()));
        n->ranges.push_back(std::move(nr));
        finishPackTable(*n, p->channels);
        n->slackNs = p->slackFor(n->ranges);
        p->publish(n);
        LOGI("bundle %d: slots [%ld, %ld) <- %s ch %ld (%s)%s, slack %llu us", p->bundleId, slot, slot + count, src.c_str(), srcCh, state,
            replaced ? " replacing the previous source" : "", static_cast<unsigned long long>(n->slackNs / 1000));
        return json::Obj().add("ok", true).add("state", state).add("slack_us", static_cast<unsigned long long>(n->slackNs / 1000)).str();
    }

    std::string Engine::opBundleSlotClear(json::Value const& req)
    {
        long id = 0, slot = 0, count = 0;
        if (!intField(req, "bundle_id", id)) return err("bad_request", "bundle_id (integer) is required");
        std::lock_guard<std::mutex> op(_bundleOpMu);
        std::shared_ptr<Packer> p;
        {
            std::lock_guard<std::mutex> g(_mu);
            if (auto it = _packers.find(static_cast<int>(id)); it != _packers.end()) p = it->second;
        }
        if (!p) return json::Obj().add("ok", true).add("absent", true).str();
        if (auto e = slotRange(req, p->channels, slot, count); !e.empty()) return err("bad_request", e);
        auto t = p->table();
        auto n = std::make_shared<PackTable>();
        int removed = 0;
        for (auto const& r : t->ranges)
        {
            bool inside = r.slot >= slot && r.slot + r.count <= slot + count;
            if (inside)
            {
                ++removed;
                continue;
            }
            if (overlaps(r.slot, r.count, static_cast<int>(slot), static_cast<int>(count)))
                return err("bad_request", "slots [" + std::to_string(r.slot) + ", " + std::to_string(r.slot + r.count) + ") are only partly inside the range");
            n->ranges.push_back(r);
        }
        if (!removed) return json::Obj().add("ok", true).add("absent", true).str();
        finishPackTable(*n, p->channels);
        n->slackNs = p->slackFor(n->ranges);
        p->publish(n);
        LOGI("bundle %d: slots [%ld, %ld) cleared (%d range(s)), slack %llu us", p->bundleId, slot, slot + count, removed,
            static_cast<unsigned long long>(n->slackNs / 1000));
        return json::Obj().add("ok", true).str();
    }

    std::string Engine::opBundleRemove(json::Value const& req)
    {
        long id = 0;
        if (!intField(req, "bundle_id", id)) return err("bad_request", "bundle_id (integer) is required");
        std::lock_guard<std::mutex> op(_bundleOpMu);
        std::shared_ptr<Packer> p;
        {
            std::lock_guard<std::mutex> g(_mu);
            auto it = _packers.find(static_cast<int>(id));
            if (it == _packers.end()) return json::Obj().add("ok", true).add("absent", true).str();
            p = it->second;
            _packers.erase(it);
            if (auto ii = _inits.find(p->flowId); ii != _inits.end() && ii->second->packer() == p) ii->second->setPacker(nullptr);
        }
        // The initiator thread may still be inside driveOnce(): stopping our own thread is enough,
        // the object (writer, readers) is released by the monitor once nobody holds it.
        p->stop = true;
        if (p->th.joinable()) p->th.join();
        {
            std::lock_guard<std::mutex> g(_mu);
            _deadPackers.push_back(p);
        }
        LOGI("bundle %d (pack) removed; flow %s kept", static_cast<int>(id), p->flowId.c_str());
        return json::Obj().add("ok", true).str();
    }

    // ── destination side ──

    std::string Engine::opUnbundleAdd(json::Value const& req)
    {
        long id = 0;
        if (!intField(req, "bundle_id", id)) return err("bad_request", "bundle_id (integer) is required");
        auto flowId = lower(str(req, "flow_id"));
        if (flowId.empty()) return err("bad_request", "flow_id (string) is required");
        std::lock_guard<std::mutex> op(_bundleOpMu);
        {
            std::lock_guard<std::mutex> g(_mu);
            if (_shuttingDown) return err("shutting_down", "daemon is draining");
            if (auto it = _unpackers.find(static_cast<int>(id)); it != _unpackers.end())
            {
                if (it->second->flowId != flowId) return err("exists", "bundle " + std::to_string(id) + " is unpacked from another flow");
                return json::Obj().add("ok", true).add("existing", true).str();
            }
        }
        mxlFlowReader rd = nullptr;
        if (mxlCreateFlowReader(_inst, flowId.c_str(), "", &rd) != MXL_STATUS_OK)
            return err("flow_open_failed", "replica bundle flow " + flowId + " not found (target.add first)");
        mxlFlowConfigInfo cfg;
        mxlFlowReaderGetConfigInfo(rd, &cfg);
        mxlReleaseFlowReader(_inst, rd);
        if (mxlIsDiscreteDataFormat(static_cast<int>(cfg.common.format))) return err("bad_request", "a bundle must be a continuous (audio) flow");
        auto u = std::make_shared<Unpacker>(*this, static_cast<int>(id));
        u->flowId = flowId;
        u->channels = cfg.continuous.channelCount;
        u->batch = std::max<std::uint32_t>(1, cfg.common.maxSyncBatchSizeHint);
        u->rate = cfg.common.grainRate;
        u->publish(std::make_shared<UnpackTable>());
        int attached = 0;
        {
            std::lock_guard<std::mutex> g(_mu);
            _unpackers[u->bundleId] = u;
            for (auto const& [_, l] : _links)
                if (l->role == Role::Target && l->flowId == flowId && l->tgt)
                {
                    l->tgt->setUnpacker(u);
                    ++attached;
                }
        }
        LOGI("bundle %d (unpack) created on flow %s, %u ch, batch %u, %d target(s)", u->bundleId, flowId.c_str(), u->channels, u->batch, attached);
        return json::Obj().add("ok", true).add("channels", static_cast<unsigned long>(u->channels)).add("batch", static_cast<unsigned long>(u->batch)).str();
    }

    std::string Engine::opUnbundleOutSet(json::Value const& req)
    {
        long id = 0, slot = 0, count = 0, outCh = 0;
        if (!intField(req, "bundle_id", id)) return err("bad_request", "bundle_id (integer) is required");
        auto outId = lower(str(req, "out_flow_id"));
        if (outId.empty()) return err("bad_request", "out_flow_id (string) is required");
        if (!optInt(req, "out_channel", 0, outCh) || outCh < 0) return err("bad_request", "out_channel must be an integer >= 0");
        std::string outOptions;
        if (!optObject(req, "out_flow_options", outOptions)) return err("bad_request", "out_flow_options must be an object or null");
        std::lock_guard<std::mutex> op(_bundleOpMu);
        std::shared_ptr<Unpacker> u;
        std::vector<std::shared_ptr<Unpacker>> others;
        {
            std::lock_guard<std::mutex> g(_mu);
            for (auto const& [bid, x] : _unpackers)
                if (bid == id) u = x;
                else others.push_back(x);
        }
        if (!u) return err("unknown_link", "no bundle " + std::to_string(id) + " (unpack) on this daemon");
        if (auto e = slotRange(req, u->channels, slot, count); !e.empty()) return err("bad_request", e);
        auto t = u->table();
        std::shared_ptr<OutFlow> out;
        for (auto const& r : t->ranges)
        {
            if (r.out->flowId == outId) out = r.out;
            if (r.slot == slot && r.count == count && r.out->flowId == outId && r.outChannel == outCh)
                return json::Obj().add("ok", true).add("existing", true).str();
            if (overlaps(r.slot, r.count, static_cast<int>(slot), static_cast<int>(count)))
                return err("exists", "slots [" + std::to_string(r.slot) + ", " + std::to_string(r.slot + r.count) + ") of bundle " + std::to_string(id) +
                                         " already feed " + r.out->flowId);
            if (r.out->flowId == outId && overlaps(r.outChannel, r.count, static_cast<int>(outCh), static_cast<int>(count)))
                return err("exists", "channels of out flow " + outId + " are already fed");
        }
        for (auto const& o : others)
            if (auto ot = o->table())
                for (auto const& r : ot->ranges)
                    if (r.out->flowId == outId)
                        return err("exists", "out flow " + outId + " is written by bundle " + std::to_string(o->bundleId) + " (use unbundle.out.move)");
        bool created = false;
        if (!out)
        {
            auto fd = req.get("out_flow_def");
            if (!fd || !fd->isObject()) return err("bad_request", "out_flow_def (object) is required");
            auto fid = fd->get("id");
            if (!fid || !fid->isString() || lower(fid->str) != outId) return err("bad_request", "out_flow_def.id does not match out_flow_id");
            if (outOptions.empty())
                outOptions = "{\"maxCommitBatchSizeHint\": " + std::to_string(u->batch) + ", \"maxSyncBatchSizeHint\": " + std::to_string(u->batch) + "}";
            out = std::make_shared<OutFlow>();
            out->inst = _inst;
            out->flowId = outId;
            auto def = json::dump(*fd);
            auto st = mxlCreateFlowWriter(_inst, def.c_str(), outOptions.c_str(), &out->writer, &out->cfg, &created);
            if (st != MXL_STATUS_OK)
            {
                out->writer = nullptr;
                return err("flow_open_failed", "mxlCreateFlowWriter(" + outId + ") failed with status " + std::to_string(static_cast<int>(st)));
            }
            if (mxlIsDiscreteDataFormat(static_cast<int>(out->cfg.common.format))) return err("bad_request", "out flow is not continuous (audio)");
            if (!sameRate(out->cfg.common.grainRate, u->rate)) return err("bad_request", "out flow sample rate differs from the bundle's");
            std::lock_guard<std::mutex> wl(out->wmu);
            out->owner = u.get();
        }
        if (static_cast<unsigned long>(outCh + count) > out->cfg.continuous.channelCount)
            return err("bad_request", "out flow " + outId + " has " + std::to_string(out->cfg.continuous.channelCount) + " channel(s)");
        auto n = std::make_shared<UnpackTable>(*t);
        UnpackRange nr;
        nr.slot = static_cast<int>(slot);
        nr.count = static_cast<int>(count);
        nr.outChannel = static_cast<int>(outCh);
        nr.out = out;
        nr.ctr = std::make_shared<SlotCounters>();
        nr.ctr->setState(SlotState::Ok);
        n->ranges.push_back(std::move(nr));
        finishUnpackTable(*n);
        u->publish(n);
        LOGI("bundle %d: slots [%ld, %ld) -> flow %s ch %ld (%s)", u->bundleId, slot, slot + count, outId.c_str(), outCh, created ? "created" : "reused");
        return json::Obj().add("ok", true).add("created", created).str();
    }

    std::string Engine::opUnbundleOutClear(json::Value const& req)
    {
        long id = 0, slot = 0, count = 0;
        if (!intField(req, "bundle_id", id)) return err("bad_request", "bundle_id (integer) is required");
        std::lock_guard<std::mutex> op(_bundleOpMu);
        std::shared_ptr<Unpacker> u;
        {
            std::lock_guard<std::mutex> g(_mu);
            if (auto it = _unpackers.find(static_cast<int>(id)); it != _unpackers.end()) u = it->second;
        }
        if (!u) return json::Obj().add("ok", true).add("absent", true).str();
        if (auto e = slotRange(req, u->channels, slot, count); !e.empty()) return err("bad_request", e);
        auto t = u->table();
        auto n = std::make_shared<UnpackTable>();
        int removed = 0;
        for (auto const& r : t->ranges)
        {
            if (r.slot >= slot && r.slot + r.count <= slot + count)
            {
                ++removed;
                continue;
            }
            if (overlaps(r.slot, r.count, static_cast<int>(slot), static_cast<int>(count)))
                return err("bad_request", "slots [" + std::to_string(r.slot) + ", " + std::to_string(r.slot + r.count) + ") are only partly inside the range");
            n->ranges.push_back(r);
        }
        if (!removed) return json::Obj().add("ok", true).add("absent", true).str();
        finishUnpackTable(*n);
        u->publish(n);
        LOGI("bundle %d: out slots [%ld, %ld) cleared (%d range(s))", u->bundleId, slot, slot + count, removed);
        return json::Obj().add("ok", true).str();
    }

    // Live compaction, make-before-break: the out flow fed by OLD/slot switches to NEW/to_slot at a
    // batch boundary where NEW's data is contiguous with what OLD already wrote (OutFlow::candidate).
    std::string Engine::opUnbundleOutMove(json::Value const& req)
    {
        long id = 0, slot = 0, count = 0, toId = 0, toSlot = 0;
        if (!intField(req, "bundle_id", id) || !intField(req, "to_bundle_id", toId)) return err("bad_request", "bundle_id and to_bundle_id (integers) are required");
        if (!intField(req, "to_slot", toSlot)) return err("bad_request", "to_slot (integer) is required");
        long waitMs = 2000;
        if (!optInt(req, "timeout_ms", 2000, waitMs) || waitMs < 1 || waitMs > 10000) return err("bad_request", "timeout_ms must be 1..10000");
        std::lock_guard<std::mutex> op(_bundleOpMu);
        std::shared_ptr<Unpacker> uo, un;
        {
            std::lock_guard<std::mutex> g(_mu);
            if (auto it = _unpackers.find(static_cast<int>(id)); it != _unpackers.end()) uo = it->second;
            if (auto it = _unpackers.find(static_cast<int>(toId)); it != _unpackers.end()) un = it->second;
        }
        if (!uo) return err("unknown_link", "no bundle " + std::to_string(id) + " (unpack) on this daemon");
        if (!un) return err("unknown_link", "no bundle " + std::to_string(toId) + " (unpack) on this daemon: unbundle.add first");
        if (id == toId) return err("bad_request", "to_bundle_id must differ from bundle_id");
        if (auto e = slotRange(req, uo->channels, slot, count); !e.empty()) return err("bad_request", e);
        if (toSlot < 0 || static_cast<unsigned long>(toSlot + count) > un->channels) return err("bad_request", "to_slot range is outside the target bundle");
        auto to = uo->table();
        auto tn = un->table();
        UnpackRange const* src = nullptr;
        for (auto const& r : to->ranges)
            if (r.slot == slot && r.count == count) src = &r;
        if (!src)
        {
            // Idempotence: already moved here?
            for (auto const& r : tn->ranges)
                if (r.slot == toSlot && r.count == count)
                {
                    std::lock_guard<std::mutex> wl(r.out->wmu);
                    if (r.out->owner == un.get() && r.out->switchedToBundle == un->bundleId && r.out->switchedToSlot == r.slot)
                        return json::Obj()
                            .add("ok", true)
                            .add("existing", true)
                            .add("out_flow_id", r.out->flowId)
                            .add("switched_at_index", static_cast<unsigned long long>(r.out->switchedAt))
                            .str();
                }
            return err("bad_request", "bundle " + std::to_string(id) + " has no out flow on slots [" + std::to_string(slot) + ", " + std::to_string(slot + count) + ")");
        }
        auto out = src->out;
        for (auto const& r : to->ranges)
            if (r.out == out && &r != src) return err("bad_request", "out flow " + out->flowId + " is fed by several slot ranges: move them by clearing and setting");
        for (auto const& r : tn->ranges)
            if (overlaps(r.slot, r.count, static_cast<int>(toSlot), static_cast<int>(count)))
                return err("exists", "slots [" + std::to_string(r.slot) + ", " + std::to_string(r.slot + r.count) + ") of bundle " + std::to_string(toId) +
                                         " already feed " + r.out->flowId);
        int const outCh = src->outChannel;
        {
            std::lock_guard<std::mutex> wl(out->wmu);
            out->candidate = un.get();
        }
        auto n = std::make_shared<UnpackTable>(*tn);
        UnpackRange nr;
        nr.slot = static_cast<int>(toSlot);
        nr.count = static_cast<int>(count);
        nr.outChannel = outCh;
        nr.out = out;
        nr.ctr = std::make_shared<SlotCounters>();
        nr.ctr->setState(SlotState::Ok);
        n->ranges.push_back(nr);
        finishUnpackTable(*n);
        un->publish(n);
        auto const deadline = Clock::now() + std::chrono::milliseconds(waitMs);
        bool switched = false;
        std::uint64_t at = MXL_UNDEFINED_INDEX;
        for (;;)
        {
            {
                std::lock_guard<std::mutex> wl(out->wmu);
                if (out->owner == un.get())
                {
                    switched = true;
                    at = out->switchedAt;
                }
                else if (Clock::now() >= deadline)
                    out->candidate = nullptr; // give up: OLD keeps writing, nothing changed
            }
            if (switched || Clock::now() >= deadline) break;
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        if (!switched)
        {
            un->publish(tn); // back to the table it had
            LOGW("bundle %d slot %ld -> bundle %d slot %ld: no contiguous data from the new bundle within %ld ms, not moved", static_cast<int>(id), slot,
                static_cast<int>(toId), toSlot, waitMs);
            return err("busy", "bundle " + std::to_string(toId) + " brought no data contiguous with bundle " + std::to_string(id) + " within " +
                                   std::to_string(waitMs) + " ms; nothing changed");
        }
        auto m = std::make_shared<UnpackTable>();
        for (auto const& r : to->ranges)
            if (r.out != out) m->ranges.push_back(r);
        finishUnpackTable(*m);
        uo->publish(m);
        LOGI("bundle %d slots [%ld, %ld) -> bundle %d slots [%ld, %ld): out flow %s switched at index %llu", static_cast<int>(id), slot, slot + count,
            static_cast<int>(toId), toSlot, toSlot + count, out->flowId.c_str(), static_cast<unsigned long long>(at));
        return json::Obj().add("ok", true).add("out_flow_id", out->flowId).add("switched_at_index", static_cast<unsigned long long>(at)).str();
    }

    std::string Engine::opUnbundleRemove(json::Value const& req)
    {
        long id = 0;
        if (!intField(req, "bundle_id", id)) return err("bad_request", "bundle_id (integer) is required");
        std::lock_guard<std::mutex> op(_bundleOpMu);
        std::shared_ptr<Unpacker> u;
        {
            std::lock_guard<std::mutex> g(_mu);
            auto it = _unpackers.find(static_cast<int>(id));
            if (it == _unpackers.end()) return json::Obj().add("ok", true).add("absent", true).str();
            u = it->second;
            _unpackers.erase(it);
            for (auto const& [_, l] : _links)
                if (l->role == Role::Target && l->tgt && l->tgt->unpacker() == u) l->tgt->setUnpacker(nullptr);
            _deadUnpackers.push_back(u);
        }
        LOGI("bundle %d (unpack) removed", static_cast<int>(id));
        return json::Obj().add("ok", true).str();
    }

    // Caller holds _mu (lock order: _mu, then a table's or out flow's own mutex).
    std::string Engine::bundlesJsonLocked()
    {
        std::vector<std::shared_ptr<Packer>> ps;
        std::vector<std::shared_ptr<Unpacker>> us;
        for (auto const& [_, p] : _packers) ps.push_back(p);
        for (auto const& [_, u] : _unpackers) us.push_back(u);
        std::string a = "[";
        bool first = true;
        for (auto const& p : ps)
        {
            if (!first) a += ",";
            first = false;
            a += p->json();
        }
        for (auto const& u : us)
        {
            if (!first) a += ",";
            first = false;
            a += u->json();
        }
        return a + "]";
    }

    void Engine::maintainBundles()
    {
        std::lock_guard<std::mutex> op(_bundleOpMu);
        std::vector<std::shared_ptr<Packer>> ps;
        std::vector<std::shared_ptr<Unpacker>> us;
        std::vector<std::shared_ptr<Packer>> deadP;
        std::vector<std::shared_ptr<Unpacker>> deadU;
        {
            std::lock_guard<std::mutex> g(_mu);
            for (auto const& [_, p] : _packers) ps.push_back(p);
            for (auto const& [_, u] : _unpackers) us.push_back(u);
            // Released once no data thread holds them any more (initiator/target threads copy the pointer per loop).
            for (auto it = _deadPackers.begin(); it != _deadPackers.end();)
                if (it->use_count() == 1)
                {
                    deadP.push_back(*it);
                    it = _deadPackers.erase(it);
                }
                else
                    ++it;
            for (auto it = _deadUnpackers.begin(); it != _deadUnpackers.end();)
                if (it->use_count() == 1)
                {
                    deadU.push_back(*it);
                    it = _deadUnpackers.erase(it);
                }
                else
                    ++it;
        }
        for (auto const& p : ps) p->maintain();
        for (auto const& u : us) u->maintain();
        deadP.clear();
        deadU.clear();
    }

    void Engine::stopBundles()
    {
        std::lock_guard<std::mutex> op(_bundleOpMu);
        std::vector<std::shared_ptr<Packer>> ps;
        {
            std::lock_guard<std::mutex> g(_mu);
            for (auto const& [_, p] : _packers) ps.push_back(p);
            _packers.clear();
            _unpackers.clear();
            _deadPackers.clear();
            _deadUnpackers.clear();
            for (auto const& [_, ini] : _inits) ini->setPacker(nullptr);
        }
        for (auto& p : ps)
        {
            p->stop = true;
            if (p->th.joinable()) p->th.join();
        }
        LOGI("bundles stopped (%zu packer(s))", ps.size());
    }
}
