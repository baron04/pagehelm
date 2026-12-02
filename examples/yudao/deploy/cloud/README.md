# Yudao Runtime Policies & Browser Loader

This directory holds only Yudao-specific runtime artifacts consumed by `./local` and Yudao contract tests:

- `native-policy/`: reviewed HTTP read-only method fence (`fence.json`), page handlers (`pages.json`), money review policy (`verified-money.json`), and filter semantics (`filters.json`).
- `yudao-loader.js`: host-side browser loader that attaches the signed-in user's Yudao token to `/woa-agent-boot/bootstrap`.
