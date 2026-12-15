// SPDX-License-Identifier: GPL-2.0
//
// Per-process and per-container I/O for the "Full Node overview" Grafana dashboard.
//
// Network: Linux has no per-process network counters, so this counts the
// payload bytes processes actually send/receive at the socket layer (TCP + UDP,
// IPv4 + IPv6). Bytes are keyed both by the thread-group leader's comm (matches
// process-exporter's "{{.Comm}}" groupname) and by cgroup (= Docker container),
// and work the same for host processes, bridge- and host-networked containers.
//
// Files: bytes read/written through ext4 and FUSE (the mergerfs /media pool)
// by cgroup. Hooking the filesystems' read_iter/write_iter attributes I/O to the
// container that issued it; block-layer/cgroup io.stat would charge all /media
// I/O to the mergerfs daemon instead. Page-cache hits count as reads; mmap I/O
// is not seen.
//
// Hooks were chosen to load on any kernel >= 5.15: fentry/fexit are only used
// on functions whose arguments we read have been stable for years, and the
// pre-6.5-only tcp_sendpage uses a kprobe (a failed kprobe attach is non-fatal
// in ebpf_exporter, a missing fentry target would fail the whole object).

#include <vmlinux.h>
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include <bpf/bpf_core_read.h>
#include <bpf/bpf_endian.h>
#include "maps.bpf.h"

#define AF_INET 2
#define AF_INET6 10

#define IP4(a, b, c, d) (((u32)(a) << 24) | ((u32)(b) << 16) | ((u32)(c) << 8) | (u32)(d))

// The host's own LAN address; the home LAN is the /24 around it. Every other
// private range is treated as a Docker network. Override at build time with
// -DHOST_IP='IP4(...)' for another host.
#ifndef HOST_IP
#define HOST_IP IP4(192, 168, 0, 237)
#endif
#define LAN_MASK 0xffffff00

enum pn_direction { DIR_RX = 0, DIR_TX = 1 };
enum pn_proto { PROTO_TCP = 0, PROTO_UDP = 1 };
enum pn_peer { PEER_LOCAL = 0, PEER_DOCKER = 1, PEER_LAN = 2, PEER_INTERNET = 3 };
enum pn_fs { FS_EXT4 = 0, FS_FUSE = 1 };

struct key_t {
    char comm[16];
    u8 direction;
    u8 proto;
    u8 peer;
};

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 8192);
    __type(key, struct key_t);
    __type(value, u64);
} process_network_bytes_total SEC(".maps");

// u64 fields only, so the keys have no padding for ebpf_exporter to decode.
struct cgroup_net_key_t {
    u64 cgroup_id;
    u64 direction;
    u64 peer;
};

struct cgroup_file_key_t {
    u64 cgroup_id;
    u64 direction;
    u64 fs;
};

// LRU: containers get a new cgroup on every recreate, so stale ones age out.
struct {
    __uint(type, BPF_MAP_TYPE_LRU_HASH);
    __uint(max_entries, 16384);
    __type(key, struct cgroup_net_key_t);
    __type(value, u64);
} cgroup_network_bytes_total SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_LRU_HASH);
    __uint(max_entries, 16384);
    __type(key, struct cgroup_file_key_t);
    __type(value, u64);
} cgroup_file_bytes_total SEC(".maps");

// Per-thread state for the tcp_recvmsg call in progress; see tcp_cleanup_rbuf.
struct tcp_rx_state {
    struct sock *sk;
    long copied;
};

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 16384);
    __type(key, u64);
    __type(value, struct tcp_rx_state);
} tcp_rx_inflight SEC(".maps");

static __always_inline u8 classify_v4(u32 addr_be)
{
    u32 a = bpf_ntohl(addr_be);

    if ((a >> 24) == 127 || a == 0 || a == HOST_IP)
        return PEER_LOCAL;
    if ((a & LAN_MASK) == (HOST_IP & LAN_MASK) || (a >> 28) == 0xe || a == 0xffffffff
        || (a & 0xffff0000) == IP4(169, 254, 0, 0))
        return PEER_LAN;
    if ((a >> 24) == 10 || (a & 0xfff00000) == IP4(172, 16, 0, 0) || (a & 0xffff0000) == IP4(192, 168, 0, 0))
        return PEER_DOCKER;
    return PEER_INTERNET;
}

