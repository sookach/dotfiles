# kitty-contexts: design

Rex-like persistent contexts for kitty, using zmx for process persistence.

## Model

    context  (one per kitty OS window at a time)
      tab      (a kitty tab; a list of windows)
        window (a kitty window/split; backed by exactly one zmx session)

- Every window has a stable ID, `win-<8 hex>`. The zmx session name is that ID.
- Labels are human names and may change. IDs never change and are never shown
  as the primary handle.
- A tab has no state of its own. It is detached when all of its windows are detached.
- A context has no open/closed flag. "Open" means some kitty OS window carries
  its ID in a user variable (see Linkage).

## Storage

- Directory: `~/.local/share/kitty-contexts/` (override with `KITTY_CONTEXTS_DIR`, used by tests).
- Contexts were called workspaces until 2026-12. The first time a machine's store is used, its
  old files (`~/.local/share/kitty-workspaces/ws-*.json`, the open list and the hosts) are
  copied to the new directory under the new names (`hosts._IMPORT_SCRIPT`). This happens on
  a remote host too. The old directory is not changed and not read again. Labels are kept.
- One file per context: `<ctx-id>.json`, e.g. `ctx-7f3a1c2b.json`.
- Writes are atomic (temp file + `os.replace`).
- The files live on the machine that runs the context's zmx sessions. The code reaches them,
  and builds zmx commands, only through a `Host` (`hosts.py`): list, read, write and delete a
  store file, and the zmx command line. `storage.py` takes the host as an argument and knows
  nothing about where it is. There are two hosts: `Local`, the machine kitty runs on, and
  `Ssh`, another machine (see Remote hosts).
- A damaged file is skipped when contexts are listed, and the picker names it above the
  list. Damaged means: truncated or hand-edited JSON, another schema version, a missing or
  wrong-typed field, or an `id` that differs from the file name. The other contexts keep
  working. The damaged one cannot be opened or killed until its file is fixed or deleted.
- Schema v1:

      {
        "version": 1,
        "id": "ctx-7f3a1c2b",
        "label": "api",
        "tabs": [
          {
            "id": "tab-91c0d4e2",
            "label": "editor",
            "windows": [
              {"id": "win-2b7e9a10", "label": "shell", "cwd": "/Users/suk/src/api", "state": "detached"}
            ]
          }
        ]
      }

- `state` is `open` or `detached`. Open/detached is the only window state stored.
  A stored `open` can be stale after a crash, so opening a context always
  re-derives liveness from kitty (see Opening).

## Settings

`contexts/config.json`, beside the code. It is optional, and there is one setting: which
zmx program to run.

    {
      "zmxPath": {
        "default": "/opt/homebrew/bin/zmx",
        "hosts": {
          "build.example.com": "~/opt/bin/zmx"
        }
      }
    }

- `hosts` is looked up by the host name of the machine the zmx command runs on (what
  `hostname` prints there). A machine that is not listed gets `default`, also when another
  zmx is on its `PATH`: `PATH` is used only when the file names nothing for the machine. So one file, kept in
  a dotfiles repository, serves every machine. Give a laptop no entry of its own and let it
  use `default`: its host name can change with the network.
- With no file, or with neither a `hosts` entry nor a `default` for this machine, zmx is
  looked up on `PATH` and nowhere else. kitty started from the macOS Dock has a short `PATH`,
  which is the reason to name zmx here.
- A path may start with `~`. A name without a slash, such as `zmx`, is looked up on `PATH`.
  Any other relative path is refused: it would depend on where kitty was started.
- The file is read on every use, so a change needs no restart of kitty.
- A file that cannot be read as the form above, or that names something that is not a
  program, is an error naming the file. Nothing falls back to `PATH` then: a setting that is
  wrong should be noticed. Killing or pruning a window, and killing a context, still go
  through when zmx cannot be found: the kitty windows close and the zmx sessions stay.
  The picker's commands for a remote host are the exception: they ask first whether zmx can
  be run there, and stop before anything is listed or deleted if it cannot.
- For a context on another machine the same setting is looked up by the host part of the
  ssh address the host was saved under: `me@build.example.com` is looked up as
  `build.example.com`. So a machine saved under its host name needs one entry, which serves
  both kitty running on it and kitty reaching it over ssh. Without an entry or a `default`,
  `zmx` is looked up on the `PATH` a command gets there. That is not the `PATH` of a
  terminal: the remote shell is not interactive, so start-up files such as `.zshrc` are not
  read. A `~` there means the home directory on that machine.

