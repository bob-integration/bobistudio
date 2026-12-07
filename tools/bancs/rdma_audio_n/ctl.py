# Bench control client for bobi-rdmad (tools/bancs/rdma_audio_n), 2026-11-28. Reads ONE JSON request
# on stdin and prints the daemon's reply. Replaces `bobi-rdmad --ctl SOCK '<json>'` in banc.sh because
# a target_info carries one remote key per bounce-buffer entry: 230 KB at a 6-sample sync batch, over
# Linux's 128 KB limit for one command-line argument (E2BIG).
# usage: echo '<json>' | python3 ctl.py [socket path, default /bench/rdmad.sock]
import socket
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "/bench/rdmad.sock"
req = sys.stdin.buffer.read().strip() + b"\n"
s = socket.socket(socket.AF_UNIX)
s.settimeout(60)
s.connect(path)
s.sendall(req)
reply = s.makefile("rb").readline().decode()
sys.stdout.write(reply)
sys.exit(0 if '"ok":true' in reply.replace(" ", "") else 1)
