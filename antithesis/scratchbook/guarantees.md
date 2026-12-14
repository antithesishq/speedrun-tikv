# Guarantees: LinkedIn (self-hosted TiDB v8.5.2)

Written for LinkedIn's engineers. Each row is a promise LinkedIn's TiDB deployment makes to the
LinkedIn services that use it, inherited from TiDB and stated in plain technical language. LinkedIn
ranked what gets its attention as security, then durability, then availability; the ranking
follows that order, then faults/concurrency-sensitivity × business impact. Inputs and decisions:
[inputs.md](inputs.md).

| Guarantee | Statement | Source | Breaks under | Property slug | Type | Must-have |
|---|---|---|---|---|---|---|
| [Guarantee 1](#guarantee-1) | Once a `REVOKE` or `DROP USER` has returned success, no later statement from that user, on any TiDB server behind HAProxy, is allowed what was revoked (privilege enforcement, i.e. authorization) | [Privilege Management](https://docs.pingcap.com/tidb/stable/privilege-management): "Executing privilege management statements such as `GRANT`, `REVOKE`, `CREATE USER`, `DROP USER` will take effect immediately." | partition between TiDB servers and PD/etcd (privilege-change notifications), TiDB restart, races with concurrent sessions | `revoked-access-denied` | Safety | yes |
| [Guarantee 2](#guarantee-2) | A transaction TiDB acknowledged as committed survives the crash, restart or partition of any minority of the copies of its data (2 of 5) and of any TiDB or PD node, and is read back by every later transaction (durability) | [TiDB Introduction](https://docs.pingcap.com/tidb/stable/overview): "A transaction can only be committed when data has been successfully written into the majority of replicas." | crash, restart, partition, disk faults on a minority of TiKV nodes, clock jumps | `acked-commits-survive` | Safety | yes |
| [Guarantee 3](#guarantee-3) | A transaction reads one consistent snapshot of data committed before it began, and two concurrent transactions never both update the same row, so money moved between accounts is never created or lost (snapshot isolation, which TiDB calls `REPEATABLE-READ`) | [Transaction Isolation Levels](https://docs.pingcap.com/tidb/stable/transaction-isolation-levels): "TiDB implements Snapshot Isolation (SI) consistency"; "Transactions of the Repeatable Read isolation level cannot concurrently update a same row." | partition, leader changes, region splits and merges, TSO/PD failover, clock jumps | `snapshot-isolation-holds` | Safety | yes |
| [Guarantee 4](#guarantee-4) | Once failures stop, including storage that stalled coming back, a read-write transaction sent through HAProxy commits again within 300 s (availability after recovery; documented recovery ≤ 30 s, checked at 300 s) | [TiDB Introduction](https://docs.pingcap.com/tidb/stable/overview): "ensuring system RTO ≦ 30 seconds and RPO = 0"; [TiDB Architecture](https://docs.pingcap.com/tidb/stable/tidb-architecture): "Supports high availability with automatic failover when a minority of replicas fail; transparent to applications." | faults stopping: crashes, partitions, stalled or slow storage (NFS) | `recovers-after-faults` | Liveness | yes |

## Notes per guarantee

<a id="guarantee-1"></a>
### Guarantee 1: revoked access is denied
- **The check, in one sentence:** the driver revokes privileges from, or drops, workload users at random through one TiDB server, records each acknowledged change, and `Always` asserts that a statement issued after the acknowledgement, through any TiDB server, by a user lacking the privilege is refused.
- **Inherited from:** TiDB (privilege cache in each `tidb-server`).
- **Why it matters to LinkedIn:** security ranks first for LinkedIn. A service whose access was revoked but can still read or write is an access-control incident.
- **Must-have:** yes: unauthorized access to data.
- **Open question for P4:** the docs say "immediately", and the statement pages scope that to the current connection. How other TiDB servers learn of the change (an etcd notification, then a cache reload) is not documented. P4 decides from the code whether a short propagation window is designed behaviour; if it is, the check allows that window, and the property file says so.

<a id="guarantee-2"></a>
### Guarantee 2: acknowledged commits survive
- **The check, in one sentence:** record every acknowledged commit (and treat timeouts as maybe-committed); after faults pause, `Always` every acknowledged row reads back at its last acknowledged value or a later one, through every TiDB server.
- **Inherited from:** TiDB/TiKV (Raft majority commit, 5 replicas on 6 TiKV nodes).
- **Why it matters to LinkedIn:** durability ranks second; lost acknowledged data is the classic database incident.
- **Must-have:** yes.

<a id="guarantee-3"></a>
### Guarantee 3: snapshot isolation holds
- **The check, in one sentence:** concurrent transfer transactions between accounts, plus read-only transactions summing all balances; `Always` every snapshot read sees the same total, and no account goes negative where the transfer checked it.
- **Inherited from:** TiDB (Percolator-style transactions, PD timestamp oracle).
- **Why it matters to LinkedIn:** a wrong answer served as right, silently.
- **Must-have:** yes.

<a id="guarantee-4"></a>
### Guarantee 4: the cluster recovers after faults
- **The check, in one sentence:** hegel pauses faults; the driver retries a small read-write transaction through HAProxy until it commits, and `Always` asserts it committed within 300 s of faults stopping; a lead-up `Sometimes` records that a first attempt failed and a later one succeeded.
- **Inherited from:** TiDB (automatic failover); LinkedIn's HAProxy front end.
- **Why it matters to LinkedIn:** availability ranks third, and **the known issue LinkedIn hit is a violation of this guarantee as written**: after a network blip to NFS-backed storage, threads piled up and stuck, retries added more, and the cluster stayed unresponsive after NFS came back.
- **Must-have:** yes. LinkedIn runs this as a shared service for other LinkedIn teams and named availability as a priority; a cluster that never recovers is an incident for every consumer.
