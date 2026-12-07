#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <math.h>
#include <inttypes.h>
#include <errno.h>
#include <time.h>
#include <sys/timex.h>
#define NS_PER_S 1000000000ull
#define RTE_MAX(a, b) ((a) > (b) ? (a) : (b))
#define RTE_MIN(a, b) ((a) < (b) ? (a) : (b))
#define MTL_MAY_UNUSED(x) (void)(x)
#define MT_USDT_PTP_RESULT(...) do {} while (0)
#define MT_USDT_PTP_MSG(...) do {} while (0)
static long g_warn = 0, g_err = 0;
#define dbg(...) do {} while (0)
#define info(...) do {} while (0)
#define notice(...) do {} while (0)
#define warn(...) do { g_warn++; if (getenv("BANC_VERBOSE")) fprintf(stderr, __VA_ARGS__); } while (0)
#define err(...) do { g_err++; } while (0)
enum servo_state { UNLOCKED, JUMP, LOCKED };
struct mt_rxq_entry; struct mt_rx_flow_rsp; struct rte_mempool; struct mt_sch_tasklet_impl;
struct mtl_main_impl;
struct rte_ether_addr { uint8_t addr_bytes[6]; };
struct rte_ipv4_hdr { uint8_t raw[20]; };
struct rte_udp_hdr { uint8_t raw[8]; };
#define MTL_IP_ADDR_LEN 4
struct mt_ptp_tmstamp { uint16_t sec_msb; uint32_t sec_lsb; uint32_t ns; };
struct mt_ipv4_udp { uint8_t raw[64]; };

/* DPDK atomics and MTL helpers used by the v26.09 code (single-threaded bench: plain ints) */
typedef struct { volatile int32_t cnt; } rte_atomic32_t;
static inline int rte_atomic32_test_and_set(rte_atomic32_t* v) { if (v->cnt) return 0; v->cnt = 1; return 1; }
static inline void rte_atomic32_clear(rte_atomic32_t* v) { v->cnt = 0; }
static inline int32_t rte_atomic32_read(const rte_atomic32_t* v) { return v->cnt; }
static inline void rte_atomic32_set(rte_atomic32_t* v, int32_t x) { v->cnt = x; }
#define mt_memcpy memcpy
