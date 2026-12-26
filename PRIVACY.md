# Privacy

ascwatch runs entirely on your computer. It has no server, and its author receives nothing: no keys, app data, usage data or crash reports.

- **What it accesses.** With your App Store Connect API key, it reads your apps, their App Store versions and open review submissions, and asks Apple to release versions that are approved and waiting for you. It also looks up your bundle IDs in Apple's public iTunes search.
- **What it stores.** Your config file and a small state file (which events it has already reported) in `~/.config/ascwatch`. The state file is readable only by your user. It never stores or prints your key, key ID or issuer ID. The API tokens it signs last 20 minutes and are kept only in memory.
- **Who receives data.** Apple, when it runs. If you set a `command`, that program gets each event, and from there whatever service you send it to.
- **How to remove it.** Run `ascwatch uninstall`, delete `~/.config/ascwatch`, and revoke the key in App Store Connect.

Questions: [open an issue](https://github.com/benjagc2002/ascwatch/issues).
