#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 BOBI SAS, France
"""The DeckLink driver job must SAY when it installs on a PREEMPT_RT kernel.

Measured 2026-11-25 (dell-1, Precision 7910 + Duo 2) and 2026-11-27 (HP Z8 G4 + Quad 2): Desktop
Video 16.4a1 and 16.5a1 install, build and load cleanly under PREEMPT_RT — the job ends « DONE »,
the card enumerates — then fault in `bmio_notify_add` on the FIRST frame, output or input, with
nothing but the Blackmagic SDK. The card stays unusable and the node only reboots when forced.
The same machines are clean on the non-RT kernel.

Not a refusal: the install itself works, and a fixed driver would make the warning wrong, not the
install. What must never happen again is an operator reading « DONE » and « all up to date » with
no word about it.

Since 2026-12-01 a node may carry a LOCAL fix of `bmio_client.h` (dell-1 does). The warning must
then say so — and say that a reinstall removes it — instead of claiming the first frame crashes.

Since 2026-12-07 the job applies that fix ITSELF (decided by the user), for a closed list of
versions whose prebuilt object was checked, amd64 only, and only on a header it recognises.


  ./venv/bin/python tests/verif_pilote_blackmagic_rt.py
"""
import json
import os
import subprocess
import sys

RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(RACINE, "node_agent", "host_drivers"))

import blackmagic as B                                                        # noqa: E402

_echecs = []


def dire(ok, titre, detail=""):
    print("  %s %s%s" % ("✓" if ok else "✗", titre, (" — " + detail) if detail else ""))
    if not ok:
        _echecs.append(titre)


# A node with the driver installed and one card up to date: the state that reads « nothing to do ».
_SORTIES = {"list": (0, "Available Devices:\n * DeckLink Quad 2 (Gf0aaa170)\n     Firmware is up to date\n"),
            "tool": (0, "/usr/bin/DesktopVideoUpdateTool"), "package": (0, "16.5a1"),
            "devdir": (0, "8"), "modules": (0, "2"), "boot_id": (0, "b"), "files": (0, ""),
            "dkms": (0, "/usr/sbin/dkms"), "headers": (0, "/lib/modules/k/build"),
            "headers_meta": (0, ""), "libgl": (0, ""), "pci": (0, "1"), "built": (0, "2"),
            "rt_src": (1, ""), "arch": (0, "amd64")}


def sonde(rt, patched=None, demandes=None):
    k = "6.12.118+deb13-rt-amd64" if rt else "6.12.118+deb13-amd64"

    def probe(nom):
        if demandes is not None:
            demandes.append(nom)
        if nom == "rt_patched":
            v = patched() if callable(patched) else patched
            return (0, v + "\n") if v else (1, "")
        if nom == "preempt_rt":
            return (0, "") if rt else (1, "")
        if nom == "kernel":
            return 0, k + "\n"
        return _SORTIES[nom]
    return probe


print("1. state() : avertissement sous RT, aucun sinon")
st = B.state(sonde(True))
dire(st["status"] == "ok", "le plan reste « ok » (pas un refus)", st["status"])
dire(st.get("warnings") == [{"code": "preempt_rt", "params": {"kernel": "6.12.118+deb13-rt-amd64"}}],
     "noyau RT : avertissement `preempt_rt` avec le noyau", repr(st.get("warnings")))
st = B.state(sonde(False))
dire(st.get("warnings") == [], "noyau normal : aucun avertissement", repr(st.get("warnings")))
dire(json.loads(json.dumps(st)) == st, "l'état reste sérialisable en JSON", "")
st = B.state(sonde(True, "16.5a1"))
dire(st.get("warnings") == [{"code": "preempt_rt_patched",
                             "params": {"kernel": "6.12.118+deb13-rt-amd64", "version": "16.5a1"}}],
     "noyau RT corrigé : `preempt_rt_patched` avec noyau et version", repr(st.get("warnings")))
dire(st["status"] == "ok", "noyau RT corrigé : le plan ne change pas", st["status"])
demandes = []
B.state(sonde(False, "16.5a1", demandes))
dire("rt_patched" not in demandes, "noyau normal : la sonde du correctif n'est pas lancée", repr(demandes))
dire(B.state(sonde(False, "16.5a1")).get("warnings") == [], "noyau normal : rien, même si la sonde dirait oui", "")