## Linkage between kitty and the store

- Each kitty window that belongs to a context gets two user variables, set
  by the `launch` that creates it (`--var`), so a window is never open without them:
  `kitty_context=<ctx-id>` and `kitty_window=<win-id>`.
- A window of a context on another machine gets a third: `kitty_host=<ssh address>`. A
  window without it belongs to this machine. The ids alone do not say which machine: two
  machines can each hold a context with the same id.
- A window's context is read from its user variables. Nothing is keyed on
  OS-window IDs, which are not stable across restarts.

## Control path

`allow_remote_control` is `no` in kitty.conf, so a program in a window, and anything it
prints, cannot drive kitty. The code reaches kitty in two ways. Both end in
`kitty_remote._run()`, which takes the arguments of a `kitten @` command.

    key press
      -> kitty.conf `map ... kitten new_window.py vsplit`
      -> kitty runs handle_result() in its own process      (no overlay, no subprocess)
      -> kitten_util.run_in_kitty -> actions.new_window
      -> kitty_remote._run -> boss.call_remote_control      (ls, then launch --var ...)
      -> storage.save
    later, when the window closes: context_watcher.on_close -> actions.mark_closed

1. Inside kitty. `new_window.py`, `window_kill.py`, `close_context_window.py` and
   `new_context_window.py` mark `handle_result` with `@result_handler(no_ui=True)`. kitty
   then calls it directly, with its `Boss` object and the id of the window the key was
   pressed in. `kitty_remote.inside_kitty()` routes `_run()` through
   `boss.call_remote_control()`, which kitty documents for kittens. This code runs on kitty's
   UI thread, so kitty is frozen while it runs: keep it short. The one slow call is
   `zmx kill` in `window_kill.py`, capped at 5 seconds. Errors go to kitty's error window
   and to kitty's stderr.
2. From a window. The picker, startup restore and the self-test are ordinary programs in a
   kitty window, started with `kitty +launch <file>`, which runs a Python file with kitty's
   own Python (`kitten <file>` does the same and is slower to start).
   There `_run()` starts a `kitten @` subprocess, which works only because each
   of those windows is launched with `--allow-remote-control`: in kitty.conf (the
   `ctx_*` aliases, ctrl+s w t), in `startup.session`, and in
   `kitty_remote.launch_picker_os_window()` for cmd+n. A launch of one of them without that
   flag fails with "Remote control is disabled".
   The files are named as `~/.config/kitty/<file>` in kitty.conf, and by `--cwd=~/.config/kitty`
   plus a bare file name in `startup.session`, where kitty does not expand the program's
   arguments. So nothing names a user's home directory, and the configuration has to be at
   `~/.config/kitty`.

3. In the background, for a window whose context is on another machine. kitty must never
   wait for another machine: every window would freeze meanwhile. So for such a window the
   kittens of way 1 do no work themselves. They have kitty start `context_action.py` as a
   background process (`launch --type=background --allow-remote-control`) and return at
   once (`kitten_util.run_in_kitty`). That process runs the same function from `actions.py`
   as a window of this machine would, with the other machine reached over its shared ssh
   connection, and drives kitty as in way 2. kitty hands it the control channel as an
   open file, which `_run()` passes on to `kitten @`. If the action fails, the message is
   shown in kitty's error window. If the window has closed by the time the process looks,
   it does nothing and says so. The watcher does the same when such a window closes, but
   starts the process without `--allow-remote-control` and without a title for an error
   window: recording a close needs nothing from kitty, and a failure is only printed, not
   shown once per closed window.

   A function in `actions.py` finds out which machine a window's context lives on from the
   window's `kitty_host` variable (`host_of`). Inside kitty's own process it refuses another
   machine, so that no code path can freeze kitty by mistake.

The two rename kittens use both halves of a kitten: `main()` runs in an overlay window and
only asks for the name; kitty passes what it returns to `handle_result()`, which runs
inside kitty and applies it. The overlay cannot ask kitty anything, so in a window that is
not in a context the kitten asks for a name first and reports the problem afterwards.

