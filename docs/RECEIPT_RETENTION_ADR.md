# Bounded receipts and backup capacity

Status: implemented for `persistence-schema-2` and `security-3`.

Saving the complete assessment history in every command receipt duplicates
earlier notes quadratically. Backups previously loaded every table and serialized
one large string before checking the restoration limit. Refusing an oversized
snapshot then set the same global gate as a failed durable write.

New assessment receipts retain an authenticated reference to the original
attestation event prefix and report, their digests, response version and time,
selected assessment IDs, targets and scope notice. Replay validates the owner,
command and request binding, original saved report and event prefix, then checks
the digest of the reconstructed response. It does not re-evaluate today's
targets, expiry, discussion rules or report. Receipt bytes grow with the number
of commands rather than the sum of their histories. A damaged or unavailable
receipt remains committed and cannot authorize replacement work.

New attestation request hashes use a distinct domain. A legacy full response is
readable only when its last assessment and saved version reconstruct the original
request hash. This prevents a new reference from being replaced with an unsigned
legacy response. Compatible old responses can be compacted in bounded batches
only when their original event prefix, report and entire response reconstruct
exactly. Unsupported records remain unchanged. Conversion authenticates the
legacy snapshot observed at conversion; it cannot establish retrospective
authenticity for previously unsigned history.

After thirty days, generic response payloads become digest tombstones while
their owner, UUID, request hash and committed status remain. This limits exact
response replay without shortening deduplication. Unfinished resources are
protected and finalizers re-read locked command rows before updating them.
Completed or cancelled outbox records expire after seven days. Old request
packets are compacted only for terminal runs with completed, matching settled
accounting. Stage, role, reference scope and request digest remain, alongside
successful responses and all saved report, event, step, money and fence records.
Expired hosted security state is removed. Per-class batches and durable cursors
bound routine cleanup without starving eligible later records.

Backup retains the existing version-one envelope and restoration limit, streams
database rows, and hashes and counts actual UTF-8 bytes as they are written.
Memory depends on a row and referenced artifact metadata rather than all tables.
A capacity refusal discards only its unpublished directory, reports an actionable
alert and preserves previous verified backups and gate state. Real persistence
failures retain the existing durable gate and replacement-backup requirement.
Retention never clears that gate or releases uncertain money.

Behavioral regressions cover size refusal versus real write failure, growing
ASCII and emoji histories, exact historical replay across restarts and expiry,
deduplication, owner scoping, retention boundaries and authenticated corruption
refusal. No report versions are rewritten or removed to reduce receipt growth.