print("2. run() : dit au DÉBUT et à la FIN, et ne change pas le code de sortie")
for rt in (True, False):
    dits = []
    vrai_say, vrai_run = B.say, B._run
    B.say = dits.append
    B._run = lambda probe=None: (dits.append("<work>"), B.EXIT_REBOOT)[1]
    try:
        rc = B.run(sonde(rt))
    finally:
        B.say, B._run = vrai_say, vrai_run
    i = dits.index("<work>")
    avant = [d for d in dits[:i] if "PREEMPT_RT" in d]
    apres = [d for d in dits[i + 1:] if "PREEMPT_RT" in d]
    dire(rc == B.EXIT_REBOOT, "%s : code de sortie inchangé" % ("RT" if rt else "normal"), str(rc))
    if rt:
        dire(len(avant) == 1 and len(apres) == 1, "RT : avertissement avant ET après le travail",
             "%d avant, %d après" % (len(avant), len(apres)))
        dire("6.12.118+deb13-rt-amd64" in avant[0] if avant else False, "RT : le noyau est nommé", "")
    else:
        dire(not avant and not apres, "noyau normal : rien n'est dit", repr(dits))

print("2b. run() sur un nœud corrigé : la note avant ; si le job réinstalle, l'avertissement après")
for apres_patch, attendu_apres in (("16.5a1", "LOCAL"), (None, "crash in the kernel")):
    etat = {"v": "16.5a1"}
    dits = []
    vrai_say, vrai_run = B.say, B._run

    def travail(probe=None):
        dits.append("<work>")
        etat["v"] = apres_patch        # what the job leaves behind: the fix kept, or reinstalled over
        return B.EXIT_OK
    B.say, B._run = dits.append, travail
    try:
        B.run(sonde(True, lambda: etat["v"]))
    finally:
        B.say, B._run = vrai_say, vrai_run
    i = dits.index("<work>")
    avant = [d for d in dits[:i] if "PREEMPT_RT" in d]
    apres = [d for d in dits[i + 1:] if "PREEMPT_RT" in d]
    dire(len(avant) == 1 and "LOCAL" in avant[0] and "16.5a1" in avant[0] and "crash in the kernel" not in avant[0],
         "corrigé : la note (pas l'avertissement) avant le travail", repr(avant))
    dire(len(apres) == 1 and attendu_apres in apres[0],
         "correctif %s : « %s » après le travail" % ("gardé" if apres_patch else "écrasé", attendu_apres), repr(apres))

print("3. la sonde réelle : vraie seulement sur un noyau RT")
for realtime, uname_v, attendu in (("1", "#1 SMP PREEMPT_DYNAMIC Debian", True),
                                   (None, "#1 SMP PREEMPT_RT Debian 6.12.118-1", True),
                                   (None, "#1 SMP PREEMPT_DYNAMIC Debian 6.12.118-1", False),
                                   ("0", "#1 SMP PREEMPT_DYNAMIC Debian", False)):
    # The probe is rewritten onto a fake /sys and a fake `uname`: the real ones would only ever
    # answer for the kernel this test happens to run on.
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        rt_file = os.path.join(d, "realtime")
        if realtime is not None:
            open(rt_file, "w").write(realtime + "\n")
        bindir = os.path.join(d, "bin")
        os.mkdir(bindir)
        open(os.path.join(bindir, "uname"), "w").write("#!/bin/sh\necho '%s'\n" % uname_v)
        os.chmod(os.path.join(bindir, "uname"), 0o755)
        cmd = B.PROBES["preempt_rt"].replace("/sys/kernel/realtime", rt_file)
        rc = subprocess.run(["bash", "-c", cmd], env=dict(os.environ, PATH=bindir + ":" + os.environ["PATH"])).returncode
    dire((rc == 0) == attendu, "realtime=%s, uname -v « %s » → %s" % (realtime, uname_v, attendu), "rc=%d" % rc)

print("3b. la sonde du correctif, rejouée sur un faux /usr/src, un faux dkms et un faux modinfo")
import tempfile                                                                # noqa: E402
K = "6.12.116+deb13-rt-amd64"
MAISON = ("typedef struct bmio_notify_list\n{\n#ifdef CONFIG_PREEMPT_RT\n\tunsigned char wait_slot[24];\n"
          "#endif\n} bmio_notify_list_t;\n"
          'static_assert(offsetof(bmio_notify_list_t, lock) == 0x28, "blob expects notify lock at 0x28");\n')
