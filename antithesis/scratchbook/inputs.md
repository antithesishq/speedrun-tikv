# Inputs

| Field | Content |
|---|---|
| Customer | LinkedIn (https://www.linkedin.com). Contact: Tharanga (TiDB/PD performance engineer) |
| Product | TiDB stack as LinkedIn deploys it: HAProxy → TiDB SQL servers → TiKV storage, PD placement drivers, TiCDC → Kafka |
| Version in use | TiDB / TiKV / PD **v8.5.2** |
| Repo | https://github.com/pingcap/tidb, https://github.com/tikv/tikv, https://github.com/tikv/pd, https://github.com/pingcap/ticdc |
| Pre-existing artifacts | none in this workspace |

## Prospect's message (verbatim, relayed by the user)

> "HAProxy from ending 2-3 TiDB Servers, with at least 5 TiKV servers (replica factor is 5) and 3 PD nodes with optional 1-2 TiCDC nodes"

## Decisions from the user (2026-12-11, before start)

- **Topology:** 1 HAProxy, 3 TiDB, 3 PD, **6 TiKV** (PD `max-replicas = 5`), TiCDC deferred: "focus on the non-TiCDC components first, remove complexity". If TiCDC is added later: 2 nodes, Kafka sink, assumptions allowed.
- **Deadline:** 08:00 US Eastern, 2026-12-12 (13:00 UTC).
- **Severity order (what gets their attention):** 1. security, 2. durability, 3. availability.
- **The known issue, which overrides speedrun's known-bug hunt:** "need to replicate a resource usage / deadlocked threads when using NFS". Must reproduce if at all possible, while also hunting new bugs.
  - Storage on NFS: "I think the TiKV data directories"; the customer mentioned NFS as one of several options, **including S3**. (S3 is not a TiKV data-dir option but is a BR backup / log-backup (PITR) storage option, so backups to NFS are a live hypothesis too.)
  - Symptom: threads keep getting spawned and then get stuck; whatever sends the work retries and sends another, which sticks again; eventually the whole thing is unresponsive. **NFS coming back did not restore service.** No logs or tickets available.
  - Trigger (user's belief): a network blip or latency to the NFS server, so a write didn't land, or landed late, and TiKV didn't handle it.
  - NFS version / mount options unknown; NFS server is Linux. "Antithesis *can* do NFS: use it."
  - Not about TiDB Resource Control.
  - PingCAP advises against TiKV on NFS (https://ask.pingcap.com/t/tikv-cannot-start-normally/7550): PingCAP may not consider it a bug, LinkedIn does. Don't hunt other NFS issues; focus on this one.
- **Security:** no specifics; best guess.
- **Workload:** unknown; best guess.
- **Versions:** reproduce on v8.5.2, then use the latest stable/supported version for hunting.
- **HAProxy:** version and settings unknown.
- **Earlier LinkedIn work:** the TiKV raw-KV / PD POC (2025–26) with Nitin and Tharanga; don't spend time building on it.

## Internal notes (Glean)

- LinkedIn POC thread (TiKV raw KV v2, PD): https://antithesis.zulipchat.com/#narrow/stream/520944/topic/Linkedin%20%28Caspian%20%2F%20Storage%20Team%29%20POC/near/555221898
- Usability workshop 2025-11-06: https://docs.google.com/document/d/10FZJler4LpRM61h6tEaZVoSEkX244qkcPos_LWQq-Mc
- Tharanga's PD bug (2026-06): https://github.com/tikv/pd/issues/10843 (fix https://github.com/tikv/pd/pull/10844)
- Earlier internal TiDB hunt learnings (memory tuning of TiKV for the guest): https://docs.google.com/document/d/1MYxXYdGSLzGmoUl-IV6mgbOoo4ObcP_HIKb10q5paOE
- Possibly related public hang, no NFS mention: https://www.github.com/tikv/tikv/issues/16941

- 2026-12-12T04:40:53Z USER-DECISION: the user will enable the kernel NFS client on the tenant later; the NFS hang is to be hunted again in kernel-NFS mode once it is enabled.

## Customer detail on the NFS bug (2026-12-14T19:31:56Z)

> "No worries. The bug was on the backup path where TiKV writes to an NFS mount and hangs when NFS servers don't respond, holding memory despite the backup tasks being cancelled on the TiDB side"

So: the NFS mount is the backup destination (BR `local://` storage on NFS), not the TiKV data dirs. Symptom: TiKV backup writers hang on an unresponsive NFS server and keep their memory after the backup is cancelled from the TiDB/BR side.
