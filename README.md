# Marvin Habitica Bridge

Mirror [Amazing Marvin](https://www.amazingmarvin.com/) tasks into Habitica
to-dos, and complete them in Habitica when you check them off in Marvin.

One-way (Marvin → Habitica). Single file, standard library only, Python 3.11+.
Runs on desktops and on headless servers (no display, no desktop session).

## What it does

- Creates a Habitica to-do for each Marvin task you are working on.
- Completes the Habitica to-do when the matching Marvin task is checked off.
- Keeps a local record of what it has handled, so a re-run never duplicates.

**Why the alias matters:** every Habitica to-do it creates gets an alias
derived from the Marvin task ID (`mv_<id>`). Habitica refuses duplicate aliases,
so two hosts syncing the same account cannot create duplicates — it is safe to
run on more than one machine.

## Requirements

- Python 3.11+ (standard library only — no pip).
- An Amazing Marvin account with API access.
- A Habitica account (habitica.com) or a self-hosted instance.

## Install

```bash
install -m 755 marvin-habitica-bridge.py ~/.local/bin/marvin-habitica-bridge

marvin-habitica-bridge setup              # enter API credentials (terminal)
marvin-habitica-bridge check              # verify both logins
marvin-habitica-bridge sync --dry-run     # show what it WOULD do
marvin-habitica-bridge sync               # do it once
```

To run it automatically:

```bash
marvin-habitica-bridge install-service    # systemd user timer (desktops and servers)
marvin-habitica-bridge install-launcher   # add "Marvin to Habitica" to the app menu
```

`install-service` needs systemd user units with linger enabled on a headless
host. The timer interval is configurable (`--interval`, minutes).

## Commands

```
marvin-habitica-bridge gui                open the app (browser window / SSH tunnel)
marvin-habitica-bridge setup              enter API credentials (terminal)
marvin-habitica-bridge check              verify both logins
marvin-habitica-bridge status             last sync + today's Marvin call count
marvin-habitica-bridge sync --dry-run     show what it WOULD do
marvin-habitica-bridge sync               do it once
marvin-habitica-bridge install-service    run automatically (systemd user timer)
marvin-habitica-bridge install-launcher   add "Marvin to Habitica" to the app menu
```

## Configuration

Config and credentials live under `~/.config/marvin-habitica-bridge/` (mode
600). `setup` writes them. The GUI is a loopback-only web page with a per-launch
token, reached over an SSH tunnel.

**Host timezone matters.** "Today" comes from the host clock. On a UTC host the
bridge will ask Marvin for the wrong day every evening — set the host timezone
to your local one first (`timedatectl`), and `status` will flag UTC.

## License

MIT. See [LICENSE](LICENSE).
