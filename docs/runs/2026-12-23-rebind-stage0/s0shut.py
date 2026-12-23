#!/usr/bin/env python3
"""gfix -shut full under load, with programs that connect all the time: does it
return, and is the last segment archived? After s0.py setup, on 4.0 and 5.0.

  s0shut.py CONNECTING WRITERS ROUNDS"""
import subprocess
import sys
import time

import s0 as S

hang = 0
for i in range(int(sys.argv[3])):
    S.run("pkill", "isql", check=False)
    subprocess.run(["pkill", "-9", "fbguard"]); subprocess.run(["pkill", "-9", "-x", "firebird"])
    S.fb("restart")
    o = subprocess.run(["timeout", "8", S.BIN + "gfix", "-online", "normal", S.spec("a")], env=S.ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
    if o == 124:
        print("round %d: gfix -online hangs" % (i + 1), flush=True)
        continue
    ld, st = S.Load("a", "h%d%d" % (time.time() % 100000, i), int(sys.argv[2])), S.Storm("a", int(sys.argv[1]))
    time.sleep(2)
    t = time.time()
    p = subprocess.run(["timeout", "12", S.BIN + "gfix", "-shut", "full", "-force", "0", S.spec("a")], env=S.ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    dt = time.time() - t
    g = S.hdr("a"); last = S.arch_last("a", g["guid"])
    time.sleep(0.3)
    last2 = S.arch_last("a", g["guid"])
    print("round %d: gfix rc %d in %.1f s, header %d, archive %d, after 0.3 s %d, busy %s [%s]" % (i + 1, p.returncode, dt, g["seq"], last, last2, S.busy("a", last2), g["attr"]), flush=True)
    hang += p.returncode == 124
    st.stop.set()
    if p.returncode == 124:
        subprocess.run(["pkill", "-9", "fbguard"]); subprocess.run(["pkill", "-9", "-x", "firebird"])
    ld.end(); st.end()
print("HANG %d of %s" % (hang, sys.argv[3]))
