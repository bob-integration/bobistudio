/* ── scenarios: two instances, ONE shared PHC, exchanges interleaved as on the wire; Announces
 *    through the real mt_ptp_parse (domain filter, shadow, active selection) ── */
static struct mtl_main_impl IMPL;
static struct mt_ptp_impl P0, P1;
static double NOISE_NS = 50.0, D_NS = 150.0;
static double ERR0 = 0, ERR1 = 0;
static int BURST0 = 0, BURST1 = 0, ANNOUNCES = 0;
static double ASYM_NS[2] = {0, 40};   /* path asymmetry seen by each leg: the legs disagree a bit */
static unsigned long long rng = 88172645463325252ULL;
static double urand(void) { rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17; return (rng >> 11) * (1.0 / 9007199254740992.0); }
static double gauss(void) { double u = urand() + 1e-12, v = urand(); return sqrt(-2 * log(u)) * cos(6.283185307 * v); }
static double true_ns(void) { return T_s * 1e9; }
static int fails = 0;
#define CHECK(cond, ...) do { printf((cond) ? "OK   " : "KO   "); printf(__VA_ARGS__); printf("\n"); if (!(cond)) fails++; } while (0)
static void init_one(struct mt_ptp_impl* p, int port, bool phc2sys) {
  memset(p, 0, sizeof(*p));
  p->impl = &IMPL; p->active = true;
  p->port = port; p->port_id = port; p->coefficient = 1.0;
  p->kp = MT_PTP_DEFAULT_KP; p->ki = MT_PTP_DEFAULT_KI; p->use_pi = true; p->t2_mode = MT_PTP_L4;
  p->phc2sys_active = phc2sys;
  if (phc2sys) { p->phc2sys.realtime_hz = 100; p->phc2sys.realtime_nominal_tick = 10000; }
}
static void reset(const char* bmca) {
  if (bmca) setenv("PTP_BMCA", bmca, 1); else unsetenv("PTP_BMCA");
  setenv("PTP_DOMAIN", "127", 1); bobi_ptp_domain = -2; bobi_bmca_mode = -1;
  init_one(&P0, 0, true); init_one(&P1, 1, false);
  IMPL.ptp[0] = &P0; IMPL.ptp[1] = &P1; IMPL.nports = 2;
  memset(bobi_fm_tab, 0, sizeof(bobi_fm_tab)); memset(&bobi_bmca_best, 0, sizeof(bobi_bmca_best));
  bobi_bmca_port = -1; bobi_bmca_changes = bobi_bmca_change_ns = bobi_bmca_log_ns = bobi_bmca_quiet = 0;
  bobi_bmca_pending = false; bobi_writer_port = -1; bobi_writer_changes = 0;
  T_s = 1000.0; P_ns = true_ns() + 2.5e6; R_ns = P_ns; ADJ_PPM = 0; K_tick = 10000; K_freq_ppm = 0;
  g_refused = 0; g_warn = 0; g_err = 0; n_steps = 0; n_freq = 0; NOISE_NS = 50.0; n_w[0] = n_w[1] = 0;
  rng = 88172645463325252ULL;
}
/* Announces: the boundary clock on both legs (switch ports 53 and 54), GPS-locked GM behind it */
struct src { uint8_t clk, prio1, cls; uint16_t port, steps; uint8_t gm; };
static const struct src BC53 = {0xC3, 128, 6, 53, 1, 0x10}, BC54 = {0xC3, 128, 6, 54, 1, 0x10};
static struct src SRC[2];
static int SILENT[2];                 /* a silent leg: no Announce, no exchange */
static void announce(int port, const struct src* s) {
  struct mt_ptp_announce_msg a; memset(&a, 0, sizeof(a));
  a.hdr.message_type = PTP_ANNOUNCE; a.hdr.version = 2; a.hdr.domain_number = 127; a.hdr.log_message_interval = -2;
  memset(&a.hdr.source_port_identity, s->clk, 8); a.hdr.source_port_identity.port_number = htons(s->port);
  a.current_utc_offset = htons(37); a.grandmaster_priority1 = s->prio1; a.grandmaster_priority2 = 128;
  a.grandmaster_clock_quality.clock_class = s->cls; a.grandmaster_clock_quality.clock_accuracy = 0x21;
  a.grandmaster_clock_quality.offset_scaled_log_variance = htons(0x4e5d);
  memset(&a.grandmaster_identity, s->gm, 8); a.steps_removed = htons(s->steps);
  struct mt_ipv4_udp ip; memset(&ip, 0, sizeof(ip));
  mt_ptp_parse(port ? &P1 : &P0, &a.hdr, false, MT_PTP_L4, 0, &ip);
}
static uint8_t SKEWED_CLK; static double SKEW_NS;  /* one master whose time is off */
static double master_off(struct mt_ptp_impl* p) {
  return (SKEWED_CLK && p->master_initialized && p->master_port_id.clock_identity.id[0] == SKEWED_CLK) ? SKEW_NS : 0;
}
static int exchanges(struct mt_ptp_impl* p) { return !ANNOUNCES || p->master_initialized; }
static void begin(struct mt_ptp_impl* p, double err_t2) {
  if (!exchanges(p)) return;              /* no master: its Sync is not accepted */
  double off = P_ns - true_ns() - master_off(p);
  p->t1 = (uint64_t)(true_ns() + ASYM_NS[p->port]);
  p->t2 = (uint64_t)(true_ns() + D_NS + off + NOISE_NS * gauss() + err_t2);
}
static void end(struct mt_ptp_impl* p) {
  if (!p->t1) return;
  double off = P_ns - true_ns() - master_off(p);
  double ts = true_ns() + 1e6;
  p->t3 = (uint64_t)(ts + off + NOISE_NS * gauss());
  p->t4 = (uint64_t)(ts + D_NS + ASYM_NS[p->port]);
  ptp_parse_result(p);
  p->t1 = p->t2 = p->t3 = p->t4 = 0;
}
static double m_max, m_bad_s, m_tot_s, m_rt_max;
static void sample(double dt) {
  double e = fabs(P_ns - true_ns());
  if (e > m_max) m_max = e;
  if (e > 1000) m_bad_s += dt;
  m_tot_s += dt;
  double r = fabs(R_ns - P_ns);         /* phc2sys: system clock against the PHC */
  if (r > m_rt_max) m_rt_max = r;
}

