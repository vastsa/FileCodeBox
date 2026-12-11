# S3 direct-upload recovery

The direct-upload recovery design requires workers on one host to share the
same SQLite database and lock directory. Never delete or replace the lock files
while workers are running. Separate installations using one bucket must use
different `storage_path` values; sharing the same value is not supported.
The bucket policy must allow the generated `presign-v2/<path hash>/` namespace
as well as the ordinary storage path. Stop old-version workers before upgrade.

A failed or interrupted S3 copy can have an unknown outcome. Its attempt and
quota reservation are deliberately kept indefinitely: the passage of time or
a successful delete does not prove that an in-flight copy cannot complete later.
At the configured quota limit, new uploads can consequently be rejected. A
successful copy whose completion was recorded can be cleaned automatically
after 24 hours if it was not published. Old unscoped objects cannot safely be
attributed to one installation and are not swept automatically.

Administrators can inspect unresolved attempts in a backed-up SQLite database:

```sql
SELECT upload_id, owner, object_key, size, created_at
FROM presignuploadattempt WHERE copy_completed = 0;
```

Do not delete an attempt, its reservation, or its object merely because it is
old or absent. First establish with the storage provider that its copy request
can no longer complete. If that cannot be established, retain the reservation.
Once the provider confirms this, stop all workers, back up the database, verify
that no `filecodes` row refers to the exact key, delete that exact object, and
remove the matching attempt and `attempt:<owner>` reservation together in one
database transaction. Resume workers only after verifying the result. This
manual reconciliation is an operational limitation; there is no automatic
proof of completion for an ambiguous request.

Real AWS S3 and compatible providers, including their retry, copy, consistency,
encryption and versioning behavior, still require validation. Versioned buckets
may retain object versions after deletion and need appropriate lifecycle rules.
