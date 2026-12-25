# tools/autonomy

## Canonical stop-gate

The canonical stop-gate lives in Bedrock (`siso-os/siso-ecosystem`):
`packages/compound/stop-gate.ts` (`siso-compound stop-check --hook`).

## Deprecated scripts

- `continue-until-accept.mjs` — **deprecated**. Kept for compatibility with existing callers; emits a deprecation notice on stderr when invoked directly. Use `siso-compound stop-check --hook` instead.
- `pilot-stop-hook.mjs` — **deprecated**. Kept for compatibility with existing callers; emits a deprecation notice on stderr when invoked directly. Use `siso-compound stop-check --hook` instead.

## Active scripts

- `forge-observe.mjs` — active (FF-1 command-frequency observer).
