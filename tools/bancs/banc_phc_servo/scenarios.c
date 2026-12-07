/* ── scenarios: two instances, ONE shared PHC, exchanges interleaved as on the wire ── */
static struct mt_ptp_impl P0, P1;
static double NOISE_NS = 50.0, D_NS = 150.0;
static unsigned long long rng = 88172645463325252ULL;
static double urand(void) { rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17; return (rng >> 11) * (1.0 / 9007199254740992.0); }
static double gauss(void) { double u = urand() + 1e-12, v = urand(); return sqrt(-2 * log(u)) * cos(6.283185307 * v); }
static double true_ns(void) { return T_s * 1e9; }
static void init_one(struct mt_ptp_impl* p, int port, bool phc2sys) {
  memset(p, 0, sizeof(*p));
  p->port = port; p->port_id = port; p->coefficient = 1.0;
  p->kp = MT_PTP_DEFAULT_KP; p->ki = MT_PTP_DEFAULT_KI; p->use_pi = true; p->t2_mode = MT_PTP_L4;
  p->phc2sys_active = phc2sys;
  p->phc2sys.realtime_hz = 100; p->phc2sys.realtime_nominal_tick = 10000;
}
static void reset(void) {
  init_one(&P0, 0, true); init_one(&P1, 1, false);
  T_s = 1000.0; P_ns = true_ns() + 2.5e6; R_ns = P_ns; ADJ_PPM = 0; K_tick = 10000; K_freq_ppm = 0;
  g_refused = 0; g_warn = 0; g_err = 0; n_steps = 0; n_freq = 0; NOISE_NS = 50.0;
  rng = 88172645463325252ULL;
}
static void begin(struct mt_ptp_impl* p, double err_t2) {
  double off = P_ns - true_ns();
  p->t1 = (uint64_t)true_ns();
  p->t2 = (uint64_t)(true_ns() + D_NS + off + NOISE_NS * gauss() + err_t2);
}
static void end(struct mt_ptp_impl* p) {
  if (!p->t1) return;
  double off = P_ns - true_ns();                 /* the OTHER instance may have moved the PHC */
  double ts = true_ns() + 1e6;
  p->t3 = (uint64_t)(ts + off + NOISE_NS * gauss());
  p->t4 = (uint64_t)(ts + D_NS);
  ptp_parse_result(p);
  p->t1 = p->t2 = p->t3 = p->t4 = 0;
}
/* metrics */
static double m_max, m_bad_s, m_tot_s;
static void sample(double dt) {
  double e = fabs(P_ns - true_ns());
  if (e > m_max) m_max = e;
  if (e > 1000) m_bad_s += dt;
  m_tot_s += dt;
}
static double ERR0 = 0, ERR1 = 0;   /* t2 error injected on the next begin() of port 0 / 1 */
static int BURST0 = 0, BURST1 = 0;  /* number of next exchanges carrying a random +/-BURST_NS error */
static double BURST_NS = 5e6;
static int BLUE_SILENT = 0;
static void run(double secs, bool measure) {
  const double h = 0.0625;            /* half of the 125 ms sync interval */
  for (double t = 0; t < secs - 1e-9; t += 2 * h) {
    advance(h); { double e = ERR0; ERR0 = 0; if (BURST0 > 0) { BURST0--; e += (urand() * 2 - 1) * BURST_NS; } begin(&P0, e); } end(&P1);
    if (measure) sample(h);
    advance(h); { double e = ERR1; ERR1 = 0; if (BURST1 > 0) { BURST1--; e += (urand() * 2 - 1) * BURST_NS; } if (!BLUE_SILENT) begin(&P1, e); } end(&P0);
    if (measure) sample(h);
  }
}
static void report(const char* nom) {
  printf("%s red_delta=[%.2g..%.2g] blue_delta=[%.2g..%.2g] ", nom, (double)P0.stat_delta_min, (double)P0.stat_delta_max, (double)P1.stat_delta_min, (double)P1.stat_delta_max);
  printf("final_ns=%.0f max_ns=%.0f bad_pct=%.2f steps=%ld rej0=%d rej1=%d warn=%ld rt_err_ms=%.3f adj_ppm=%.1f\n",
         fabs(P_ns - true_ns()), m_max, 100.0 * m_bad_s / (m_tot_s > 0 ? m_tot_s : 1), n_steps,
         P0.stat_result_err, P1.stat_result_err, g_warn, (R_ns - P_ns) / 1e6, ADJ_PPM);
}
static void scenario(const char* nom, void (*perturb)(void), double hold_s) {
  reset(); BURST0 = BURST1 = 0; run(120, false);            /* acquisition + settle */
  m_max = 0; m_bad_s = 0; m_tot_s = 0; n_steps = 0; P0.stat_result_err = P1.stat_result_err = 0;
  P0.stat_delta_min = P1.stat_delta_min = INT64_MAX; P0.stat_delta_max = P1.stat_delta_max = INT64_MIN;
  if (perturb) perturb();
  run(hold_s, true);
  report(nom);
}
static void p_red25(void) { ERR0 = 25e6; }
static void p_blue25(void) { ERR1 = 25e6; }
static void p_burst(void) { BURST0 = BURST1 = 8; }        /* 1 s of +/-5 ms on both ports */
static void p_burst_red(void) { BURST0 = 8; }
static void p_sust(void) { BURST0 = BURST1 = 120 * 8; BURST_NS = 3e6; }  /* 2 min of +/-3 ms on both */
static void p_silent(void) { BLUE_SILENT = 1; ERR0 = 25e6; } /* refuted attempt: blue writes nothing */
static void p_noisy(void) { NOISE_NS = 20000; }           /* 20 us jitter, kept for the whole run */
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
  BLUE_SILENT = 0;
  return 0;
}
