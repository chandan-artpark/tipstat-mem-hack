# Notes (development notes, not the runtime memory)

## Status
Store, graph and read-then-write `/message` built and run (see plan section 2). `/answer` built (see plan section 5). `/act` built (plan section 6).
Docker image built once before `/answer`. Nothing committed (participant: hold).
Run: `.venv/bin/python tools/run_ingest.py <name> [--delete]`. Local `.env` has MEMORY_DELETE_PREVIEW=1.

## Time limits (SPEC.md)
| Endpoint | Per request | Also |
|---|---|---|
| /message | 30 s, finish processing before replying ok | 20 min for all messages |
| /answer | 30 s | |
| /act | 90 s | |

Whole run: 30 min.

