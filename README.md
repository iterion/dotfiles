# dotfiles

To rebuild on NixOS, from the root of this dir run:
```
sudo nixos-rebuild switch --flake .
```

This of course assumes that flake.nix outputs a relevant NixOS config based on the current hostname.

## Work routing agent

After rebuilding, run `work` in a Rex terminal for a persistent routing agent,
or give it an initial request:

```sh
work "Fix the signup redirect after accepting an invitation"
```

The router discovers repositories under `~/Development`, plus this dotfiles
repository. It uses repo hints and aliases from `home/work-router.nix`, reads
relevant repo instructions, and asks when the task's destination is ambiguous.
`frontend` maps to `modeling-app`, `backend` to `api`, and `infrastructure` to `infra`.

Each dispatched task gets a Jujutsu workspace at `~/Work/REPO/TASK`, based on
local `trunk()`. The source checkout's files and working-copy commit are left
alone. A new Rex tab contains Codex on the left and your normal login shell on
the right, both in that workspace. Use the shell to review, test, and push.
Worker Codex sessions inherit your usual model, permissions, and instructions.
The launcher passes trust for the exact task workspace without editing the
Nix-managed Codex config. `.jj` is configured as a project-root marker.

The router uses `~/.codex/router.config.toml` and its own instruction directory.
Its profile adds write access to the task workspace and state directories;
repository metadata changes still follow Codex's normal approval policy.
The launcher operates on the local Rex server. With multiple sessions and no
current Rex pane, choose one explicitly with `--session FULL_SESSION_ID`.

The underlying commands are also available directly:

```sh
work repos
work launch api --name signup-redirect --task-file /path/to/request.txt
work launch api --name followup --from 'some-change-id' --task "Continue this change"
work list --live
work show api/signup-redirect
work resume api/signup-redirect
work cleanup api/signup-redirect
```

Use `--json` with the task commands and `work repos` for automation.
`launch` also accepts `--handoff-file` for the router's additional context and
`--background` to preserve the current Rex focus. Repeating an identical launch
reuses the task. Once its worker exits, use `resume` to restore the layout and
resume the most recent Codex thread in that workspace. If that worker never
created a thread, use `resume --new-thread` to start with the original handoff.

Task records are saved with restricted file permissions under
`~/.local/state/work-router/tasks`. A failed launch preserves its workspace and
records how far it got. Resume can retry a failed workspace add when the path
contains only the incomplete Jujutsu metadata and the workspace was never
registered. If a pending stale checkout already contains files, save those
files before updating it. Resume also reconciles saved IDs and pending
creations against Rex. If a pane creation's outcome is still uncertain, inspect
Rex before using `resume --retry`.

Run `work cleanup` from the task workspace or one of its subdirectories. From
elsewhere, run `work cleanup REPO/TASK`. You can run either form in the task's
own pane. Cleanup continues after the pane closes. It closes the managed panes
wherever they are. The tab closes when its last pane is removed, so other panes
in a shared tab stay open.

Cleanup forgets the Jujutsu workspace and removes its checkout when the
working-copy commit is empty, undescribed, and unreferenced, and the files on
disk match the checkout. Save work you want to keep in a Jujutsu commit and leave
a new empty working-copy commit. Move any extra files, including ignored files,
somewhere safe. Stop other processes that write to the workspace before running
cleanup. Existing commits stay in the shared repository.

If cleanup stops, use `work show REPO/TASK` to find the error and any staged
checkout. Address the error and rerun the same cleanup command. Once cleanup
starts closing panes or removing the checkout, launch and resume refuse to
reopen the task. A successful cleanup keeps the task record with status `cleaned`.
Use a new task name for new work.

To validate the launcher without starting real Codex tasks:

```sh
python3 -m unittest discover -s home/work-router -p 'test_*.py' -v
```

## Codex and Rex hook trust

Codex's `config.toml` stays managed by Home Manager and read-only. Rex installs
its session-start hook in `~/.codex/hooks.json`, and `home/devtools.nix` declares
the approval for that hook under `hooks.state`. Codex can read this approval
without trying to save it through `/hooks`.

