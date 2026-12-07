/* ── simulated hardware: ONE PHC shared by both PCI functions (established for the E810: both
 *    PFs write GLTSYN_* of the same source timer), no frequency clamp (ice 26.03 has none) ── */
static double T_s;            /* true time (s) */
static double P_ns;           /* the shared PHC (ns) */
static double OSC_PPM = 7.0;  /* intrinsic oscillator error, measured 2026-08-30 */
static double ADJ_PPM = 0.0;  /* rate correction written through adjust_freq */
static double R_ns; static long K_tick = 10000; static double K_freq_ppm = 0; static long g_refused = 0;
static long n_steps = 0, n_freq = 0;
static double rt_rate(void) { return 1.0 + (K_tick - 10000) / 10000.0 + (K_freq_ppm - 11.0) * 1e-6; }
static void advance(double dt) {
  P_ns += dt * 1e9 * (1.0 + (OSC_PPM + ADJ_PPM) * 1e-6);
  R_ns += dt * 1e9 * rt_rate();
  T_s += dt;
}
static uint64_t mt_timespec_to_ns(const struct timespec* ts) { return (uint64_t)ts->tv_sec * NS_PER_S + ts->tv_nsec; }
static void ns_to_ts(double v, struct timespec* ts) { uint64_t u = (uint64_t)v; ts->tv_sec = u / NS_PER_S; ts->tv_nsec = u % NS_PER_S; }
static long n_w[2]; /* hardware writes per port: the one-writer property is counted, not assumed */
static int rte_eth_timesync_adjust_time(uint16_t port_id, int64_t delta) { n_w[port_id & 1]++; P_ns += (double)delta; n_steps++; return 0; }
static int rte_eth_timesync_adjust_freq(uint16_t port_id, int64_t ppm) { n_w[port_id & 1]++; ADJ_PPM = ppm / 65536.0; n_freq++; return 0; }
static int rte_eth_timesync_read_time(uint16_t port_id, struct timespec* ts) { (void)port_id; ns_to_ts(P_ns, ts); return 0; }
static int rte_eth_timesync_read_rx_timestamp(uint16_t p, struct timespec* ts, uint32_t f) { (void)p; (void)f; ns_to_ts(P_ns, ts); return 0; }
static int rte_eth_timesync_read_tx_timestamp(uint16_t p, struct timespec* ts) { (void)p; ns_to_ts(P_ns, ts); return 0; }
static int sim_clock_gettime(clockid_t id, struct timespec* ts) { (void)id; ns_to_ts(R_ns, ts); return 0; }
#define clock_gettime sim_clock_gettime
static int sim_clock_adjtime(clockid_t id, struct timex* tx) {
  (void)id;
  if ((tx->modes & ADJ_TICK) && (tx->tick < 900000 / 100 || tx->tick > 1100000 / 100)) { g_refused++; errno = EINVAL; return -1; }
  if (tx->modes & ADJ_SETOFFSET) R_ns += (double)tx->time.tv_sec * 1e9 + (double)tx->time.tv_usec;
  if (tx->modes & ADJ_TICK) K_tick = tx->tick;
  if (tx->modes & ADJ_FREQUENCY) { double f = tx->freq / 65536.0; K_freq_ppm = f > 500 ? 500 : (f < -500 ? -500 : f); }
  return 0;
}
#define clock_adjtime sim_clock_adjtime
static uint64_t mt_get_tsc(struct mtl_main_impl* i) { (void)i; return (uint64_t)(T_s * 1e9); }
static uint64_t mt_get_monotonic_time(void) { return (uint64_t)(T_s * 1e9); }
static void rte_eal_alarm_cancel(void* f, void* a) { (void)f; (void)a; }
static int rte_eal_alarm_set(uint64_t us, void* f, void* a) { (void)us; (void)f; (void)a; return 0; }
#define rte_eal_alarm_cancel(f, a) rte_eal_alarm_cancel((void*)(f), (a))
#define rte_eal_alarm_set(u, f, a) rte_eal_alarm_set((u), (void*)(f), (a))
static void rte_ether_addr_copy(const struct rte_ether_addr* a, struct rte_ether_addr* b) { *b = *a; }
struct mtl_ptp_sync_notify_meta { int16_t master_utc_offset; int64_t delta; };
struct mtl_init_params { void* priv; void (*ptp_sync_notify)(void*, struct mtl_ptp_sync_notify_meta*); };
static struct mtl_init_params g_params;
static struct mtl_init_params* mt_get_user_params(struct mtl_main_impl* i) { (void)i; return &g_params; }
struct mtl_main_impl { struct mt_ptp_impl* ptp[MTL_PORT_MAX]; int nports; };
static struct mt_ptp_impl* mt_get_ptp(struct mtl_main_impl* i, enum mtl_port p) { return i->ptp[p]; }
static int mt_num_ports(struct mtl_main_impl* i) { return i->nports; }
/* parse-side stubs: Sync / Follow_Up / Delay_Resp are not simulated as messages here, the
 * exchanges reach ptp_parse_result directly (begin/end in the scenarios) */
#define rte_memcpy memcpy
struct mt_interface { uint64_t (*ptp_get_time_fn)(struct mtl_main_impl*, enum mtl_port); };
static struct mt_interface g_if[8];
static struct mt_interface* mt_if(struct mtl_main_impl* i, enum mtl_port p) { (void)i; return &g_if[p]; }
static bool mt_user_ptp_tsc_source(struct mtl_main_impl* i) { (void)i; return false; }
static bool mt_user_ptp_time_fn(struct mtl_main_impl* i) { (void)i; return false; }
static const char* ptp_mode_str(enum mt_ptp_l_mode m) { (void)m; return "l4"; }
struct mt_ptp_follow_up_msg; struct mt_ptp_delay_resp_msg;
static void ptp_parse_sync(struct mt_ptp_impl* p, struct mt_ptp_sync_msg* m, bool v, enum mt_ptp_l_mode mo, uint16_t t) { (void)p; (void)m; (void)v; (void)mo; (void)t; }
static void ptp_parse_follow_up(struct mt_ptp_impl* p, struct mt_ptp_follow_up_msg* m) { (void)p; (void)m; }
static int ptp_parse_delay_resp(struct mt_ptp_impl* p, struct mt_ptp_delay_resp_msg* m) { (void)p; (void)m; return 0; }
static int n_notice; static char last_notice[512];
#undef notice
#define notice(...) do { n_notice++; snprintf(last_notice, sizeof(last_notice), __VA_ARGS__); if (getenv("BANC_VERBOSE")) fprintf(stderr, "%.1f ", T_s), fprintf(stderr, __VA_ARGS__); } while (0)