static __always_inline u8 classify_v6(const struct in6_addr *addr)
{
    u32 w0 = bpf_ntohl(addr->in6_u.u6_addr32[0]);
    u32 w1 = addr->in6_u.u6_addr32[1];
    u32 w2 = bpf_ntohl(addr->in6_u.u6_addr32[2]);
    u32 w3 = bpf_ntohl(addr->in6_u.u6_addr32[3]);

    if (w0 == 0 && w1 == 0) {
        if (w2 == 0x0000ffff)
            return classify_v4(addr->in6_u.u6_addr32[3]);
        if (w2 == 0 && (w3 == 0 || w3 == 1))
            return PEER_LOCAL;
    }
    // Link-local, ULA and multicast all stay inside the home network.
    if ((w0 & 0xffc00000) == 0xfe800000 || (w0 & 0xfe000000) == 0xfc000000 || (w0 >> 24) == 0xff)
        return PEER_LAN;
    return PEER_INTERNET;
}

static __always_inline u8 classify_sk(struct sock *sk)
{
    u16 family = BPF_CORE_READ(sk, __sk_common.skc_family);

    if (family == AF_INET)
        return classify_v4(BPF_CORE_READ(sk, __sk_common.skc_daddr));
    if (family == AF_INET6) {
        struct in6_addr addr;
        BPF_CORE_READ_INTO(&addr, sk, __sk_common.skc_v6_daddr);
        return classify_v6(&addr);
    }
    return PEER_LOCAL;
}

// Unconnected UDP sockets carry the destination in msg_name (a kernel copy).
static __always_inline u8 classify_msg(struct sock *sk, struct msghdr *msg)
{
    void *name = BPF_CORE_READ(msg, msg_name);
    u16 family = 0;

    if (!name)
        return classify_sk(sk);

    bpf_probe_read_kernel(&family, sizeof(family), name);
    if (family == AF_INET) {
        struct sockaddr_in sin = {};
        bpf_probe_read_kernel(&sin, sizeof(sin), name);
        return classify_v4(sin.sin_addr.s_addr);
    }
    if (family == AF_INET6) {
        struct sockaddr_in6 sin6 = {};
        bpf_probe_read_kernel(&sin6, sizeof(sin6), name);
        return classify_v6(&sin6.sin6_addr);
    }
    return classify_sk(sk);
}

static __always_inline u8 classify_skb_src(struct sk_buff *skb)
{
    unsigned char *head = BPF_CORE_READ(skb, head);
    u16 nh = BPF_CORE_READ(skb, network_header);
    u8 version = 0;

    bpf_probe_read_kernel(&version, sizeof(version), head + nh);
    version >>= 4;

    if (version == 4) {
        u32 saddr = 0;
        bpf_probe_read_kernel(&saddr, sizeof(saddr), head + nh + __builtin_offsetof(struct iphdr, saddr));
        return classify_v4(saddr);
    }
    if (version == 6) {
        struct in6_addr saddr = {};
        bpf_probe_read_kernel(&saddr, sizeof(saddr), head + nh + __builtin_offsetof(struct ipv6hdr, saddr));
        return classify_v6(&saddr);
    }
    return PEER_LOCAL;
}

static __always_inline int account(u64 bytes, u8 direction, u8 proto, u8 peer)
{
    struct task_struct *task = (struct task_struct *) bpf_get_current_task();
    struct task_struct *leader = BPF_CORE_READ(task, group_leader);
    struct key_t key = {};
    struct cgroup_net_key_t cg_key = {
        .cgroup_id = bpf_get_current_cgroup_id(),
        .direction = direction,
        .peer = peer,
    };

    bpf_probe_read_kernel_str(&key.comm, sizeof(key.comm), &leader->comm);
    key.direction = direction;
    key.proto = proto;
    key.peer = peer;

    increment_map(&process_network_bytes_total, &key, bytes);
    increment_map(&cgroup_network_bytes_total, &cg_key, bytes);
    return 0;
}

static __always_inline int account_file(long bytes, u8 direction, u8 fs)
{
    struct cgroup_file_key_t key = {
        .cgroup_id = bpf_get_current_cgroup_id(),
        .direction = direction,
        .fs = fs,
    };

    if (bytes <= 0)
        return 0;

    increment_map(&cgroup_file_bytes_total, &key, bytes);
    return 0;
}

SEC("fexit/tcp_sendmsg")
int BPF_PROG(tcp_sendmsg_exit, struct sock *sk, struct msghdr *msg, size_t size, int ret)
{
    if (ret <= 0)
        return 0;
    return account(ret, DIR_TX, PROTO_TCP, classify_sk(sk));
}

