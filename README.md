# ascwatch

When you submit an App Store version with "Manually release this version", Apple approves it and then waits for you. If you're asleep or away, it just sits there. And if App Review rejects a build, you find out whenever you next open App Store Connect.

ascwatch checks every hour. It releases approved versions, tells you about rejections, and checks that apps on sale can really be found in the store.

One Python file with no dependencies. It uses the official App Store Connect API with your own API key. There is no server or account in between.

```console
$ ascwatch check --yes
released       Notes 2.4.0  released and now on sale.
held           Recipes 3.2.0  approved, not released: launch with the newsletter (until 2027-01-20)
rejected       Timer 1.0.2  was rejected (REJECTED). The reason is only in App Store Connect, under App Review. Submission 6a1b2c3d-0000-4e5f-8a9b-1234567890ab.
not_visible    Budget 1.0  is on sale in App Store Connect, but the public store search does not find it in 'us'. Check Pricing and Availability.
Checked 4 apps. Released: 1. New rejections: 1. New problems: 0.
```

- **Dry run by default.** `ascwatch check` only shows what it would do. Nothing is released, saved or sent without `--yes`.
- **Told once.** Each rejection is reported once. If you resubmit the same version and it is rejected again, you hear about it again.
- **Holds.** List versions that must not be released yet, with a reason and an optional date.
- **Approved is not visible.** An app can be on sale and still not show up in the store, for example if it has no countries selected. ascwatch looks it up in the public store search and tells you.
- **Careful with releases.** If a release request fails or times out, it reads the version back before deciding what happened, so it never sends the same request blind.

## Install

```bash
pipx install git+https://github.com/benjagc2002/ascwatch
```

Needs Python 3.11 or newer and `openssl` (macOS and most Linux systems have it). You can also just copy `ascwatch.py`.

## Set up

1. In App Store Connect, go to **Users and Access > Integrations > App Store Connect API** and create a team key with the **App Manager** or **Admin** role. Download the `.p8` file. Apple only lets you download it once.
2. Copy [examples/config.toml](examples/config.toml) to `~/.config/ascwatch/config.toml` and fill in the key ID, the issuer ID and the path to the `.p8` file.
3. Try it:

```bash
ascwatch status
ascwatch check
```

4. Run it every hour:

```bash
ascwatch install     # macOS: a launchd job that runs `ascwatch check --yes`
ascwatch uninstall
```

On Linux, `install` prints a cron line for you to add with `crontab -e`.

The scheduled job doesn't see your shell's environment variables, so keep the credentials in the config file. Logs go to `~/Library/Logs/ascwatch.log` on macOS.

## Config

`only` and `skip` take bundle IDs and accept `*` as a wildcard.

On macOS, every event is also shown as a notification (`macos = false` turns that off). To send events somewhere else, set `command`. It gets each event as JSON on stdin:

```json
{"event": "rejected", "app": "Timer", "bundle_id": "com.example.timer", "platform": "IOS",
 "version": "1.0.2", "state": "REJECTED", "message": "was rejected (REJECTED). ...", "time": "2027-01-10T15:00:00+00:00"}
```

Events are `released`, `on_sale`, `release_failed`, `rejected`, `not_visible` and `error`. [examples/slack.py](examples/slack.py) forwards them to a Slack webhook.

## Hold

```toml
[[hold]]
bundle = "com.example.notes"
version = "2.4.0"
reason = "release together with the website update"
until = 2027-01-20
```

A held version stays approved and unreleased. With `until`, it is released on the first run on or after that date (your computer's local date). Without it, the hold lasts until you remove it.

## Limits

- **The rejection reason is not in the public API.** ascwatch can tell you that a version was rejected, not why. Read the message in App Store Connect under App Review.
- If a version is resubmitted and rejected again between two runs, that looks like one rejection and is reported once.
- The store search check uses one country (`country`, default `us`). An app that isn't sold there shows up as not found.
- A new version can take some hours to appear in the store search. ascwatch waits `visibility_grace_hours` (24 by default) before reporting it.
- macOS, tvOS and visionOS versions are released too, but the store search check only covers iOS.
- Exit codes: 0 when everything went fine, 1 when an app or a release failed, 2 for config problems.

## Privacy

Everything stays on your computer; see [PRIVACY.md](PRIVACY.md).

## Tests

```bash
python3 -m unittest
```

They run against a fake App Store Connect. They never contact Apple.

MIT license. Not affiliated with Apple.
