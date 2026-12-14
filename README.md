# pi-config

Personal Pi configuration kept in a normal Git repository.

This repository intentionally uses Pi's native package and resource model. It
is not a deployment framework and does not generate configuration snapshots.

## Contents

- `config/settings.json` — native Pi settings baseline, including package specs
- `config/models.json` — model/provider configuration using environment-backed
  credentials where needed
- `config/skills/` — local skills. Skills owned by upstream tools (Hunk's
  `~/.hunk/skills/`, TypeSafe's `~/.agents/skills/`) are discovered through
  symlinks under `~/.pi/agent/skills/`; keep them upstream-owned and do not fork
  copies into this repository.
- `config/skills/herdr/` — captured snapshot of `herdr --skill` (the upstream
  authority); re-capture after a Herdr update if command syntax changes
- `extensions/` — local extensions and plugin configuration, at the same
  relative path the plugin reads under `~/.pi/agent/` (for example
  `extensions/pi-transcript-window/config.json`)
- `config/themes/` — local theme files
- `config/pi-vcc-config.json` — VCC configuration
- `config/tasks-config.json` — task configuration
- `config/rpiv-ask-user-question/config.json` — inline questionnaire layout and keyboard settings

## Native package management

List installed packages:

```bash
pi list
```

Install or update a package:

```bash
pi install npm:package@version
pi install git:github.com/user/repository@commit-or-tag
pi update --extensions
```

The current custom bash renderer is installed natively as:

```text
git:github.com/BubbatheVTOG/pi-boxed-tools@96d414c69b56334382f47493f8b34f7f068d9172
```

Voice and the local/cloud toggle are native Git packages pinned in
`config/settings.json`. Their code and tests stay in their owning repositories:

- [agent-voice](https://github.com/BubbatheVTOG/agent-voice)
- [pi-local-cloud-toggle](https://github.com/BubbatheVTOG/pi-local-cloud-toggle)

Do not also copy or link these extensions into `~/.pi/agent/extensions/`.
Voice remains inactive without its executable backend; the toggle registers no
controls without an enabled, available local model. Neither guard starts a
backend or installs missing prerequisites. Backend presence does not prove that
playback or inference will succeed. Review and publish plugin fixes in their
own repositories before updating the pins here.

Pi stores global packages under `~/.pi/agent/npm/` and `~/.pi/agent/git/`.
Local runtime state, credentials, sessions, caches, and backups are deliberately
outside this repository.

## Work machine

`config/settings.work.json` holds the work-specific differences: the startup
provider/model, private skill paths, and `webSearch.enabled: false` on machines
without SearXNG. This disables only search registration; URL fetching remains
available. It is a delta, not a full settings file, and Pi does not load it
separately. On a work machine, after installing the baseline:

```bash
jq -s '.[0] * .[1]' ~/.pi/agent/settings.json config/settings.work.json > /tmp/s.json \
  && mv /tmp/s.json ~/.pi/agent/settings.json
pi install <your Duo provider package source>
```

The Duo provider and its model catalog live in their own repository; the
private skills live in theirs. The Duo package pin IS tracked in the baseline
`config/settings.json` — it belongs to the work host, so a personal host's
live settings may omit it (and the work host's live settings will show it in
`pi list`): that difference is expected, not drift. Credentials stay in the
environment or `~/.pi/agent/auth.json`, never in this repository. Keep the
work delta free of a `packages` key: `jq -s '.[0] * .[1]'` replaces arrays,
so a `packages` key there would drop the baseline packages.
If a machine still has a leftover `~/.pi/agent/extensions/agent-voice`
(either a stale symlink, or a frozen file copy from before the extension moved
into its own repo — the copy is a plain `cp` with no `.git` and read-only
perms), remove that directory and keep the git package. With two copies pi
aborts extension loading instead of just degrading: both register the `speak`
tool and `pi` fails to start with a `speak` conflict. `install.sh` only creates
a symlink and refuses to run when a real directory is already present, so a
frozen copy did not come from it — find and remove whatever step materialized
it, then delete the leftover and start pi fresh.

## Backups

Before substantial changes, back up `~/.pi/agent/` to a private local backup
location. Git protects this source repository; Pi's native package manager
protects package installation and update behavior.

After changing settings or packages, run `/reload` in Pi or start a fresh Pi
process. No custom generation, receipt, or deployment step is required.