# The third-party patch Blackmagic's own support pointed to (2026-12-01): same layout, other spelling.
TIERS = ("_Static_assert(offsetof(bmio_notify_list_t, lock) == 0x28,\n"
         '\t"Blackmagic notification lock ABI mismatch");\n')
ORIGINE = "typedef struct bmio_notify_list\n{\n\tstruct list_head head;\n\twait_queue_head_t wait;\n} bmio_notify_list_t;\n"
NOUVEAU_DKMS = "blackmagic-io/16.5a1, %s, x86_64: installed\nblackmagic-io/16.5a1, 6.12.116+deb13-amd64, x86_64: installed\n"
ANCIEN_DKMS = "blackmagic-io, 16.5a1, %s, x86_64: installed\n"
for titre, entete, dkms, noyau_dkms, entete_plus_recent, attendu in (
        ("correctif maison, module reconstruit", MAISON, NOUVEAU_DKMS, K, False, "16.5a1"),
        ("correctif tiers (_Static_assert)", TIERS, NOUVEAU_DKMS, K, False, "16.5a1"),
        ("ancien format de `dkms status`", MAISON, ANCIEN_DKMS, K, False, "16.5a1"),
        ("en-tête d'origine", ORIGINE, NOUVEAU_DKMS, K, False, ""),
        ("source corrigée mais module jamais reconstruit", MAISON, NOUVEAU_DKMS, K, True, ""),
        ("construit pour un AUTRE noyau seulement", MAISON, NOUVEAU_DKMS, "6.12.999+deb13-rt-amd64", False, "")):
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "src", "blackmagic-io-16.5a1")
        os.makedirs(src)
        h = os.path.join(src, "bmio_client.h")
        open(h, "w").write(entete)
        ko = os.path.join(d, "blackmagic-io.ko.xz")
        open(ko, "w").write("")
        t = 1_700_000_000
        os.utime(h, (t, t + (100 if entete_plus_recent else -100)))
        os.utime(ko, (t, t))
        bindir = os.path.join(d, "bin")
        os.mkdir(bindir)
        for nom, corps in (("uname", "echo '%s'" % K), ("dkms", "printf '%s'" % (dkms % noyau_dkms)),
                           ("modinfo", "echo '%s'" % ko)):
            open(os.path.join(bindir, nom), "w").write("#!/bin/sh\n%s\n" % corps)
            os.chmod(os.path.join(bindir, nom), 0o755)
        cmd = B.PROBES["rt_patched"].replace("/usr/src/", os.path.join(d, "src") + "/")
        p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                           env=dict(os.environ, PATH=bindir + ":" + os.environ["PATH"]))
    dire(p.stdout.strip() == attendu, "%s → « %s »" % (titre, attendu), "rc=%d out=%r" % (p.returncode, p.stdout))

print("4. textes : FR et EN, noyau substitué")
for lang in ("fr", "en"):
    d = json.load(open(os.path.join(RACINE, "i18n", "%s.json" % lang), encoding="utf-8"))
    v = d.get("settings.hostdrv.blackmagic.warn.preempt_rt", "")
    dire("{kernel}" in v and "PREEMPT_RT" in v, "%s : clé présente, avec {kernel}" % lang, v[:60])
    v = d.get("settings.hostdrv.blackmagic.warn.preempt_rt_patched", "")
    dire("{kernel}" in v and "{version}" in v and "PREEMPT_RT" in v,
         "%s : clé du correctif présente, avec {kernel} et {version}" % lang, v[:60])

print("5. le correctif posé par le job (2026-12-07)")
import shutil                                                                  # noqa: E402
import tempfile                                                                # noqa: E402
# What Blackmagic ships (16.5a1 and 16.6a3 read on 2026-12-02): the struct between its neighbours.
ENTETE_ORIGINE = ("/* -LICENSE-START- ... -LICENSE-END- */\n#ifndef BMIO_CLIENT_H\n\n"
                  "struct bmio_client;\n\n" + B.RT_FIX_STOCK + "\ntypedef struct bmio_client_mmap\n{\n"
                  "\tbmio_client_t* cli;\n} bmio_client_mmap_t;\n#endif\n")
