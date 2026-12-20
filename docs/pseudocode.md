# PSEUDOCODE

## 0. Notation

Server condition table `SCT` holds one row per backend:

```
SCT[s_i] = (name, MAC_i, C_i, mem_cap_i, mem_used_i, cpu_util_i, D_i, t_i,
            reserved_cpu_ms_i, reserved_mem_mb_i)
```

| Symbol      | Meaning                                                                                      |
| ----------- | -------------------------------------------------------------------------------------------- |
| `s_i`       | Name/IP of server of index "i", e.g. `10.0.1.1` (note: data-plane IP, not control-plane one) |
| `MAC_i`     | MAC from topology config (data-plane)                                                        |
| `C_i`       | CFS quota in cores (`cpu_quota / cpu_period`)                                                |
| `P_i`       | CPU utilization ratio (`cpu_util`)                                                           |
| `M_i`       | Memory utilization `mem_used / mem_cap`                                                      |
| `D_i`       | Server delay (ms)                                                                            |
| `t_i`       | Server response time (ms)                                                                    |
| `lambda_j`  | Request resources demand `(r_CPU, r_MEM)` in `(cpu_ms, mem_mb)`                              |
| `delta`     | High-load Z-score threshold, default is `0.842` (from articles)                              |
| `xi`        | High-load grade penalty, default is `0.5` (from articles)                                    |
| `S_hat_C`   | Servers that pass the capacity admission filter                                              |
| `VIP`       | `10.0.0.100` with MAC `02:a0:00:00:00:64` (set in topology file)                             |
| Control IPs | `10.0.10.x` for HTTP `/stats` scrapes                                                        |

Request resources profiles: VIP port `8080` selects `ld` (`cpu_ms=80`, `mem_mb=32`); port `8081` selects `sd` (`cpu_ms=20`, `mem_mb=8`). DNAT always rewrites the backend TCP port to `8080` - so that servers always get rquests on their listening ports.

---

## 1. ERA selection

### Function 1: Admission

```
func admittable(row, r_CPU, r_MEM):
    if mem_cap - mem_used < r_MEM:
        return false
    free_cpu = max(0, 1 - cpu_util)
    available_cpu_ms_s = free_cpu * C_i * 1000
    return available_cpu_ms_s >= r_CPU
```

A server is admitted only if free memory covers `r_MEM` and spare CPU capacity covers `r_CPU`.

### Function 2: Pearson correlation and PCC weights

```
func pearson(xs, ys):
    if length(xs) < 2 or length(xs) != length(ys):
        return 0
    calculate means mx, my
    rho = sum((x - mx) * (y - my))
          / (sqrt(sum((x - mx)^2)) * sqrt(sum((y - my)^2)))
    if either denominator is ~ 0:
        return 0
    return rho

func pcc_weights(D, P, M, t):
    if length(t) < 2:
        return (1/3, 1/3, 1/3)
    corr = (abs(pearson(D, t)), abs(pearson(P, t)), abs(pearson(M, t))) // what causes the increased response time? or what affects response time "t" the most?
    if sum(corr) ~ 0:
        return (1/3, 1/3, 1/3)  // if corr is uninformative - use equal weights
    return corr / sum(corr)     // (w1, w2, w3) for delay, CPU, memory
```