kitty loads the `contexts` package once per run and reads `allow_remote_control` at
startup. Restart kitty after changing either.

## Lifecycle and keys

| Key | Action |
|---|---|
| cmd+n | New OS window running the picker (its own window, so no overlay); pick a context, or the "New context" entry. Cancelling leaves no window behind |
| cmd+t | New tab in the current context (creates a context if the window has none) |
| ctrl+s, v / n | Vertical / horizontal split; launched through the same kitten so the new window is zmx-backed |
| cmd+w | Kill this window: `zmx kill` ends its session, remove it from the store, close it (matches Rex's close) |
| ctrl+s, x | Detach: close the kitty window; zmx keeps running; state becomes `detached` |
| cmd+shift+w | Close this context's windows in this OS window: detached, not killed. Plain windows in that OS window stay |
| ctrl+s, shift+x | Kill one window: `zmx kill`, remove it from the store, close it |
| cmd+k | Context picker (`--command select`): open a context or switch to one, on this machine or a remote host; start one; add a host. In its own tab, as the menu is. ctrl+s, w, m does the same |
| cmd+shift+p | The command menu: every context command, including the detached-windows list and remote hosts. In its own tab, anchored to the window you came from. Full window size, not zmx-backed; closes when done |
| ctrl+s, w, r | Rename the current context (label only) |
| ctrl+s, shift+t | Rename this window's tab: the saved label and kitty's title change together, so the name survives a restart |
| ctrl+s, w, k | Kill a context: pick one and confirm. Its zmx sessions end, its windows close, and it is deleted. No undo |
| ctrl+s, w, h | Remote hosts: add one, connect to it (the login), open a context stored on it or start one there |
| ctrl+s, w, t | Run the live self-test (`context_selftest.py`) in its own tab. It then offers to test each remote host that is connected |

- Autosave happens at each step: the kitten writes the file when it creates a
  window, and the watcher writes it when a window closes. No polling.
- Every new window is zmx-backed, including splits.
- Removed binding: `cmd+w close_os_window` (cmd+w now kills the window, as in Rex).

## Watcher (autosave on close)

- `context_watcher.py` is loaded for every window with `watcher context_watcher.py` in kitty.conf.
- `on_close`: read the window's `kitty_context` and `kitty_window` user variables.
  If the window is in the file, set `state=detached` and save. If not (already killed), do nothing.
- If the shell was left (`exit`, ctrl+d), the window is removed from the file instead, as cmd+w
  does; an empty context is kept. zmx does not say why a session ended, so a session runs a
  line of `sh` around the login shell (`hosts.session_command`). When the shell ends by itself,
  that line sets one more user variable, `kitty_exited=<win-id>`, on the kitty window. It says
  nothing after a hangup or kill signal, when zmx has died, or when the shell lasted less than 2
  seconds, so windows lost to a reboot, a crash or a broken shell configuration stay in the
  file. It works over ssh too. A session started before this existed has no such line: its
  window is marked detached when its shell is left.
- The kill kitten removes the window from the file before it closes the window,
  so the watcher's on_close finds nothing to change.
- The watcher runs inside kitty's process. It may only import the pure
  `contexts` package, never kitten or kitty-internal modules.

## Opening a context (cmd+k)

The list starts with "New context" and "Add remote host". Then come this machine's contexts,
and then those of each saved host, by the host's name. Once a host is saved, each context's row
starts with the machine it is on (`local`, or the host's name). fzf has no headings that cannot be picked,
and a heading would be lost once a search has filtered the list; the name in the row can be
searched for as well.

- This machine's rows are shown at once. The hosts are asked at the same time, in the
  background, and their rows are added in the order of their names (`choose(more=...)`).
- Opening the list never logs in. A host that is not connected has one row that says so, and
  Enter on it logs in and lists that host's contexts. So has a host that does not answer
  within 5 seconds, has no contexts, or has damaged files.
- Without fzf, the numbered prompt appears once every host has answered.

The picker runs in its own tab and is anchored to the window the user was in (the "anchor").
kitty.conf passes it as `--anchor @active-kitty-window-id`. For cmd+n the picker is the only
window of a new OS window, so it is its own anchor.

1. If the context is already open anywhere (a window carries its ID), focus it and stop.
2. Otherwise open its tabs in the anchor's OS window: the first window of each tab
   is a new tab (`--type=tab --match window_id:<anchor>`), the others are splits
   (`--type=window --location=vsplit`). Each runs `zmx attach <win-id>` in its saved cwd.
   The match is `window_id:`, not `id:`: `launch` and `set-tab-title` match tabs, and for
   them `id:N` means the tab with id N whenever one exists, which is usually not the tab
   that holds window N.
3. Set the user variables and mark each window `open`.
4. Switch: if the anchor belonged to another context, that context's windows
   in this OS window are marked `detached` and closed. Their zmx sessions keep
   running. The anchor is closed last, because the picker overlay runs over it.

Each OS window therefore holds at most one context at a time. Opening one replaces
the current one in place rather than opening a new OS window.

Layout is an ordered list of tabs and windows. Split geometry is not restored (v1).


## Reattaching and pruning detached windows

Opening a context that is already open only focuses it. Detached windows are never
restored automatically.

The command menu's "Detached windows" entry lists every stored window that is not open in kitty.
Once a remote host is saved it asks first which machine's windows to list (Remote hosts).
- Enter reattaches the chosen one into its context's open OS window: beside a window of
  its own tab if one is open, otherwise as a new tab. Only for open contexts.
- ctrl-x prunes it: ends its zmx session and removes it from the store. Refuses an
  open window. The context itself is kept.
- F3 prunes all of them, after a confirmation. If some could not be pruned, the picker
  stays open and lists them.

ctrl-x and F3 need fzf. The numbered prompt can only reattach.

This is Rex's model: detach keeps a block running out of its window, and
session.move_block places it again on request. Rex has no automatic restore either.

## Startup restore (opt-in)

`_open.json` in the store records the
contexts that were open when last changed (opened, switched out, closed with
cmd+shift+w, killed). It is not updated on quit, so a plain quit still counts as
"open". A damaged `_open.json` counts as empty; the next context that is opened rewrites it.
With `startup_session ~/.config/kitty/contexts/startup.session` enabled
in kitty.conf, `restore_on_launch.py` opens each listed context in its own OS window.
Off by default.

## Restore fidelity

- Each window stores `placement`: `vsplit` or `hsplit` for a split beside its tab's first
  window, `null` for the tab's first window. Restore and reattach use it, so an hsplit comes
  back as an hsplit. Files written before this field load with `null`, which restores as vsplit.
- Tab names are stored, so a renamed tab keeps its name after a restart.

## The command menu (picker)

Every custom command lives in one menu. The picker (`context_picker.py`, logic in
`contexts/menu.py`) runs in its own tab. With no arguments it shows the base menu, which is what cmd+shift+p opens; with
`--command <name>` it runs one command directly, which is how the command palette and the other keys use it.

Base menu: select context (with New context at the top), new context (asks for a name),
rename context, kill context, new tab, split right, split down, rename tab, kill this window,
close context window, detached windows, remote hosts.

Lists use fzf when it's installed (fuzzy search, arrow keys), and a numbered prompt otherwise.
In the detached list: Enter reattaches, ctrl-x prunes, F3 prunes all.
fzf has the colors it has in the shell. The picker is started without one, so `themes/cracked.conf`
sets `FZF_DEFAULT_OPTS` to what `.zshrc` sets. (kitty can read it from the login shell instead, with
`env read_from_shell=`. That holds up every start of kitty until the shell is done, or for 1.5
seconds, after which there are no colors.)

kitty.conf defines an action alias for each command (`ctx_*`), so a key can be mapped to any
of them by name. Four are: cmd+shift+p (`ctx_menu`), cmd+k and ctrl+s, w, m (`ctx_open_context`),
ctrl+s, w, k (`ctx_kill_context`) and ctrl+s, w, h (`ctx_hosts`).

### The floating panel (macOS)

On macOS, cmd+k and cmd+shift+p open the picker in a panel in the middle of the screen: an OS
window of the same kitty, without a frame, above the others (`launch --type=os-panel`). kitty.conf
includes `contexts/panel-<system>.conf`, and `panel-macos.conf` defines the two aliases again. The
picker is the same program and is anchored the same way, so what it opens goes to the OS window
the key was pressed in.

- Only on macOS. On Linux kitty can do it in some desktops (not in GNOME on Wayland), and
  shows an error in the others. There the picker opens in a tab.
- In the panel, cmd+k and cmd+shift+p close it, and the keys for a new tab or split do nothing:
  the panel is an OS window, so they would open inside it.
- fzf draws the rounded border (`CTX_PANEL=1` in the picker's environment, `choose.py`), and
  questions are asked with fzf too, so that they have it. kitty cannot round the panel itself.
  Its square corners lie outside the border, in the background of a kitty window, so over one
  they are not seen. Setting them on the macOS window was tried and had no effect.
- fzf leaves its list on the screen when it ends (`--no-clear`), so the panel closes on the
  picture it had. A message wipes the list first (`choose.say`).
- The panel opens with a cursor in the color of its background, which `panel_watcher.py` puts where
  the prompt will be. `choose.first_cursor` gives it its color just before fzf draws. Otherwise
  `cursor_trail` draws a streak from the corner to the prompt.
- `panel_watcher.py` hides the tab bar in the panel.
- It does not close when it loses the focus. kitty can only hide it then, and the picker would
  stay behind, running.
- kitty's quick-access-terminal kitten is not used: it is a kitty of its own, so the picker in
  it could not open anything in this one.

## Remote hosts

A context lives on one machine: the one that runs its zmx sessions. Its file is kept there
too, in the same directory and the same format as on this machine. Nothing about a remote
context is stored here. This machine keeps only the list of hosts, `hosts.json` in its own
store: `{"version": 1, "hosts": {"<name>": "<ssh address>"}}`.

In short:

1. The host needs zmx. If `zmx` is not on the `PATH` that a command over ssh gets there,
   name it for the host in `config.json` (Settings).
2. ctrl+s, w, h, "Add a host": a name, and what you type after `ssh`. This logs in once.
3. In the list that follows, start a context on the host or open one. Its windows work as
   those of this machine do: tabs, splits, rename, kill, close and reattach.
4. If the connection is lost, the windows wait. ctrl+s, w, h and the host logs in again, and
   they attach again.

What works:

- ctrl+s, w, h (the menu's "Remote hosts") lists the saved hosts. "Add a host" saves one,
  ctrl-x forgets one, and Enter connects to one and lists the contexts stored on it.
- In that list, Enter opens a context, and the first row starts a new one on the host.
  cmd+k lists the contexts of every connected host beside this machine's (Opening a context).
  "New context" elsewhere in the menu asks which machine it is for, once a host is saved.
- A window of a remote context runs `ssh -t` through the shared connection and attaches
  to the zmx session there, starting in the window's stored directory if it exists on that
  machine. Before a context is created or opened, the host is asked whether its zmx can be
  run (Settings), because a window whose zmx is missing closes the moment it opens.
- New tab, splits, killing a window, renaming the tab and renaming the context work in a
  remote window, from the same keys. The work is done in the background (Control path, way
  3), so the result appears a moment after the key, and a failure is shown in kitty's error
  window. A new tab or split starts in the directory its source window was started in:
  kitty knows the directory ssh runs in on this machine, not the one the remote shell is in.
  As on this machine, the window is recorded first and opened after. If recording fails (the
  connection went), no window opens; if kitty cannot open it, the record is taken back; if
  zmx is missing there, the window closes at once and is recorded as detached.
- Closing a remote window (ctrl+s x, cmd+shift+w, or switching to another context) leaves
  its zmx session running and marks the window detached in the store of its machine, in the
  background. If the connection is closed by then, the window stays marked open there.
- "Rename context", "Kill context" (ctrl+s, w, k) and "Detached windows" in the picker
  ask which machine they are for, as "New context" does, once a host is saved. "This
  machine" is the first answer. For a host, the picker connects if need be (the login), asks
  whether zmx can be run there, and then does the same work with that machine's store and
  zmx: the questions name the host, killing a context ends its sessions there, deletes its
  file there and closes its windows here, and a detached window is reattached, or pruned,
  there. This runs in the picker's own process, which may wait for the host.
- A window open in kitty belongs to a stored window only if both name the same machine:
  a window carrying `kitty_host` counts for that host's contexts, a window without it for
  this machine's. So a context here and one on a host that happen to carry the same id
  are not mistaken for each other in the detached list, or when one of them is killed.

When the connection to a host is lost (the laptop slept, the network or the VPN dropped):

- The zmx sessions keep running on the host. Nothing there depends on the connection.
- A window of a remote context stays open, in its tab and split. It says that the
  connection is gone, and waits. Once the shared connection is open again it attaches to
  its session again by itself, so a context with many windows comes back as it was, after
  one login. ctrl+c closes a window that waits. What a window runs is a few lines of this
  machine's `sh` around its ssh (`hosts._WINDOW_SCRIPT`): ssh ends with status 255 when it
  is the connection that failed, and with 0 when the shell on the host is left or the
  session is killed, and only a 255 makes the window wait. Before it says anything, the
  window puts the terminal back to plain keys, off the second screen and without mouse
  reports: a program in the session may have changed those and never got to change them
  back. Keys typed while it waited are dropped. They are not typed into the shell on the host.
- The way back is the picker's "Remote hosts", or any picker command for that host: it logs
  in again, the one step that can ask for a security-key touch. A window that waits asks
  this machine's ssh every 2 seconds whether the connection is open. It never logs in.
- A connection whose network has gone silently looks open to ssh until something notices.
  So the login sets a keepalive on the shared connection, a sign of life every 30 seconds,
  given up after 4 are missed, unless the ssh config already sets `ServerAliveInterval` for
  the host. That is asked with `ssh -G`, which connects to nothing; a `Match exec` line in
  the ssh config runs its command for it, as for any ssh command. Within two minutes a dead
  connection ends, and its windows say so.
- Before that, a key in a remote window fails with "no answer after 15 seconds". The picker
  is quicker: before it uses a connection that is open it asks the host for an answer (one
  more round trip for each picker command for a host). After 5 seconds without one it asks
  whether to close that connection and log in again. It asks because a host that is only
  slow has a connection that works: closing it makes every window on it wait for the login.
- If ssh fails at once although the connection is open (the host allows no more sessions on
  one connection, say), the window keeps ssh's message on the screen and tries again on Enter.
  An ssh that had run for 5 seconds or more is started again without asking.
- A login that hangs is left with ctrl+c: the picker then says it could not connect.

When kitty quits with remote windows open, each window's close is recorded as on any other
close: the watcher starts a background process per window, these outlive kitty, and they
mark the windows detached in the host's store, one after the other under the lock.

Not built yet, for a context on another machine:

- Startup restore: it holds this machine's contexts only. Restoring a remote context at
  startup would need a login.
- A window that is closed while its connection is gone stays marked open in the host's
  store, because the store cannot be reached. That mark only feeds the "N detached" count
  in the list of contexts. Whether a window is open is always read from kitty itself, so
  the detached list and reattaching are right all the same, and the next time the window is
  opened and closed the mark is right again.

How this machine talks to a host (`hosts.Ssh`):

- One shared ssh connection per host (OpenSSH connection sharing). Its socket is
  `~/.ssh/kctx-<hash of the address>`. ssh closes it 10 minutes after its last use, and
  earlier when the host stops answering its keepalive (above).
- Only connecting logs in. It runs in the picker's terminal, so a password prompt or a
  security-key touch is asked where the user sees it. The connection stays open after the
  picker's tab has closed. For that, the login runs as a shell runs a foreground job: in a
  process group of its own that holds the terminal meanwhile. Otherwise a proxy command from
  the ssh config would be hung up when the tab closes, and the connection with it. The
  terminal's suspend key (ctrl+z) is off during the login: there is no shell in the tab to
  resume a stopped login from. Keys typed during the login are dropped afterwards.
- Every other command runs with `ControlMaster=no`, `BatchMode=yes` and `ProxyCommand=false`.
  With a shared connection it goes through it. Without one it fails at once, as "not
  connected", and cannot log in by itself. So no key press and no background work can make
  the security key ask for a touch, and nothing waits for one.
- The host needs zmx and nothing else. The files are read and written by a few lines of
  `sh`: all contexts are read in one round trip (`read_many`), and a file is written to a
  temporary name, counted, and only then moved into place, so a connection that drops half
  way leaves the old file. Deleting a file says whether it was there. The host's login shell
  may be sh, bash, zsh or fish.
- A zmx command whose output is wanted, `zmx kill`, runs through the shared connection too,
  without a terminal (`Ssh.zmx_argv`).
- Every window and every command is one session on the shared connection. A host allows a
  limited number of them per connection (`MaxSessions` in its sshd_config, 10 unless set).
  Opening a context takes one session per window, and one more to save it afterwards.
  While a window is attached the connection stays open, also past the 10 minutes.
- A host that cannot be used raises `HostError`. It is never reported as an empty store or
  as a damaged file. `NoAnswer`, a `HostError`, is the case of a connection that is open
  while the host stays silent.

## Renaming, killing whole contexts

- Rename changes only `label`. The ID is unchanged.
- Killing a context (ctrl+s, w, k, or the menu) ends every zmx session in it, closes its
  windows and deletes its file. The picker asks first. There is no undo.
- Both work for a context on a remote host too: the picker asks which machine (Remote hosts).

## Concurrency (v1)

Kittens, the watcher, and the picker all read and write the same store files. Both
`Local.exclusive()` and `Ssh.exclusive()` hold an advisory file lock (`fcntl.flock`) around
read-modify-write updates, and writes use unique temporary files before atomic rename.

Never call kitty while holding a lock. When a window closes, the watcher takes the local lock
on kitty's UI thread. A picker that held it and waited for kitty's answer would wait for ever,
and kitty with it. So an action changes the store under the lock, lets go of it, and only then
calls kitty; if kitty refuses to open the window, the change is taken back.

- Local lock: `$TMPDIR/kitty-contexts-local-<hash of store dir>.lock`. It is waited for at
  most 2 seconds, because kitty may be frozen meanwhile. After that the action fails with a
  message. A close that could not be recorded leaves the window marked open, which is harmless:
  whether a window is open is always read from kitty.
- Remote lock: `~/.ssh/kctx-<hash>.lock` on this machine, beside the connection's socket. It
  orders the background actions of this machine, and the picker's rename, kill, prune and
  reattach. The picker does not take it when it opens or creates a context, and a kitty on
  a third machine changing the same store is not seen.

## Non-goals (v1)

- Restoring split geometry.
- Detecting zmx session liveness.
- Syncing across machines.
- Kitty's native sessions (`save_as_session`); this project replaces that use case.

## Verification status

Unit tests (`python3 -m unittest contexts.test_contexts`, no kitty needed) cover the
pure logic, the argv of every kitty command, both transports of `_run()`, and each kitten
file's `handle_result` against a fake `Boss`.

The self-test (ctrl+s, w, t) runs against the live kitty: it has kitty run every key-bound
kitten on a throwaway context, drives the cmd+n picker, runs all four mapped aliases
(`ctx_kill_context`, `ctx_menu`, `ctx_open_context`, `ctx_hosts`) from kitty.conf, and checks that an ordinary window is refused remote
control. Those checks are for this machine: where the picker asks which machine a command is
for, it answers "This machine". Afterwards it offers to test each saved remote host whose
connection is open, and on "y" takes a throwaway context through its life there: create,
open, a split made by the key-bound kitten (so in the background), close, the detached list,
reattach, kill. It never logs in. A host that is not connected is named as not tested.
What it made on the host is removed again, also when a check fails; if the connection goes
half way, it closes its windows here and prints what is left to remove on the host by hand.
The unit tests cover which hosts are offered; the remote checks themselves are run only live.

The self-test ran in kitty 0.48.2 on Linux, with a stand-in for zmx and with the real zmx,
and its remote checks with the real ssh client against an sshd on the same machine. On
macOS it was run by hand and passed, before the changes for a lost connection and before it
offered to test a remote host. Startup restore was run the same way as on Linux; it is not
part of the self-test.

Not yet run live:
- On macOS: a lost connection, and the self-test's remote checks.
- `config.json` naming a zmx by host name, on a machine other than the one the tests ran on.
- Remote hosts against a real machine. The unit tests run the remote `sh` lines through a
  stand-in for ssh, under sh, bash, zsh and fish. Creating, opening, reopening, renaming and
  killing a remote context, and reattaching and pruning its detached windows, were run in
  kitty on Linux, with the real ssh client against an sshd on the same machine and the real zmx.
  So were a connection that is cut and one that goes silent, with windows open, and kitty
  quitting with remote windows open. A network that really drops (sleep, VPN) was not.
- The kitty.conf key chords themselves: the self-test has kitty run the kitten files and
  all four mapped aliases, but it does not press keys.
- `close_window` does not prompt when a zmx client is running.
