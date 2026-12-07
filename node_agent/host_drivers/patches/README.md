# Blackmagic Desktop Video on PREEMPT_RT — unofficial fix

Desktop Video 16.4a1 and 16.5a1 install and load on a PREEMPT_RT kernel, then crash in
`bmio_notify_add` on the first frame played or captured. The prebuilt part of the driver
(`blackmagic.o_shipped`) reads `lock` at offset 0x28 and `count` at 0x30 of
`bmio_notify_list_t`; PREEMPT_RT grows `wait_queue_head_t` from 24 to 48 bytes and shifts both.
Blackmagic has confirmed the defect and announced a fix. Until it ships, this patch keeps the
layout the prebuilt code expects and moves the real wait queue after it.

- Applies to `bmio_client.h` of the `blackmagic-io` DKMS source, 16.4a1, 16.5a1 and 16.6a3
  (16.6 still reads the same offsets, disassembled 2026-12-02), x86_64 only.
  Any other build is unchanged. On RT x86_64, compile-time assertions stop the build if the layout
  does not match.
- Tested 2026-12-01 on a Precision 7910 with a DeckLink Duo 2, kernel 6.12.116 RT, 16.5a1: output,
  input, and both at once for 120 s, with no Oops.
- Unofficial. Reinstalling or upgrading `desktopvideo` restores the stock header.

**Nothing to do by hand on a node managed by Bobi.Studio** (since 2026-12-07): the `blackmagic`
host driver (node card → Host drivers) applies the same edit to the installed source, rebuilds the
module for every kernel that has its headers, and does it again after each driver install or
upgrade, for the versions above only. The `rt_kernel` host driver then accepts a DeckLink node
whose source is fixed. `tests/verif_pilote_blackmagic_rt.py` checks that this file and the job
produce the same header.

## Apply by hand (any other machine, as root)

```bash
V=16.5a1                                   # dkms status blackmagic-io
cd /usr/src/blackmagic-io-$V
cp -a bmio_client.h bmio_client.h.orig
patch -p1 < blackmagic-io-preempt-rt-notify-layout.patch
dkms build   -m blackmagic-io -v $V -k "$(uname -r)" --force
dkms install -m blackmagic-io -v $V -k "$(uname -r)" --force
reboot
```

The patch file keeps Blackmagic Design's copyright and license notice, as its license requires.