// sendfile()/splice() on kernels < 6.5 (newer ones go through tcp_sendmsg).
SEC("kprobe/tcp_sendpage")
int BPF_KPROBE(tcp_sendpage_entry, struct sock *sk, struct page *page, int offset, size_t size)
{
    if (!size)
        return 0;
    return account(size, DIR_TX, PROTO_TCP, classify_sk(sk));
}

// tcp_cleanup_rbuf() runs with the *cumulative* bytes copied so far, possibly
// several times per tcp_recvmsg() under load, so count only the increase since
// the previous call within the same tcp_recvmsg(). Only arg0 of tcp_recvmsg is
// read, which keeps these hooks independent of its kernel-specific signature.
SEC("fentry/tcp_recvmsg")
int BPF_PROG(tcp_recvmsg_entry, struct sock *sk)
{
    u64 tid = bpf_get_current_pid_tgid();
    struct tcp_rx_state state = { .sk = sk, .copied = 0 };

    bpf_map_update_elem(&tcp_rx_inflight, &tid, &state, BPF_ANY);
    return 0;
}

SEC("fexit/tcp_recvmsg")
int BPF_PROG(tcp_recvmsg_exit, struct sock *sk)
{
    u64 tid = bpf_get_current_pid_tgid();

    bpf_map_delete_elem(&tcp_rx_inflight, &tid);
    return 0;
}

SEC("fentry/tcp_cleanup_rbuf")
int BPF_PROG(tcp_cleanup_rbuf_entry, struct sock *sk, int copied)
{
    u64 tid = bpf_get_current_pid_tgid();
    struct tcp_rx_state *state;
    long bytes = copied;

    if (copied <= 0)
        return 0;

    state = bpf_map_lookup_elem(&tcp_rx_inflight, &tid);
    if (state && state->sk == sk) {
        if (copied <= state->copied)
            return 0;
        bytes = copied - state->copied;
        state->copied = copied;
    }

    return account(bytes, DIR_RX, PROTO_TCP, classify_sk(sk));
}

// udpv6_sendmsg() hands IPv4(-mapped) destinations to udp_sendmsg(); count
// those once, in udpv6_sendmsg.
SEC("fexit/udp_sendmsg")
int BPF_PROG(udp_sendmsg_exit, struct sock *sk, struct msghdr *msg, size_t len, int ret)
{
    if (ret <= 0 || BPF_CORE_READ(sk, __sk_common.skc_family) == AF_INET6)
        return 0;
    return account(ret, DIR_TX, PROTO_UDP, classify_msg(sk, msg));
}

SEC("fexit/udpv6_sendmsg")
int BPF_PROG(udpv6_sendmsg_exit, struct sock *sk, struct msghdr *msg, size_t len, int ret)
{
    if (ret <= 0)
        return 0;
    return account(ret, DIR_TX, PROTO_UDP, classify_msg(sk, msg));
}

// Called once per datagram returned by udp_recvmsg()/udpv6_recvmsg().
SEC("fentry/skb_consume_udp")
int BPF_PROG(skb_consume_udp_entry, struct sock *sk, struct sk_buff *skb, int len)
{
    if (len <= 0)
        return 0;
    return account(len, DIR_RX, PROTO_UDP, classify_skb_src(skb));
}

// File I/O. Overlay (container rootfs) calls into ext4 in the caller's context,
// so it is counted once; mergerfs' own ext4 I/O lands on its media.mount cgroup.
SEC("fexit/ext4_file_read_iter")
int BPF_PROG(ext4_file_read_iter_exit, struct kiocb *iocb, struct iov_iter *to, ssize_t ret)
{
    return account_file(ret, DIR_RX, FS_EXT4);
}

SEC("fexit/ext4_file_write_iter")
int BPF_PROG(ext4_file_write_iter_exit, struct kiocb *iocb, struct iov_iter *from, ssize_t ret)
{
    return account_file(ret, DIR_TX, FS_EXT4);
}

SEC("fexit/fuse_file_read_iter")
int BPF_PROG(fuse_file_read_iter_exit, struct kiocb *iocb, struct iov_iter *to, ssize_t ret)
{
    return account_file(ret, DIR_RX, FS_FUSE);
}

SEC("fexit/fuse_file_write_iter")
int BPF_PROG(fuse_file_write_iter_exit, struct kiocb *iocb, struct iov_iter *from, ssize_t ret)
{
    return account_file(ret, DIR_TX, FS_FUSE);
}

char LICENSE[] SEC("license") = "GPL";
