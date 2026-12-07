/* ── scenarios: Announces built byte by byte, as on the wire ─────────────────────────────── */
static struct mtl_main_impl IMPL;
static struct mt_ptp_impl P[2];
static int fails = 0;
#define CHECK(cond, what) do { if (cond) printf("OK   %s\n", what); else { printf("KO   %s\n", what); fails++; } } while (0)

struct src { uint8_t clk, prio1, cls, prio2; uint16_t port, steps; uint8_t gm; int8_t log_ai; int domain; };

static void reset(const char* domain) {
  if (domain) setenv("PTP_DOMAIN", domain, 1); else unsetenv("PTP_DOMAIN");
  bobi_ptp_domain = -2;
  memset(P, 0, sizeof(P)); memset(bobi_fm_tab, 0, sizeof(bobi_fm_tab));
  bobi_bmca_port = -1; bobi_bmca_changes = bobi_bmca_change_ns = bobi_bmca_log_ns = bobi_bmca_quiet = 0;
  memset(&bobi_bmca_best, 0, sizeof(bobi_bmca_best));
  for (int p = 0; p < 2; p++) { P[p].impl = &IMPL; P[p].port = p; P[p].active = true; IMPL.ptp[p] = &P[p]; }
  IMPL.nports = 2; n_sync[0] = n_sync[1] = n_fu = n_dresp = n_notice = n_holdover = 0; T_s = 1000;
}
static void fill_hdr(struct mt_ptp_header* h, int type, const struct src* s) {
  h->message_type = type; h->version = 2; h->domain_number = s->domain; h->log_message_interval = s->log_ai;
  memset(&h->source_port_identity, s->clk, 8);
  h->source_port_identity.port_number = htons(s->port);
}
static int announce(int port, const struct src* s) {
  struct mt_ptp_announce_msg a; memset(&a, 0, sizeof(a));
  fill_hdr(&a.hdr, PTP_ANNOUNCE, s);
  a.current_utc_offset = htons(37);
  a.grandmaster_priority1 = s->prio1; a.grandmaster_priority2 = s->prio2;
  a.grandmaster_clock_quality.clock_class = s->cls; a.grandmaster_clock_quality.clock_accuracy = 0x21;
  a.grandmaster_clock_quality.offset_scaled_log_variance = htons(0x4e5d);
  memset(&a.grandmaster_identity, s->gm, 8);
  a.steps_removed = htons(s->steps);
  struct mt_ipv4_udp ip; memset(&ip, 0, sizeof(ip));
  return mt_ptp_parse(&P[port], &a.hdr, false, MT_PTP_L4, 0, &ip);
}
static int sync_(int port, const struct src* s) {
  struct mt_ptp_sync_msg m; memset(&m, 0, sizeof(m)); fill_hdr(&m.hdr, PTP_SYNC, s);
  struct mt_ipv4_udp ip; memset(&ip, 0, sizeof(ip));
  return mt_ptp_parse(&P[port], &m.hdr, false, MT_PTP_L4, 0, &ip);
}
static uint8_t parent_clk(void) { return bobi_bmca_best.src.clock_identity.id[0]; }
static char J[8192];
static const char* js(void) { mt_bobi_ptp_bmca_json(&IMPL, J, sizeof(J)); printf("JSON %s\n", J); return J; }

/* sources (ST 2059-2 Announce interval 250 ms = log -2) */
static const struct src GPS   = {0xA1, 128, 6,   128, 1,  1, 0x10, -2, 127}; /* GPS-locked GM via BC */
static const struct src FREE  = {0xB2, 128, 248, 128, 1,  0, 0x20, -2, 127}; /* free-running default */
static const struct src BC53  = {0xC3, 128, 6,   128, 53, 1, 0x10, -2, 127}; /* same BC, port 53 */
static const struct src BC54  = {0xC3, 128, 6,   128, 54, 1, 0x10, -2, 127}; /* same BC, port 54 */

