# Symphony follow-ups

Deferred work beyond the current Symphony pipeline:

- Send one ntfy alert per parked task (`symphony/parked-<id>`) using the
  private Guaranine `ntfy` sidecar already wired via `SYMPHONY_NTFY_URL`.
- Enforce provider hostname egress at the network boundary. Guaranine's
  standard NetworkPolicy filters by address and port, currently permitting
  cluster DNS and public TCP 443.
- Add the Grafana dashboard view tracked in KIAN-1079.