Pearson correlation reminder explanation from Google: Pearson correlation (Pearson's *r*) **measures the strength and direction of a linear relationship between two continuous variables on a scale from -1 to +1**. A value near **+1** means both variables tend to rise together, **-1** means one rises as the other falls, and **0** means no linear trend. [[1](https://en.wikipedia.org/wiki/Pearson_correlation_coefficient), [2](https://www.sciencedirect.com/topics/computer-science/pearson-correlation), [3](https://www.statisticssolutions.com/free-resources/directory-of-statistical-analyses/pearsons-correlation-coefficient/), [4](https://www.socscistatistics.com/tests/pearson/)]

### Function 3: Min-max normalize

```
func normalize_min_max_max_max(values):
    if values is empty:
        return empty
    lo = min(values); hi = max(values)
    if hi - lo ~ 0:
        return zeros of same length
    return [(v - lo) / (hi - lo) for v in values]
```

After this step, the best (lowest raw) value maps to 0 and the worst maps to 1, so a smaller grade is better - we want to select a server with the most spare capacity.

### Function 4: Select best server (sewing everything together)

```
func select_best_server(SCT, r_CPU, r_MEM, delta, xi, allow_fallback):
    S_hat_C = empty set of servers
    for each (ip, row) in SCT:
        if admittable(row, r_CPU, r_MEM):
            append (ip, row) to S_hat_C
        else:
            record ip as rejected because of insufficient capacity

    if S_hat_C is empty and allow_fallback:
        mark fallback
        S_hat_C = all servers in SCT
    if S_hat_C is empty:
        return none

    for each (ip, row) in S_hat_C:
        P = max(0, cpu_util)
        M = max(0, mem_used / mem_cap)
        D = max(0, delay)
        t = max(0, resp_time)

    (mean_P, std_P) = mean and std (population) of all P
    (mean_M, std_M) = mean and std (population) of all M
    (w1, w2, w3) = pcc_weights(all D, all P, all M, all t)

    D_norm = normalize_min_max_max_max(all D)
    P_norm = normalize_min_max_max_max(all P)
    M_norm = normalize_min_max_max_max(all M)

    ranked = empty
    for each candidate i in S_hat_C:
        z_CPU = (P_i - mean_P) / std_P     // 0 if std_P ~ 0
        z_MEM = (M_i - mean_M) / std_M     // 0 if std_M ~ 0
        high_load = max(z_CPU, z_MEM) > delta
        grade = w1 * D_norm_i + w2 * P_norm_i + w3 * M_norm_i
        if high_load:
            grade = grade + xi
        append (grade, ip, row) to ranked

    sort ranked by grade ascending
    return server with the smallest grade
```

### Function 5: Profile demand

```
func profile_for_vip_port(profiles, dst_port, default):
    for each (name, prof) in profiles:
        if prof.vip_port == dst_port:
            return name
    return default

func profile_demand(profiles, name):
    prof = profiles[name]
    return (prof.cpu_ms, prof.mem_mb)
```

The VIP TCP destination port tags the request resources demand profile. OpenFlow cannot see HTTP query parameters (first we get TCP SYN packets, we'd have to wait for HTTP packets - at least in my understanding to get the request profiles from the query parameters), so the port acts as an L4 signal for `lambda_j`.

---

## 2. Ryu controller

### Function 6: Controller init

```
func LoadBalancer_init:
    load topology.yaml
    read VIP, vip_mac, server_port, profiles, era.delta, era.xi
    for i in 0 .. server_count-1:
        data_ip = 10.0.1.(i+start)
        SCT[data_ip] = {
            name, MAC from topology, control_ip 10.0.10.(i+start),
            mem_cap, C_i, zeros for live metrics and reservations
        }
    start background thread metrics_loop
```

MACs are taken from a rule: (`02:a0:01:00:00:{host}`), so VIP DNAT does not wait to learn all of the MACs, instead it knows them from the start and can route (load-balance) to a specific server.

### Function 7: Metrics scrape

```
func metrics_loop:
    loop forever:
        refresh_metrics()
        sleep metrics_poll_interval // default 0.5s

func refresh_metrics:
    now = current time
    for each (data_ip, row) in SCT:
        raw = HTTP GET http://row.control_ip:8080/stats
        if scrape failed:
            row.metrics_ok = false
            continue
        (mem_used, cpu_util, C_i, mem_cap) = derive_usage(raw, row, previous sample, now)
        update SCT row from derived usage and raw.delay_ms / raw.resp_time_ms
        row.metrics_ok = true
        store (now, cpu_usage_usec) as previous sample for data_ip

func derive_usage(raw, row, prev, now):
    cgroup = raw.cgroup
    mem_used = cgroup.memory_current_bytes converted to MiB
    cpu_util = empty
    if prev exists and cpu_usage_usec increased:
        dt = now - prev.ts
        d_usec = cpu_usage_usec - prev.cpu_usage_usec
        cores = cgroup.cpu_quota_cores or row.C_i
        cpu_util = (d_usec / (dt * 1_000_000)) / cores
    return mem_used, cpu_util, cores, mem_cap
```

### Function 8: SCT view and reservations

```
func sct_for_era:
    view = empty
    for each (ip, row) in SCT:
        copy = row
        copy.mem_used = mem_used + reserved_mem_mb
        reserved_frac = reserved_cpu_ms / (C_i * 1000)
        copy.cpu_util = min(1.5, cpu_util + max(0, reserved_frac))
        view[ip] = copy
    return view

func reserve(row, r_CPU, r_MEM):
    row.reserved_cpu_ms += r_CPU
    row.reserved_mem_mb += r_MEM
    schedule release_later(row, r_CPU, r_MEM)

func release_later(row, r_CPU, r_MEM):
    sleep max(1.0, r_CPU / 1000 * 4)
    row.reserved_cpu_ms = max(0, reserved_cpu_ms - r_CPU)
    row.reserved_mem_mb = max(0, reserved_mem_mb - r_MEM)
```

Reservations make ERA see in-flight demand before `/stats` catches up (since stats refresh only every 0.5s). They decay after a short delay.

### Function 9: Switch connect (table-miss)

```
on switch_features(datapath):
    remember datapath
    mac_to_port[dpid] = empty map
    install FlowMod:
        priority 0
        match anything
        action: output to controller (full packet)
```

Until a more specific rule exists, every packet is sent to the controller to determine what to do with it (as PacketIn).

### Function 10: PacketIn dispatch

```
on PacketIn(msg):
    eth = Ethernet header of msg
    if eth is missing or LLDP:
        return
    mac_to_port[dpid][eth.src] = in_port

    if eth is ARP:
        if handle_vip_arp succeeds:
            return
        l2_forward(...)
        return

    ip = IPv4 header
    if ip exists and ip.dst == VIP:
        handle_vip(...)
        return

    l2_forward(...)
```

PacketIn always updates L2 MAC->port table. Server MACs themselves come from topology at controller start. VIP ARP and VIP IPv4 are handled by the controller since there's no actual device with that MAC and IP. Everything else is usual forwarding.

### Function 11: VIP ARP

```
func handle_vip_arp(datapath, in_port, pkt, eth):
    arp = ARP header
    if arp is not a request for VIP:
        return false
    build ARP reply:
        eth.src = vip_mac, eth.dst = requester MAC
        arp: VIP is-at vip_mac
    PacketOut reply on in_port
    return true
```

Clients resolve the VIP to `vip_mac` - the controller always answers such VIP ARP rqeuests.

### Function 12: VIP request assignment and NAT

```
func handle_vip(datapath, in_port, pkt, eth, ip, msg):
    tcp = TCP header if present
    dst_port = tcp.dst_port if TCP else none
    (profile, r_CPU, r_MEM) = resolve_profile(dst_port)

    key = (dpid, ip.src, ip.dst, proto, tcp.src_port, tcp.dst_port) // non-TCP uses proto and zeros for ports

    if key already mapped to a backend:
        server_ip = sticky backend // do not run ERA again
    else:
        clear stale affinity for key
        view = sct_for_era()
        if view is empty:
            drop
        (server_ip, row) = select_best_server(view, r_CPU, r_MEM, delta, xi, fallback=true)
        if no server:
            drop
        remember affinity key -> server_ip
        reserve(row, r_CPU, r_MEM)

    server_MAC = SCT[server_ip].MAC
    out_port = mac_to_port[dpid][server_MAC]

    actions_fwd:
        set eth_dst = server_MAC
        set eth_src = vip_mac
        set ipv4_dst = server_ip // DNAT
        if TCP and dst_port != backend_port:
            set tcp_dst = backend_port // 8081 -> 8080
        output out_port

    match_fwd: this client 5-tuple toward VIP
    install FlowMod priority 10, idle timeout 30 s, actions_fwd

    actions_rev:
        set eth_src = vip_mac
        set eth_dst = client MAC
        set ipv4_src = VIP // SNAT
        if TCP and original VIP port != backend_port:
            set tcp_src = original VIP port // 8080 -> 8081
        output in_port

    match_rev: server_ip -> client, TCP backend_port / client port
    install FlowMod priority 10, idle timeout 30 s, actions_rev

    PacketOut the rewritten first packet with actions_fwd
```

The first PacketIn of a TCP connection runs ERA (unless affinity already exists). Later segments of the same 5-tuple hit the installed flows, so the handshake cannot hop to a different backend.

### Function 13: L2 forward

```
func l2_forward(datapath, in_port, eth, msg):
    out_port = mac_to_port[dpid][eth.dst] or FLOOD
    actions = output out_port
    if out_port is not FLOOD:
        install FlowMod priority 1, match eth_dst, action output out_port
        idle timeout 30 s
    PacketOut original packet with actions
```

Unknown destinations are flooded. Once a MAC is seen on a port, later frames for that MAC skip the controller.

---

## 3. End-to-end flow

```mermaid
flowchart LR
  Client["Client 10.0.0.1"] --> Core["s1 OpenFlow"]
  Core --> Access["s4 / s5"]
  Access --> ServerData["Server eth0 10.0.1.x"]
  Ryu["Ryu ERA controller"] -->|"OpenFlow :6653"| Core
  Ryu -->|"OpenFlow :6653"| Access
  Ryu -->|"HTTP /stats"| ServerCtrl["Server eth1 10.0.10.x"]
  ServerCtrl --- ControlSw["s_control bridge"]
```

1. Client ARPs for VIP `10.0.0.100`. The core switch misses, PacketIn reaches Ryu, Ryu replies that VIP is-at `vip_mac`.
2. Client sends TCP SYN to VIP port `8080` or `8081`. Ryu maps the port to profile `ld` or `sd` and to `lambda_j`.
3. If this 5-tuple is new, Ryu builds an SCT view (live metrics plus reservations), runs ERA, pins affinity, and installs DNAT/SNAT flows on the switch that saw the packet.
4. The SYN is rewritten: `eth_dst` = backend MAC, `ipv4_dst` = `10.0.1.x`, TCP port forced to `8080`.
5. The server replies to the client IP. The reverse flow rewrites `ipv4_src` back to the VIP (and TCP source port if the client used `8081`).
6. Meanwhile the metrics thread scrapes `/stats` on `10.0.10.x` so the next new connection sees updated CPU, memory, delay, and response time.

Non-VIP traffic (for example, direct server pings) uses Function 13 [l2_forward(...)] and does not trigger "ERA flow".