int main(void) {
  /* B1 — the better master is heard SECOND: shadow moves only once it is qualified; libmtl stays */
  reset("127");
  announce(0, &FREE); T_s += .25; announce(0, &FREE);
  CHECK(bobi_bmca_port == 0 && parent_clk() == 0xB2, "B1 FREE alone, 2 Announces: qualified, shadow SLAVE on it");
  T_s += .25; announce(0, &GPS); announce(0, &FREE);
  CHECK(parent_clk() == 0xB2, "B1 GPS heard once: not qualified yet, shadow stays on FREE");
  T_s += .25; announce(0, &GPS);
  CHECK(parent_clk() == 0xB2 ? 0 : parent_clk() == 0xA1, "B1 GPS second Announce: qualified, shadow moves to GPS (class 6 beats 248)");
  CHECK(((uint8_t*)&P[0].master_port_id)[0] == 0xB2, "B1 libmtl itself still follows FREE (the shadow never acts)");
  CHECK(strstr(js(), "\"agrees\": false") != NULL, "B1 published: agrees false");
  T_s += .5; sync_(0, &FREE); /* 1 s after the previous line, GPS still live (0.5 < 0.75 s) */
  if (getenv("BANC_VERBOSE")) printf("     last notice: %s", last_notice);
  CHECK(strstr(last_notice, "port 0, parent a1a1a1") && strstr(last_notice, "ANOTHER master"),
        "B1 logged within 1 s of the change: GPS, libmtl follows ANOTHER master");
  sync_(0, &GPS); sync_(0, &FREE);
  CHECK(n_sync[0] == 2, "B1 Sync path unchanged: only libmtl's own master's Sync is parsed");

  /* B2 — loss of the master: back to the next one after announceReceiptTimeout x interval, not before */
  for (int i = 0; i < 12; i++) { T_s += .25; announce(0, &FREE); if (i < 2) announce(0, &GPS); }
  /* GPS last heard at +0.25 (i=1 → T+0.5); now T+3.0: 2.5 s silent >> 0.75 s */
  CHECK(parent_clk() == 0xB2, "B2 GPS silent for > 3 x 250 ms: shadow back on FREE");
  reset("127");
  for (int i = 0; i < 4; i++) { T_s += .25; announce(0, &GPS); announce(0, &FREE); }
  double t_last = T_s;
  T_s = t_last + 0.70; sync_(0, &FREE); announce(0, &FREE);
  CHECK(parent_clk() == 0xA1, "B2 GPS silent 700 ms (< 750): still chosen");
  T_s = t_last + 0.80; sync_(0, &FREE);
  CHECK(parent_clk() == 0xB2, "B2 GPS silent 800 ms (> 750): dropped, seen on the next message (a Sync)");

  /* B3 — same GM via two ports, equal stepsRemoved: tie broken by sender identity, deterministic */
  reset("127");
  for (int i = 0; i < 2; i++) { T_s += .25; announce(0, &BC53); announce(1, &BC54); }
  CHECK(bobi_bmca_port == 0, "B3 port 0 hears BC:53, port 1 BC:54 -> SLAVE port 0");
  reset("127");
  for (int i = 0; i < 2; i++) { T_s += .25; announce(0, &BC54); announce(1, &BC53); }
  CHECK(bobi_bmca_port == 1, "B3 swapped cabling -> SLAVE port 1");
  reset("127");
  for (int i = 0; i < 2; i++) { T_s += .25; announce(1, &BC53); announce(0, &BC53); }
  CHECK(bobi_bmca_port == 0, "B3 same sender on both ports -> receiving port 0 wins");
  { int before = (int)bobi_bmca_changes;
    for (int i = 0; i < 20; i++) { T_s += .25; announce(1, &BC53); announce(0, &BC53); }
    CHECK(bobi_bmca_changes == (uint64_t)before, "B3 20 more rounds: no flapping"); }

  /* B4 — same GM, fewer steps wins whatever the port */
  reset("127");
  { struct src far = BC53; far.steps = 2; far.clk = 0x01; /* smaller identity, more steps */
    for (int i = 0; i < 2; i++) { T_s += .25; announce(0, &far); announce(1, &BC54); }
    CHECK(bobi_bmca_port == 1, "B4 port 0 at 2 steps, port 1 at 1 step -> SLAVE port 1"); }

  /* B5 — another domain never qualifies, however good */
  reset("127");
  { struct src d0 = GPS; d0.domain = 0; d0.prio1 = 1;
    for (int i = 0; i < 4; i++) { T_s += .25; announce(0, &d0); announce(0, &FREE); }
    CHECK(parent_clk() == 0xB2, "B5 prio1=1 GM in domain 0 ignored, domain-127 FREE chosen"); }

  /* B6 — the interval is read from the Announce: log 0 (1 s) expires after 3 s, not 0.75 s */
  reset("127");
  { struct src slow = GPS; slow.log_ai = 0;
    for (int i = 0; i < 2; i++) { T_s += 1; announce(0, &slow); }
    double t = T_s; T_s = t + 2.5; announce(0, &FREE); T_s += .25; announce(0, &FREE);
    CHECK(parent_clk() == 0xA1, "B6 1 s Announces, silent 2.75 s: still qualified");
    T_s = t + 3.2; sync_(0, &FREE);
    CHECK(parent_clk() == 0xB2, "B6 silent 3.2 s: expired"); }

  /* B7 — every master gone: holdover, published and logged */
  reset("127");
  for (int i = 0; i < 2; i++) { T_s += .25; announce(0, &GPS); }
  T_s += 5; sync_(0, &GPS);
  CHECK(bobi_bmca_port == -1 && strstr(js(), "\"slave_port\": null") != NULL, "B7 all silent: slave_port null");
  CHECK(strstr(J, "\"decided_by\": null") != NULL, "B7 holdover: decided_by null");
  CHECK(strstr(J, "\"qualified\": [[0, 0], [0, 0]]") != NULL, "B7 silent 20 intervals: entry forgotten, table empty");
  T_s += 2; sync_(0, &GPS);
  CHECK(n_holdover == 1, "B7 holdover logged once");
  /* flapping: changes every 250 ms are counted, the log stays at <= 1 line/s */
  reset("127");
  { int n0 = n_notice;
    struct src a = GPS, b = GPS; b.clk = 0xA2; b.gm = 0x11; /* same quality, identity decides */
    for (int i = 0; i < 2; i++) { T_s += .25; announce(0, &a); announce(0, &b); }
    for (int i = 0; i < 12; i++) { /* a's class swings 5 / 7 around b's 6: the choice flips each time */
      T_s += .25; struct src x = a; x.cls = (i & 1) ? 5 : 7; announce(0, &x); announce(0, &b); }
    T_s += 1; sync_(0, &a);
    if (getenv("BANC_VERBOSE")) printf("     changes %d, lines %d\n", (int)bobi_bmca_changes, n_notice - n0);
    CHECK(bobi_bmca_changes >= 6 && n_notice - n0 <= 5, "B7b flapping every 250 ms over 3 s: >= 6 changes, <= 5 log lines"); }

  /* B8 — stepsRemoved 255 ignored (IEEE 1588 §9.3.2.5) */
  reset("127");
  { struct src loop = GPS; loop.steps = 255;
    for (int i = 0; i < 3; i++) { T_s += .25; announce(0, &loop); }
    CHECK(bobi_bmca_port == -1, "B8 stepsRemoved 255: never qualified"); }

  /* B9 — qualification window: 2 Announces 5 intervals apart do not qualify */
  reset("127");
  announce(0, &GPS); T_s += 1.25; announce(0, &GPS);
  CHECK(bobi_bmca_port == -1, "B9 2 Announces 1.25 s apart at 250 ms: not qualified");
  T_s += .25; announce(0, &GPS);
  CHECK(bobi_bmca_port == 0, "B9 third one 250 ms later: qualified");

  /* B10 — table full: 9 sources on one port, no overflow, the best one wins */
  reset("127");
  for (int r = 0; r < 2; r++) {
    T_s += .25;
    for (int k = 0; k < 9; k++) { struct src s = FREE; s.clk = 0x40 + k; s.gm = 0x40 + k; s.prio2 = 200 - k; announce(0, &s); }
  }
  CHECK(strstr(js(), "\"qualified\": [[8, 8]") != NULL, "B10 the 8 first sources all qualified (no eviction churn)");
  /* a full table does not cost the whole object: the list stops and says it is truncated */
  { char small[1200]; int r = mt_bobi_ptp_bmca_json(&IMPL, small, sizeof(small));
    CHECK(r > 0 && strstr(small, "\"truncated\": true"), "B10 small buffer: choice published, candidates truncated"); }
  CHECK(bobi_bmca_port == 0 && parent_clk() == 0x47, "B10 9 live sources, 8 slots: the 9th dropped, the first 8 qualify (best prio2 193)");
  { int w = g_warn; for (int r = 0; r < 3; r++) { T_s += .25; struct src s = FREE; s.clk = 0x48; s.gm = 0x48; announce(0, &s); }
    CHECK(g_warn == w, "B10 table-full warning rate-limited (none within 10 s of the first)"); }
  /* once one of the 8 goes silent past the window, the 9th gets its slot */
  for (int r = 0; r < 4; r++) {
    T_s += .25;
    for (int k = 1; k < 9; k++) { struct src s = FREE; s.clk = 0x40 + k; s.gm = 0x40 + k; s.prio2 = 200 - k; announce(0, &s); }
  }
  CHECK(parent_clk() == 0x48, "B10 source 0 silent > 4 intervals: the 9th takes its slot and wins");

  /* B11 — JSON: both ports listed, fields present */
  reset("127");
  for (int i = 0; i < 2; i++) { T_s += .25; announce(0, &BC53); announce(1, &BC54); }
  sync_(0, &BC53);
  { const char* j = js();
    CHECK(strstr(j, "\"qualified\": [[1, 1], [1, 1]]") && strstr(j, "\"slave_port\": 0")
          && strstr(j, "\"parent\": \"C3-C3-C3-C3-C3-C3-C3-C3:53\"") && strstr(j, "\"clock_class\": 6")
          && strstr(j, "\"agrees\": true"), "B11 JSON: per-port counts, parent with port number, agrees true");
    CHECK(strstr(j, "\"decided_by\": \"sender\"") != NULL,
          "B11 same GM on both legs: decided by the sender port (53 before 54)");
    CHECK(strstr(j, "\"src\": \"C3-C3-C3-C3-C3-C3-C3-C3:54\"") && strstr(j, "\"truncated\": false")
          && strstr(j, "\"elected\": true") && strstr(j, "\"elected\": false")
          && strstr(j, "\"elected\": false, \"runner_up\": true"),
          "B11 candidates: both legs listed, one elected"); }
  /* B11b — the same master heard on one port only: no election, nothing to explain */
  reset("127");
  for (int i = 0; i < 2; i++) { T_s += .25; announce(0, &BC53); }
  CHECK(strstr(js(), "\"decided_by\": null") != NULL, "B11 a single qualified master: decided_by null");
  /* a better master heard ONCE on the other port: not qualified, so it is no runner-up either */
  { struct src gm = {0xA1, 128, 6, 128, 1, 0, 0x10, -2, 127}; announce(1, &gm); } /* steps 0: better */
  CHECK(strstr(js(), "\"decided_by\": null") != NULL && strstr(J, "\"qualified\": false") != NULL,
        "B11 an unqualified master is listed but decides nothing");
  CHECK(mt_bobi_ptp_bmca_json(&IMPL, J, 40) == -1, "B11 short buffer refused");

  /* B13 — priority1 is compared before clockClass: an administrator's choice beats a better clock */
  reset("127");
  { struct src pref = FREE; pref.prio1 = 100;
    for (int i = 0; i < 2; i++) { T_s += .25; announce(0, &GPS); announce(0, &pref); }
    CHECK(parent_clk() == 0xB2, "B13 class-248 GM with priority1 100 beats class-6 GM with 128");
    CHECK(strstr(js(), "\"decided_by\": \"priority1\"") != NULL, "B13 decided by priority1"); }

  /* B12 — PTP_DOMAIN unset: no filter, the shadow still works */
  reset(NULL);
  { struct src d0 = GPS; d0.domain = 0;
    for (int i = 0; i < 2; i++) { T_s += .25; announce(0, &d0); }
    CHECK(bobi_bmca_port == 0, "B12 no PTP_DOMAIN: domain-0 master qualifies"); }

  printf("\n%s (%d notices)\n", fails ? "ECHEC" : "TOUT OK", n_notice);
  return fails ? 1 : 0;
}
