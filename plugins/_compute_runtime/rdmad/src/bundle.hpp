// bobi-rdmad audio bundles (PROTOCOL.md « Audio bundles »): a packer on the source node copies the
// channels of several small audio flows into ONE wide flow (the bundle), which is replicated like
// any flow; an unpacker on the destination node splits the replica back into per-signal flows that
// carry the ORIGINAL flow ids.
//
// Tables are copy-on-write: control ops build a new table and publish it; the data thread adopts
// the latest table at a batch boundary, so a slot change never tears a batch and never touches
// the other slots. Replaced tables (and the readers/writers only they hold) are released by the
// engine monitor thread, never by a data thread.
#pragma once

#include "engine.hpp"

namespace rdmad
{
    enum class SlotState { Ok, Absent, Late, Invalid, Mismatch };
    char const* toString(SlotState s);

    struct SlotCounters
    {
        std::atomic<std::uint64_t> late{0}, silence{0}, lastIndex{MXL_UNDEFINED_INDEX};
        std::atomic<int> state{static_cast<int>(SlotState::Absent)};
        std::atomic<std::uint64_t> stateSinceNs{0};
        void setState(SlotState s);
    };

    struct SourceReader
    {
        mxlInstance inst = nullptr;
        mxlFlowReader reader = nullptr;
        mxlFlowConfigInfo cfg{};
        std::atomic<bool> invalid{false}; // set by the data thread on MXL_ERR_FLOW_INVALID
        ~SourceReader();
    };

    struct PackRange
    {
        int slot = 0, count = 0, srcChannel = 0;
        std::string srcFlowId;
        std::shared_ptr<SourceReader> rd; // null: source absent (the monitor retries)
        std::string mismatch;             // non-empty: source exists but cannot feed this range
        std::shared_ptr<SlotCounters> ctr;
    };

    struct PackTable
    {
        std::vector<PackRange> ranges;     // sorted by slot, disjoint
        std::vector<char> covered;         // per bundle channel
        std::uint64_t slackNs = 0;
    };

    struct Packer
    {
        Engine& eng;
        int bundleId;
        std::string flowId, signature;
        mxlFlowWriter writer = nullptr;
        mxlFlowConfigInfo cfg{};
        std::uint32_t channels = 0, batch = 0;
        mxlRational rate{48000, 1};
        std::atomic<bool> stop{false}, adopted{false};
        std::atomic<std::uint64_t> units{0}, skipped{0}, lastActivityNs{0}, writeErrors{0};
        std::atomic<int> tid{0};
        Histo commitLag; // TAI time of the bundle commit - TAI end time of the batch
        std::thread th;

        Packer(Engine& e, int id) : eng(e), bundleId(id) {}
        ~Packer();

        // Control side (Engine::_bundleOpMu held by the caller).
        std::shared_ptr<PackTable const> table();
        void publish(std::shared_ptr<PackTable const> t);
        std::shared_ptr<SourceReader> openSource(std::string const& flowId, int srcChannel, int count, std::string& mismatch);
        std::uint64_t slackFor(std::vector<PackRange> const& ranges) const;
        void maintain();          // monitor thread, ~1 s: reopen absent/invalid sources, free retired tables
        std::string json();

        // Data side.
        void start();             // own driver thread (parks while an initiator drives)
        void driveOnce(Progress mode);
        std::uint64_t nextDueNs();// TAI end time of the batch being built (0 when unknown)

    private:
        void threadMain();
        void beginBatch(std::uint64_t now);
        bool pollRange(std::size_t k, std::uint64_t timeoutNs);
        void finishBatch(std::uint64_t now);

        std::mutex _cfgMu;
        std::shared_ptr<PackTable const> _latest;
        std::vector<std::shared_ptr<PackTable const>> _retired;

        std::mutex _driveMu;
        std::shared_ptr<PackTable const> _cur;
        bool _open = false;
        std::uint64_t _next = 0, _lastCommitted = MXL_UNDEFINED_INDEX, _deadline = 0;
        std::vector<char> _filled;
        mxlMutableWrappedMultiBufferSlice _out{};
        std::vector<std::uint8_t> _tmp;
    };

    // A per-signal flow written on the destination. Normally ONE unpacker writes it (`owner`).
    // During `unbundle.out.move` a second unpacker is the `candidate`: it takes ownership at the
    // first batch of its own that is contiguous with what the owner already wrote, so every index of
    // the out flow is written exactly once (README « Live compaction »).
    struct OutFlow
    {
        mxlInstance inst = nullptr;
        mxlFlowWriter writer = nullptr;
        mxlFlowConfigInfo cfg{};
        std::string flowId;
        std::mutex wmu;                                   // held by the data thread writing it
        std::uint64_t lastIndex = MXL_UNDEFINED_INDEX;    // guarded by wmu
        Unpacker* owner = nullptr;                        // guarded by wmu
        Unpacker* candidate = nullptr;                    // guarded by wmu
        std::uint64_t switchedAt = MXL_UNDEFINED_INDEX;   // guarded by wmu: first index written by the new owner
        int switchedToBundle = -1, switchedToSlot = -1;   // guarded by wmu
        ~OutFlow();
    };

    struct UnpackRange
    {
        int slot = 0, count = 0, outChannel = 0;
        std::shared_ptr<OutFlow> out;
        std::shared_ptr<SlotCounters> ctr;
    };

    struct UnpackTable
    {
        std::vector<UnpackRange> ranges;               // sorted by slot, disjoint
        std::vector<std::shared_ptr<OutFlow>> outs;    // distinct out flows
        std::vector<std::vector<char>> covered;        // per out flow, per out channel
    };

    struct Unpacker
    {
        Engine& eng;
        int bundleId;
        std::string flowId;
        std::uint32_t channels = 0, batch = 0;
        mxlRational rate{48000, 1};
        std::atomic<std::uint64_t> units{0}, lastActivityNs{0}, writeErrors{0};

        Unpacker(Engine& e, int id) : eng(e), bundleId(id) {}

        std::shared_ptr<UnpackTable const> table();
        void publish(std::shared_ptr<UnpackTable const> t);
        void maintain();
        std::string json();

        // Target thread of the replica bundle: [head - count, head) just landed and was committed.
        void onBatch(std::uint64_t head, std::size_t count, mxlMutableWrappedMultiBufferSlice const& in);

    private:
        std::mutex _cfgMu;
        std::shared_ptr<UnpackTable const> _latest;
        std::vector<std::shared_ptr<UnpackTable const>> _retired;
        std::mutex _driveMu;
        std::shared_ptr<UnpackTable const> _cur;
        std::vector<std::uint8_t> _tmp;
    };

    // Byte copies between wrapped multi-buffer slices (each channel = up to two fragments).
    std::size_t sliceBytes(mxlWrappedMultiBufferSlice const& s);
    void gatherChannel(mxlWrappedMultiBufferSlice const& s, std::size_t ch, std::uint8_t* dst);
    void scatterChannel(mxlMutableWrappedMultiBufferSlice const& s, std::size_t ch, std::uint8_t const* src);
    void zeroChannel(mxlMutableWrappedMultiBufferSlice const& s, std::size_t ch);
}
