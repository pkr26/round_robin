# finalize.py is retired

The generator that wrote this folder's records, `finalize.py`, was deleted by work item x-session-tool01
(register entry SESSION-TOOL01). It parsed the saved text logs in `root/` and then hashed the current source,
so old green logs could certify changed, even invalid, source that no recorded command had run.

Its outputs stay as the record of November 17: `closures.json`, `summary.json`, `IMPLEMENTATION.txt`,
`source-manifest.json` and `evidence-index.json`, which still lists the deleted file's hash. They describe
the source of that day and certify nothing about later source.

Register closures are now recorded by `scripts/record_closure.py`, which runs each check itself and binds
its receipt to the exact staged inputs it ran on (`docs/audits/2026-11-29/REGISTER.md`, Closure receipts).