static double BURST_NS = 5e6;
static long tick;
static void run(double secs, bool measure) {
  const double h = 0.0625;
  for (double t = 0; t < secs - 1e-9; t += 2 * h) {
    tick++;
    if (ANNOUNCES && (tick & 1)) { if (!SILENT[0]) announce(0, &SRC[0]); if (!SILENT[1]) announce(1, &SRC[1]); }
    advance(h); { double e = ERR0; ERR0 = 0; if (BURST0 > 0) { BURST0--; e += (urand() * 2 - 1) * BURST_NS; } if (!SILENT[0]) begin(&P0, e); } end(&P1);
    if (measure) sample(h);
    advance(h); { double e = ERR1; ERR1 = 0; if (BURST1 > 0) { BURST1--; e += (urand() * 2 - 1) * BURST_NS; } if (!SILENT[1]) begin(&P1, e); } end(&P0);
    if (measure) sample(h);
  }
}
static void measure_reset(void) {
  m_max = 0; m_bad_s = 0; m_tot_s = 0; m_rt_max = 0; n_steps = 0; n_w[0] = n_w[1] = 0;
  P0.stat_result_err = P1.stat_result_err = 0;
  P0.stat_delta_min = P1.stat_delta_min = INT64_MAX; P0.stat_delta_max = P1.stat_delta_max = INT64_MIN;
}
static void report(const char* nom) {
  printf("%s red_delta=[%.2g..%.2g] blue_delta=[%.2g..%.2g] ", nom, (double)P0.stat_delta_min, (double)P0.stat_delta_max, (double)P1.stat_delta_min, (double)P1.stat_delta_max);
  printf("final_ns=%.0f max_ns=%.0f bad_pct=%.2f steps=%ld rej0=%d rej1=%d warn=%ld rt_err_ms=%.3f adj_ppm=%.1f\n",
         fabs(P_ns - true_ns()), m_max, 100.0 * m_bad_s / (m_tot_s > 0 ? m_tot_s : 1), n_steps,
         P0.stat_result_err, P1.stat_result_err, g_warn, (R_ns - P_ns) / 1e6, ADJ_PPM);
}
/* legacy scenarios A-H, PTP_BMCA=shadow, no Announce: must print exactly what the servo bench prints */
static void scenario(const char* nom, void (*perturb)(void), double hold_s) {
  reset("shadow"); ASYM_NS[1] = 0; ANNOUNCES = 0; SILENT[0] = SILENT[1] = 0;
  BURST0 = BURST1 = 0; run(120, false);
  measure_reset();
  if (perturb) perturb();
  run(hold_s, true);
  report(nom);
}
static void p_red25(void) { ERR0 = 25e6; }
static void p_blue25(void) { ERR1 = 25e6; }
static void p_burst(void) { BURST0 = BURST1 = 8; }
static void p_burst_red(void) { BURST0 = 8; }
static void p_sust(void) { BURST0 = BURST1 = 120 * 8; BURST_NS = 3e6; }
static void p_silent(void) { SILENT[1] = 1; ERR0 = 25e6; }
static void p_noisy(void) { NOISE_NS = 20000; }
/* active scenarios: Announces on both legs, 40 ns asymmetry on blue */
static void start_active(void) {
  reset("active"); SKEWED_CLK = 0; ASYM_NS[1] = 40; ANNOUNCES = 1; SILENT[0] = SILENT[1] = 0; SRC[0] = BC53; SRC[1] = BC54;
  BURST0 = BURST1 = 0; BURST_NS = 5e6; run(120, false); measure_reset();
}
int main(void) {
  scenario("A_nominal", NULL, 600);
  scenario("B_red_25ms_once", p_red25, 600);
  scenario("C_blue_25ms_once", p_blue25, 600);
  scenario("D_burst_both_1s_5ms", p_burst, 600);
  scenario("E_burst_red_1s_5ms", p_burst_red, 600);
  scenario("F_noisy_20us", p_noisy, 600);
  scenario("G_sustained_2min_3ms", p_sust, 600);
  BURST_NS = 5e6;
  scenario("H_blue_silent_red25", p_silent, 600);
  SILENT[1] = 0;
  printf("\n");

  /* N1 — nominal: red is SLAVE (sender 53 < 54), blue PASSIVE never writes, the clock holds */
  start_active(); run(600, true); report("N1_active_nominal");
  CHECK(n_w[1] == 0 && n_w[0] > 4000, "N1 one writer: red %ld writes, blue %ld", n_w[0], n_w[1]);
  CHECK(m_max < 300, "N1 clock within 300 ns over 10 min (max %.0f)", m_max);
  CHECK(bobi_writer_port == 0 && P0.phc2sys_active && !P1.phc2sys_active, "N1 writer red, phc2sys on red");
  CHECK(fabs(P1.stat_delta_max - 40) < 400 && P1.stat_delta_cnt > 4000, "N1 blue still measures (max delta %lld, %d samples)", (long long)P1.stat_delta_max, P1.stat_delta_cnt);

  /* N2 — red leg dies for 60 s, then returns: writer and phc2sys move to blue and back */
  start_active();
  SILENT[0] = 1; run(60, true);
  CHECK(bobi_writer_port == 1 && P1.phc2sys_active && !P0.phc2sys_active, "N2 red silent: blue writes, phc2sys followed");
  CHECK(mt_bobi_ptp_clock_port(&IMPL) == 1, "N2 red silent: the published clock port is blue (%d)", mt_bobi_ptp_clock_port(&IMPL));
  CHECK(m_max < 1000, "N2 handover to blue: clock within 1 us (max %.0f ns)", m_max);
  CHECK(m_rt_max < 20000, "N2 system clock follows the PHC through the handover (max %.0f ns)", m_rt_max);
  CHECK(P1.phc2sys.realtime_nominal_tick == 10000 && P1.phc2sys.servo.count == 4 && g_refused == 0,
        "N2 phc2sys state handed over: nominal tick %ld, servo still locked (count %d), refused adjtimex %ld",
        P1.phc2sys.realtime_nominal_tick, P1.phc2sys.servo.count, g_refused);
  double max_blue = m_max; measure_reset();
  SILENT[0] = 0; run(60, true);
  CHECK(bobi_writer_port == 0 && P0.phc2sys_active && n_w[1] > 0, "N2 red back: red writes again");
  CHECK(mt_bobi_ptp_clock_port(&IMPL) == 0, "N2 red back: the published clock port is red again");
  CHECK(m_max < 1000, "N2 handover back to red: within 1 us (max %.0f ns, %.0f on blue)", m_max, max_blue);
  CHECK(bobi_writer_changes == 2, "N2 two handovers counted (%" PRIu64 ")", bobi_writer_changes);
  report("N2_red_down_60s_and_back");

  /* N3 — every master gone 10 s: nobody writes (holdover), then re-lock */
  start_active();
  SILENT[0] = SILENT[1] = 1; run(10, true);
  CHECK(n_w[0] == 0 && n_w[1] == 0, "N3 holdover: no write at all (red %ld, blue %ld)", n_w[0], n_w[1]);
  CHECK(m_max < 2000, "N3 10 s of holdover: clock within 2 us (max %.0f ns)", m_max);
  measure_reset(); SILENT[0] = SILENT[1] = 0; run(30, false); measure_reset(); run(60, true);
  CHECK(m_max < 300 && bobi_writer_port == 0, "N3 back: red writes, within 300 ns (max %.0f)", m_max);

  /* N4 — the outliers of B and G in active mode */
  start_active(); ERR0 = 25e6; run(600, true); report("N4_active_red_25ms_once");
  CHECK(m_max < 1000, "N4 25 ms outlier on the writer: within 1 us (max %.0f)", m_max);
  start_active(); BURST0 = BURST1 = 120 * 8; BURST_NS = 3e6; run(600, true); report("N5_active_sustained_2min_3ms");
  CHECK(n_w[1] == 0, "N5 sustained bursts: blue never writes (%ld)", n_w[1]);

  /* N6 — a better GM appears on blue only: blue becomes SLAVE after qualification */
  start_active();
  SRC[0].cls = 7; SRC[0].gm = 0x30;      /* red's GM drops to holdover (class 7), its time 5 us off */
  SKEWED_CLK = 0xC3; SKEW_NS = 5000;
  { struct src direct = {0xD4, 128, 6, 1, 0, 0x40}; SRC[1] = direct; }
  run(30, false); n_w[0] = n_w[1] = 0; run(30, true);
  CHECK(bobi_writer_port == 1 && n_w[1] > 0 && n_w[0] == 0, "N6 class-6 GM on blue beats class 7 on red: blue alone writes (red %ld, blue %ld)", n_w[0], n_w[1]);
  CHECK(P1.master_port_id.clock_identity.id[0] == 0xD4, "N6 blue's own master moved to the new source");
  CHECK(m_max < 1000, "N6 the 5 us-off master is never followed: within 1 us (max %.0f)", m_max);
  SKEWED_CLK = 0;

  /* N7 — PTP_BMCA unset (the default) with Announces: both ports write, as upstream */
  reset(NULL); ASYM_NS[1] = 40; ANNOUNCES = 1; SRC[0] = BC53; SRC[1] = BC54; run(120, false); measure_reset(); run(60, true);
  CHECK(n_w[0] > 0 && n_w[1] > 0, "N7 default (shadow): both ports write, as upstream (red %ld, blue %ld)", n_w[0], n_w[1]);
  CHECK(mt_bobi_ptp_clock_port(&IMPL) == 0, "N7 default (shadow): the published clock port is 0, as upstream");

  /* N9 — only a QUALIFIED master is adopted: upstream took the first Announce heard */
  reset("active"); ANNOUNCES = 0; SRC[0] = BC53;
  announce(0, &SRC[0]);
  CHECK(!P0.master_initialized, "N9 one Announce: not adopted (not qualified)");
  T_s += .25; announce(0, &SRC[0]);
  CHECK(P0.master_initialized, "N9 second Announce within 4 intervals: adopted");

  { char j[8192]; start_active(); mt_bobi_ptp_bmca_json(&IMPL, j, sizeof(j)); printf("JSON %s\n", j);
    CHECK(strstr(j, "\"mode\": \"active\", \"writer_port\": 0, \"writer_changes\": 0") != NULL, "N8 JSON: mode and writer published"); }

  /* N10 — the stats window is cleared every 10 s: the published path delay and raw delta must not
   * go null in between (one null was read as a frozen reference, 2026-11-11), yet must go null
   * within one window once exchanges really stop. */
  start_active(); run(30, true);
  { int64_t pd0 = 0, pd1 = 0, raw = 0;
    bool had = mt_bobi_ptp_path_delay(&IMPL, 0, &pd0);
    ptp_stat_clear(&P0);
    CHECK(had && P0.stat_path_delay_cnt == 0 && mt_bobi_ptp_path_delay(&IMPL, 0, &pd1) && pd1 > 0
          && mt_bobi_ptp_offset(&IMPL, 0, &raw),
          "N10 window just cleared: path delay (%lld ns) and raw delta still published", (long long)pd1);
    ptp_stat_clear(&P0); /* a whole window with no exchange */
    CHECK(!mt_bobi_ptp_path_delay(&IMPL, 0, &pd1) && !mt_bobi_ptp_offset(&IMPL, 0, &raw),
          "N10 a window with no exchange: both null again (frozen reference still detectable)"); }

  /* N11 — exchange age: the frozen-reference alarm reads it directly instead of inferring a stop
   * from null stats (10 to 20 s with the window fallback). Small while exchanges flow, grows from
   * the first missing one, small again as soon as they resume. */
  reset("active"); { uint64_t age = 1;
    CHECK(!mt_bobi_ptp_exchange_age(&IMPL, 0, &age), "N11 no exchange yet: no age published"); }
  start_active(); run(30, true);
  { uint64_t a0 = 0, a1 = 0, a2 = 0;
    bool h0 = mt_bobi_ptp_exchange_age(&IMPL, 0, &a0);
    SILENT[0] = SILENT[1] = 1; run(5, true);
    bool h1 = mt_bobi_ptp_exchange_age(&IMPL, 0, &a1);
    SILENT[0] = SILENT[1] = 0; run(2, true);
    mt_bobi_ptp_exchange_age(&IMPL, 0, &a2);
    CHECK(h0 && a0 < 500000000ULL, "N11 exchanges flowing: age %.2f s", a0 / 1e9);
    CHECK(h1 && a1 >= 4900000000ULL && a1 <= 5500000000ULL, "N11 5 s without exchange: age %.2f s", a1 / 1e9);
    CHECK(a2 < 500000000ULL, "N11 exchanges back: age %.2f s", a2 / 1e9); }

  printf("\n%s\n", fails ? "ECHEC" : "TOUT OK");
  return fails ? 1 : 0;
}