After setting up Rex's coding-agent integration, rebuild to load the approval.
On the Mac:

```bash
sudo darwin-rebuild switch --flake .#iterion-macbook
```

Restart Codex after rebuilding. The approval pins the reviewed hook definition.
If Rex changes it, review the updated hook and update `trusted_hash` in
`home/devtools.nix` using the `currentHash` from Codex's `hooks/list` API.

## Leaf in Rex on macOS

nix-darwin installs Leaf from `deepanshumishraa/tap`, declared in
`hosts/base/mac-default.nix`. On a newly provisioned Mac, register the native
Rex integration with:

```sh
leaf rex install
```

This reloads Rex's configuration. Press `cmd+shift+p` and search for `Leaf` to
open documents, review diffs, browse pull requests, or open a browser.

Leaf maintains its loader and plugin under `~/.config/rex`. Keep these files
writable because Leaf updates its plugin and palette state there.

## Rex on Linux

Home Manager installs the official Rex snapshot package and runs a personal
`rex` systemd user service on every Linux host. User lingering keeps sessions
alive after logout. Rex uses built-in Tailscale and joins the tailnet as
`rex-<hostname>`; only the device's Tailscale owner can connect by default.

Rex's Linux packages currently require a tester package token. Configure package
authentication on the machine evaluating the flake and on each Linux builder
before locking or rebuilding. Keep the token outside this repository and the
Nix store; do not put it in the flake URL.

- On NixOS, add the following entry to `/etc/nix/netrc` with `sudoedit`, then
  restrict it with `sudo chmod 600 /etc/nix/netrc`:

  ```text
  machine pkgs.superlogical.com
    login rex
    password <REX_PACKAGE_TOKEN>
  ```

  The base configuration sets `nix.settings.netrc-file` to that path. Use root
  to lock the input with this root-readable credential file. For the first
  rebuild, pass the path explicitly too:

  ```bash
  sudo nix flake update rex --option netrc-file /etc/nix/netrc
  sudo nixos-rebuild switch --flake . --option netrc-file /etc/nix/netrc
  ```

- With Determinate Nix, put the same entry in `/etc/determinate/rex.netrc` and
  add that path to
  `authentication.additionalNetrcSources` in `/etc/determinate/config.json`,
  following the [Rex installation guide](https://www.superlogical.com/rex/docs/linux/installation#nix-and-nixos).
  Preserve any existing configuration. Determinate Nix manages
  `/nix/var/determinate/netrc` itself.

  The configured source file must exist. After changing the configuration or
  the source netrc file, restart the Determinate daemon. On macOS:

  ```bash
  sudo launchctl kickstart -k system/systems.determinate.nix-daemon
  ```

  To use the credential file directly for one command, pass its path explicitly:

  ```bash
  nix flake update rex --option netrc-file /etc/determinate/rex.netrc
  ```

  If a restart still leaves Rex out of the generated netrc, check
  `/var/log/determinate-nix-daemon.log`. Failed FlakeHub authentication can
  prevent custom netrc sources from being merged, as reported in
  [Determinate issue #173](https://github.com/DeterminateSystems/determinate/issues/173).
  The explicit `--option netrc-file` command above bypasses that merge. To
  restore FlakeHub authentication, run `determinate-nixd auth login` and complete
  the login with your FlakeHub account.

After Determinate Nix authentication is configured, lock the Rex input with
`nix flake update rex`.
On each Linux host, after rebuilding, run `rex server status` or
`journalctl --user -u rex` to find its Tailscale sign-in link and open it to enroll
the device. The tailnet needs MagicDNS and HTTPS certificates enabled. In Rex for
Mac, use **Add Remote Host…** with `https://rex-<hostname>.<tailnet>.ts.net`.

See the [Rex Home Manager module](https://www.superlogical.com/rex/docs/linux/installation#the-home-manager-module)
and [remote access guide](https://www.superlogical.com/rex/docs/linux/remote-access#built-in-tailscale)
for service and Tailscale details.