corrige = ENTETE_ORIGINE.replace(B.RT_FIX_STOCK, B.RT_FIX_FIXED)
dire(B.rt_src_state(ENTETE_ORIGINE) == "stock" and B.rt_src_state(corrige) == "fixed"
     and B.rt_src_state("") == "unknown" and B.rt_src_state("typedef struct other;\n") == "unknown",
     "rt_src_state : origine / corrigé / absent / inconnu", "")
# The .patch kept for manual use and the job's edit must give the SAME file.
if shutil.which("patch"):
    with tempfile.TemporaryDirectory() as d:
        open(os.path.join(d, "bmio_client.h"), "w").write(ENTETE_ORIGINE)
        r = subprocess.run(["patch", "-p1", "-s", "-i", os.path.join(
            RACINE, "node_agent", "host_drivers", "patches", "blackmagic-io-preempt-rt-notify-layout.patch")],
            cwd=d, capture_output=True, text=True)
        par_patch = open(os.path.join(d, "bmio_client.h")).read()
    dire(r.returncode == 0 and par_patch == corrige, "le .patch du dépôt et le job donnent le même fichier",
         r.stderr[:200])
else:
    dire(False, "patch(1) absent : la comparaison avec le .patch n'a pas tourné", "")

def faits(**kw):
    f = B.gather_facts(sonde(False))
    f.update(dict(package="16.5a1", rt_src="stock", arch="amd64"), **kw)
    return f

p = B.decide(faits())
dire(p["status"] == "rt_fix" and p["params"] == {"version": "16.5a1"} and p["steps"][0]["id"] == "rt_fix",
     "à jour + 16.5a1 d'origine → plan « rt_fix »", repr(p))
for titre, kw in (("version non vérifiée (16.7a1)", dict(package="16.7a1")),
                  ("arm64", dict(arch="arm64")),
                  ("déjà corrigé", dict(rt_src="fixed")),
                  ("en-tête non reconnu", dict(rt_src="unknown"))):
    dire(B.decide(faits(**kw))["status"] == "ok", "%s → rien à poser" % titre, B.decide(faits(**kw))["status"])
f = faits(cards=[dict(c, state="outdated") for c in faits()["cards"]])
dire(B.decide(f)["status"] == "update", "micrologiciel périmé : la mise à jour passe d'abord", B.decide(f)["status"])
dire(B.state(lambda n: (0, ENTETE_ORIGINE) if n == "rt_src" else (0, "16.6a3") if n == "package"
             else sonde(False)(n)).get("can_run") is True, "l'état « rt_fix » propose le bouton", "")


class Noeud:
    """A fake node: /usr/src under a temp dir, dkms answers scripted."""
    def __init__(self, rt=False, build_rc=0, entete=ENTETE_ORIGINE):
        self.d = tempfile.mkdtemp()
        self.h = os.path.join(self.d, "usr", "src", "blackmagic-io-16.5a1", "bmio_client.h")
        os.makedirs(os.path.dirname(self.h))
        open(self.h, "w").write(entete)
        self.rt, self.build_rc, self.cmds = rt, build_rc, []

    def sh(self, cmd, timeout=0):
        self.cmds.append(cmd)
        if cmd.startswith("for d in /lib/modules"):
            return 0, "6.12.116+deb13-amd64 yes\n6.12.116+deb13-rt-amd64 yes\n6.12.90+deb13-amd64 no\n"
        if cmd.startswith("dkms build"):
            return (self.build_rc, "static_assert failed") if "rt-amd64" in cmd else (0, "")
        return 0, ""

    def probe(self, nom):
        if nom == "rt_src":
            return 0, open(self.h).read()
        return sonde(self.rt)(nom)

    def fin(self):
        shutil.rmtree(self.d)

