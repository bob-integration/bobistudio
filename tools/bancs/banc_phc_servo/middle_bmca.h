/* stubs around the real code under test (domain filter, Announce parse, BMCA shadow, mt_ptp_parse):
 * the rest of the protocol only counts calls; two PTP instances = the two ports of a 2022-7 pair */
#include <pthread.h>
#define rte_memcpy memcpy
struct mtl_main_impl { struct mt_ptp_impl* ptp[MTL_PORT_MAX]; int nports; };
static struct mt_ptp_impl* mt_get_ptp(struct mtl_main_impl* i, enum mtl_port p) { return i->ptp[p]; }
static int mt_num_ports(struct mtl_main_impl* i) { return i->nports; }
struct mt_interface { uint64_t (*ptp_get_time_fn)(struct mtl_main_impl*, enum mtl_port); };
static struct mt_interface g_if[8];
static struct mt_interface* mt_if(struct mtl_main_impl* i, enum mtl_port p) { (void)i; return &g_if[p]; }
static bool mt_user_ptp_tsc_source(struct mtl_main_impl* i) { (void)i; return false; }
static bool mt_user_ptp_time_fn(struct mtl_main_impl* i) { (void)i; return false; }
static uint64_t ptp_from_eth(struct mtl_main_impl* i, enum mtl_port p) { (void)i; (void)p; return 0; }
static const char* ptp_mode_str(enum mt_ptp_l_mode m) { (void)m; return "l4"; }
static void ptp_print_port_id(enum mtl_port p, struct mt_ptp_port_id* id) { (void)p; (void)id; }
static double T_s = 1000;
static uint64_t mt_get_monotonic_time(void) { return (uint64_t)(T_s * 1e9); }
struct mt_ptp_follow_up_msg; struct mt_ptp_delay_resp_msg;
static int n_sync[2], n_fu, n_dresp;
static void ptp_parse_sync(struct mt_ptp_impl* p, struct mt_ptp_sync_msg* m, bool v, enum mt_ptp_l_mode mo, uint16_t t) { (void)m; (void)v; (void)mo; (void)t; n_sync[p->port]++; }
static void ptp_parse_follow_up(struct mt_ptp_impl* p, struct mt_ptp_follow_up_msg* m) { (void)p; (void)m; n_fu++; }
static int ptp_parse_delay_resp(struct mt_ptp_impl* p, struct mt_ptp_delay_resp_msg* m) { (void)p; (void)m; n_dresp++; return 0; }
/* the shadow's log lines are what operators read: count them, keep the last one */
static int n_notice, n_holdover;
static char last_notice[512];
#undef notice
#define notice(...) do { n_notice++; snprintf(last_notice, sizeof(last_notice), __VA_ARGS__); } while (0)
#undef warn
#define warn(...) do { g_warn++; if (strstr(#__VA_ARGS__, "holdover")) n_holdover++; } while (0)