dits, vrai_say = [], B.say
B.say = dits.append
try:
    n = Noeud()
    res = B.apply_rt_fix(sh=n.sh, probe=n.probe, root=n.d)
    construits = [c for c in n.cmds if c.startswith("dkms build")]
    poses = [c for c in n.cmds if c.startswith("dkms install")]
    dire(res == ("done", False), "noyau normal : correctif posé, pas de redémarrage", repr(res))
    dire(open(n.h).read() == corrige and open(n.h + ".bobi-orig").read() == ENTETE_ORIGINE,
         "en-tête corrigé, original gardé à côté", "")
    dire(len(construits) == 2 and len(poses) == 2 and all("-v 16.5a1" in c and "--force" in c for c in construits + poses)
         and not any("6.12.90" in c for c in n.cmds),
         "construit puis installé pour les 2 noyaux qui ont leurs en-têtes, pas le 3e", repr(construits + poses))
    dire(n.cmds.index(poses[0]) > n.cmds.index(construits[-1]), "toutes les constructions AVANT toute installation", "")
    dire(B.apply_rt_fix(sh=n.sh, probe=n.probe, root=n.d)[0] == "already", "deuxième passage : « already »", "")
    n.fin()

    n = Noeud(rt=True)
    dire(B.apply_rt_fix(sh=n.sh, probe=n.probe, root=n.d) == ("done", True),
         "noyau RT, module chargé : redémarrage demandé", "")
    n.fin()

    n = Noeud(build_rc=1)
    res = B.apply_rt_fix(sh=n.sh, probe=n.probe, root=n.d)
    dire(res == ("failed", False) and open(n.h).read() == ENTETE_ORIGINE
         and not any(c.startswith("dkms install") for c in n.cmds),
         "construction en échec : en-tête d'origine remis, rien d'installé", repr(res))
    n.fin()

    n = Noeud(entete="typedef struct something_else;\n")
    res = B.apply_rt_fix(sh=n.sh, probe=n.probe, root=n.d)
    dire(res == ("skipped", False) and not n.cmds, "en-tête non reconnu : rien touché, rien lancé", repr(res))
    n.fin()

    # _run : the plan « rt_fix » ends DONE, with EXIT_REBOOT only under RT
    for rt, attendu in ((False, B.EXIT_OK), (True, B.EXIT_REBOOT)):
        n = Noeud(rt=rt)
        vrai_apply = B.apply_rt_fix
        B.apply_rt_fix = lambda sh=None, probe=None, root="", _n=n: vrai_apply(sh=_n.sh, probe=_n.probe, root=_n.d)
        try:
            rc = B._run(n.probe)
        finally:
            B.apply_rt_fix = vrai_apply
        dire(rc == attendu and open(n.h).read() == corrige,
             "_run, %s : correctif posé, code %d" % ("RT" if rt else "normal", attendu), "rc=%r" % rc)
        n.fin()

    # An upgrade: the package has just put the stock header back, the job applies the fix again —
    # also when the new driver finds the firmware outdated (the flash then follows, as before).
    for perime in (False, True):
        n = Noeud()
        etat = {"installe": False}

        def sonde_maj(nom, _n=n, _perime=perime):
            if nom == "files":
                return 0, "" if etat["installe"] else "desktopvideo_16.5a1_amd64.deb"
            if nom == "list" and _perime and etat["installe"]:
                return 0, "Available Devices:\n * DeckLink Quad 2 (Gf0aaa170)\n     Firmware is out of date\n"
            return _n.probe(nom)

        def pose(fichier, _n=n):
            etat["installe"] = True
            open(_n.h, "w").write(ENTETE_ORIGINE)      # what dpkg leaves: Blackmagic's header
            return True
        vrais = B.installer_pilote, B.build_modules, B.apply_rt_fix, B._sh, B._marqueur_pose
        B.installer_pilote, B.build_modules = pose, lambda sh=None: ([], [], [])
        B._sh, B._marqueur_pose = (lambda cmd, timeout=0: (0, "")), (lambda boot_id: None)
        B.apply_rt_fix = lambda sh=None, probe=None, root="", _n=n: vrais[2](sh=_n.sh, probe=sonde_maj, root=_n.d)
        try:
            rc = B._run(sonde_maj)
        finally:
            B.installer_pilote, B.build_modules, B.apply_rt_fix, B._sh, B._marqueur_pose = vrais
        attendu = B.EXIT_SHUTDOWN if perime else B.EXIT_REBOOT
        dire(rc == attendu and open(n.h).read() == corrige,
             "mise à jour du pilote%s : le correctif est reposé dans la foulée"
             % (" + micrologiciel périmé" if perime else ""), "rc=%r" % rc)
        n.fin()
finally:
    B.say = vrai_say

print()
if _echecs:
    print("ÉCHEC : %d vérification(s)" % len(_echecs))
    sys.exit(1)
print("OK")
