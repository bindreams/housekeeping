# housekeeping

Housekeeping deletes stale caches every night. It keeps only what you worked with recently.
A chore can delete a cache one day too early or one day too late.
On Windows, it can be up to 2 days too early for a cache that a program had open, see [Approximations](#approximations).

## Rules

- The idle rule: a chore deletes a tracked unit after 2 days without use.
- A chore deletes an untracked unit 14 days after the creation or the pull of the unit.
- A chore deletes a rescue file 90 days after its creation. A rescue file can hold the only copy of your work.
- A chore keeps a unit that a running process uses. The unit counts as used now.
  On Windows, a chore does not see each such use, see [Approximations](#approximations).
- The first-sighting rule: a unit that a chore sees for the first time counts as used now.
- A chore moves a deleted unit to a trash directory on the file system of the unit. Then the chore deletes it there at once.
- When no trash directory is on that file system, a chore deletes the unit in place. Some chores keep the unit instead.
  To delete in place, the chore first renames the unit to `.housekeeping-trash-<16 hex digits>` in the same directory.
  Each path of a unit moves in one step, so a tool never sees half of a path. While a chore moves a unit of several paths, a tool can see some of them gone.
- A unit can have several paths. The chore deletes none of them before it has moved all of them.
  When one path cannot move, the chore moves the others back, keeps the unit and reports an error.
  On Windows, a path that a program has open cannot move. This is no error: the log says `kept <unit>: in use`, and the unit counts as used now.
  On macOS and Linux, moving a directory back counts as a use of the unit. So for a unit that can never move, the chore can report the error once after each 2 days without use, not in each run. On Windows, moving a directory back is no use, so the chore reports the error in each run.
  Three kinds of path do not go back: a path that a tool made again in the meantime, a path that a runner started at the same time already purges, and a path that the system refuses to move back.
  At the first such path the chore stops moving paths back. It deletes that path and the others that are not back yet, and reports an error. It keeps what the tool made. The log then has a line `deleted <unit>` with the size of the paths that did not go back.
  On Windows, the system refuses to move a path back while a program has the path, or a file in it, open. It then usually refuses to delete the path too, so the path stays as a leftover until the program ends.
  On macOS and Linux, a file or symlink goes back as a hard link. The system refuses the hard link in these cases:
  - The file system has no hard links: exFAT, FAT and some network mounts.
  - It is a symlink on HFS+.
  - On Linux with `fs.protected_hardlinks=1`, which is common: the file belongs to another user and you cannot write to it, for example after `sudo diffoci`.
- The runner purges leftovers at the start of each run: the entries of the trash directories, and the renamed units in each directory where a chore ever deleted in place.
  Each file in `${XDG_STATE_HOME:-~/.local/state}/housekeeping/sibling-dirs` holds the path of one such directory. The runner keeps these files. When a directory is missing, for example because its disk is not mounted, the runner looks again in the next run.
  When the runner cannot read a directory, it reports an error in each run. The error names the file that holds the path. Delete that file to end the error.
  When the runner can never delete a leftover, for example because another user owns it or it is immutable, it reports an error in each run.
  On Windows, a leftover on a local disk that a program has open or loaded gives no error. It stays until the program ends, and the next run deletes it.
  The error of the last run names a path in the leftover. Delete the whole leftover, not only this path. On macOS and Linux, use `sudo` if needed.
  The leftover is the entry `.housekeeping-trash-<16 hex digits>-claimed` that contains the path, or the entry `<16 hex digits>-claimed` in the trash directory. The runner adds `-claimed` in its first purge of a leftover, so the name can also be without it.
  For an immutable file, remove the immutable flag first.
  Do not delete the file in `sibling-dirs` for this: that only hides the leftover.
  Chores ignore the renamed units, so a leftover does not stop the cleaning of anything else. It can delay the cleaning of a unit that contains it, once, by about 2 days.
  The runner does not find a renamed unit again in these cases:
  - The directory, or a directory above it, was moved or renamed.
  - The disk is now mounted at another path.
  - The state directory or the file in `sibling-dirs` was deleted, or `XDG_STATE_HOME` changed.

  Such a unit only takes disk space. To free the space, find `.housekeeping-trash-<16 hex digits>`, with or without `-claimed` at the end, and delete it.
- A root is a cache directory that a chore takes from its `root` key or from the default rule of the tool, before any subdirectory.
- A chore follows a symlink at a root. It resolves the root once, and logs the debug line `<root> resolves to <target>`. All other rules apply below the resolved path.
- A chore does not follow a symlink below a root. It skips it and logs one warning for each run. A symlink that is a unit is removed as a link.
  On Windows, a junction and a folder where a volume is mounted count as symlinks.
- A symlink to a missing path counts as a missing root. A missing root is not an error.
- A root that exists and is not a directory is an error. This includes a symlink to a file. The chore reports each bad root and skips it. It skips each root inside a bad root too. It cleans its other roots as usual, and it exits with 1.

The idle rule deletes units from the third or fourth night, because of the first-sighting rule.

### Approximations

- On macOS, a chore resets the atime of each file that a tool read. The chore does this every night.
- A tool can read a file between the atime check and the reset. The reset then hides that use.
- A chore sees only the first use after a reset.
- After a missed run or a failed run, a unit can look older than it is.
- On Linux, the system updates a stale atime by itself (`relatime`). A chore does not reset the atime.
- On Linux, a chore can see a unit as at most one day older than it is.
- On a `noatime` mount, a chore skips the idle rule. The log says so.
- On Windows, NTFS can record reads. It then updates a stale atime by itself, at most once an hour. A chore does not reset the atime. It can see a unit as at most one hour older than it is.
- By default, Windows Server does not record reads on NTFS. Other editions record them only when the system drive is small enough, by [a limit that Windows sets](https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-fsa/4e3695bd-7574-4f24-a223-b4679c065b63).
  To see the setting, run `fsutil behavior query disablelastaccess`.
- On Windows, a chore skips the idle rule on a volume where Windows does not record reads. This is also the case for every volume that is not NTFS or ReFS, and usually for a Dev Drive, which is ReFS. The log says so.
- On macOS and Linux, a rename or a change of the permissions of a directory in a unit counts as a use of the unit. On Windows, only a rename below the top directory of the unit does.
- A chore does not see a use through an APFS clone.
- Two units can share a hard link or a clone. The runner does not handle this case.
- A hard-linked unit in daily use can look idle on macOS. A chore can delete it.
- On macOS, launchd starts a missed run at the next wake from sleep.
- On macOS, launchd does not start a missed run when the Mac was off at 03:30.
- On Linux, `Persistent=true` makes systemd start a missed run when the timer starts again, for example at your next login.
- On Linux, systemd also starts a missed run after a resume from suspend.
- A missed run happens during working hours.
- A tool can fail once when it starts to use a unit while a chore deletes that unit, or when it changes a unit while a chore checks that unit.
- On Windows, a chore keeps a directory open while it looks at the contents. A tool that renames or deletes this directory at that moment, or a directory above it, fails once.
- A chore cannot always finish the in-use check. When this happens, the chore deletes nothing that night.
- When a chore cannot finish the in-use check, the run exits 1.
- On macOS, the in-use check uses `lsof`. On Linux, the check reads `/proc`.
- On Windows, the in-use check has three parts. It reads the working directory and the command line of each of your processes. It asks Windows for each program file and DLL in a unit whether a process has it loaded, except on a network drive. Windows refuses to move a unit while a process has a file or a directory in it open, and the chore then keeps the unit.
- On Windows, a chore looks for open and loaded files of a unit only when the unit is due. When the program ends before that, the chore misses each use that changed neither an access time nor a modification time in the unit. So a chore can delete a unit up to 2 days too early, even shortly after the program ended. In every run, the in-use check looks for a working directory in the unit, and for an argument that is, as a whole, a full path in it.
- On Windows, a dry run does not try the move. So it can list a unit with an open file as `would delete`.
- On Windows, a chore keeps a unit on a local disk while a program runs from a hard link of one of its files in another place. For example, uv links the files of its cache into environments.
- On a local disk on Windows, a chore can delete a unit with a data file that a program mapped into memory and then closed. A program file or a DLL that is mapped this way keeps its unit. On NTFS, the program still sees the right contents after the delete. On exFAT and FAT32, the unit leaves its place, and the first purge after the end of the program frees its space.
- Windows does not keep a batch file (`.bat`, `.cmd`) open while it runs. The in-use check sees a running batch file only when its full path is an argument of its own, or when a program works in a directory of the same unit. Otherwise a chore can delete the unit, and the batch file then stops with an error.
- When `lsof` fails, the in-use check cannot finish.
- When Windows cannot say whether a process has a file of a unit loaded, or what the real path of the unit is, the chore keeps this unit and reports an error. When another process is deleting an entry of the unit, or has it open and does not share it, there is no error: the log says `kept <unit>: in use`.
- On macOS, `lsof` cuts the name of a file that is deeper than 1024 bytes. For a name of 768 bytes or more, the in-use check compares the device and the inode of the file with those of the path. When they differ, or when `lsof` gives no device or inode, the in-use check cannot finish.
- On Linux, the kernel cannot give a path of 4096 bytes or more. When an open file, a working directory or a program has such a path, the in-use check cannot finish.
- A process can deny access to its open files. On Linux, a process that is not dumpable does this, for example `ssh-agent`. On macOS, `lsof` does not list a process that runs with the rights of root, for example `login`. On Windows, a process can deny access to its working directory and its command line.
- The in-use check looks at each of your processes. On macOS and Linux, a process is yours when its real, effective or saved user is you. When a process denies access to its user, the check cannot know whose process it is. The check treats this process like a process that denies access to its open files.
- When a process denies access on macOS or Linux, the in-use check does not see its working directory and the files that it has open or loaded. On macOS, the check also does not see the command line. On Windows, it may not see the working directory or the command line. On macOS and Linux, a chore can delete a unit that only this process holds open. On Windows, what this process holds open still keeps its unit. On macOS and Windows, a chore can delete a unit that only the command line of this process names.
- In each in-use check, the log has one line for each process of yours that denies access, with its PID and its name. All processes that deny access to their user share one line. This line has their number and their names.
- When the log rotation fails, the runner reports an error. The run exits 1.
- After a failed log rotation, the run continues and appends to the log.
- On macOS and Linux, the runner raises the open-file limit to 10240, or to the hard limit when that is lower. On Windows, the limit is always 8192.
- A chore does not delete a unit inside a directory tree deeper than the open-file limit. The chore reports an error for that unit.
- A chore cannot read some subdirectories. For such a subdirectory, the chore uses the times of the subdirectory itself. The chore skips its contents.
  On a local disk on Windows, a subdirectory that the chore cannot list keeps its unit. The chore reports an error each time the unit is due.
- A chore does not recognise a cache under a second name that a mount gives it, such as a bind mount on Linux. The [uv](#uv) and [prek](#prek) chores recognise the uv cache in one case: when a symlink in a virtual environment points to a directory in it by that name.
- On Windows, a volume can be mounted to a folder in a unit. When a chore deletes the unit, the volume loses this mount, and its files stay. A use of those files does not count as a use of the unit.
- On Windows, a cache, a trash directory or the state directory can be on a volume that has no drive letter. A chore deletes nothing there and reports an error. The `cargo` chore is an exception, because cargo itself deletes.
  When the state directory is on such a volume, a chore also deletes nothing in place, on any drive. Give the volume a drive letter to end the errors. The paths in the config file can stay as they are. The log then shows the drive letter.

### Network drives

- The in-use check lists only the processes of this computer, also for a cache on a network drive.
- On Windows, you can configure a cache on a disk of this PC as a share, such as `\\localhost\C$\...`. The in-use check then does not see a DLL that a program loaded by its local path.
  When the unit goes, the program can fail, and the runner reports an error in each run until the program ends. Configure such a cache by its local path.
- On Windows, a chore skips the idle rule on a network drive, because it cannot know whether the server records reads.
- On Windows, a program that only names a unit on a network drive as an argument protects it only in the spelling on the disk of the server, with the same server name as in the path of the cache. A drive letter of another logon session, or one that `subst` made, does not protect the unit. A dry run can list such a unit as `would delete`.
- On Windows, a uv or prek cache on a network drive keeps all archives while a symlink in a directory for pointers to archives leads to a local disk, to another share or to a missing drive letter. A cache on a local disk keeps them while such a symlink leads to a share or to a missing drive letter. The log has a warning that names the symlink.
- On a network drive on Windows, a chore must clear the read-only attribute of a file to delete it, and sets it back at once. The same holds for every drive on Windows before build 17763 (version 1809), which is untested.
  All hard links of a file share this attribute. When the run is interrupted in between, for example by a power cut, a kill, a lost connection or the time limit of the chore, a hard link outside the deleted unit can stay writable. Its content does not change.
  After a power cut, a kill or the time limit, nothing names the file. If you keep read-only hard links to files in such a cache, check them after an interrupted run and set the attribute again:

  ```bat
  attrib +r <file>
  ```

### General temp directories

Housekeeping deletes nothing from a general temp directory such as `/tmp` or `%TEMP%`.

A chore for one tool knows which files are its cache, how the tool locks them, and that the tool can make them again.
For a file in a general temp directory, nothing tells a cleaner which program made it or who still needs it.
A program can read such a file once a month, and crash when the file is gone.
It does not have to keep the file open in between, so the in-use check does not see it, and no age limit is long enough to be safe.
This limit applies to every cleaner that works by age, for example `tmpreaper`.

## Installation

1. Install the runner:

   ```sh
   uv tool install "git+https://github.com/bindreams/housekeeping@release#subdirectory=runner"
   ```

   Use `@v<version>` in place of `@release` to pin a version.
   Install the runner only with uv. pip and pipx do not find its library, because the package named `housekeeping` on PyPI is another project.
   The runner keeps a private uv cache in `<cache>/housekeeping/uv`.
   `<cache>` is `${XDG_CACHE_HOME:-~/Library/Caches}` on macOS, `${XDG_CACHE_HOME:-~/.cache}` on Linux and `%LOCALAPPDATA%` on Windows.
   The runner sets `UV_CACHE_DIR` to the private cache for the chores.
   When you set `UV_CACHE_DIR` in the scheduler file, the runner gives your value to the chores as `HOUSEKEEPING_USER_UV_CACHE_DIR`.
   The `uv` chore then cleans your cache, the one that `uv cache dir` reports for you.

2. Download the scheduler files. Use a tag in place of `release` to pin a version.
   The scheduler runs the runner every day at 03:30.
   - macOS:

     ```sh
     curl -fsSLO --create-dirs --output-dir ~/Library/LaunchAgents \
       https://raw.githubusercontent.com/bindreams/housekeeping/release/setup/macos/io.github.bindreams.housekeeping.plist
     launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/io.github.bindreams.housekeeping.plist
     ```

   - Linux:

     ```sh
     curl -fsSLO --create-dirs --output-dir ~/.config/systemd/user \
       https://raw.githubusercontent.com/bindreams/housekeeping/release/setup/linux/housekeeping.service
     curl -fsSLO --create-dirs --output-dir ~/.config/systemd/user \
       https://raw.githubusercontent.com/bindreams/housekeeping/release/setup/linux/housekeeping.timer
     systemctl --user enable --now housekeeping.timer
     ```

     A systemd user timer runs only while your user manager runs.
     Without linger, the user manager runs only while you are logged in.
     So the timer does not start a run at 03:30 when you are logged out.
     On a machine that you do not log in to, run `loginctl enable-linger $USER`.

The scheduler does not read your shell profile.
A cache path that only a profile variable sets must go into the `root` key of the chore in the config file.
The Configuration section describes that file.
Examples are `PREK_HOME` and `RUSTUP_HOME`.
Some variables must also go into the scheduler file.
The cargo chore runs through the rustup proxy, so it needs `CARGO_HOME` and `RUSTUP_HOME` there.
The brew chore needs `HOMEBREW_CACHE` there, because brew reads that variable itself.
On macOS, add a variable under the `EnvironmentVariables` key of the plist.
On Linux, add an `Environment=` line to the service.

## Chores

The config directory is `${XDG_CONFIG_HOME:-~/.config}/housekeeping`.
The examples below use the default, `~/.config/housekeeping`.
Download each chore that matches your software:

```sh
curl -fsSLO --create-dirs --output-dir ~/.config/housekeeping/chores \
  https://raw.githubusercontent.com/bindreams/housekeeping/release/chores/<name>.py
```

Use a tag in place of `release` to pin a version.
To update the chores, download them again from `release`.

## Update

To update the runner, install it again:

```sh
uv tool install --reinstall "git+https://github.com/bindreams/housekeeping@release#subdirectory=runner"
```

A runner that you pinned with `@v<version>` changes only when you install another version.

## Configuration

The file `config.yaml` in the config directory is optional.
In every string value except `log.rotate.age` and `log.rotate.size`, the runner expands `${VAR}` and `${VAR:-default}` first.
Then the runner expands `~`. On Windows, `~` is `%USERPROFILE%`.
An empty variable counts as unset.
When the home directory is not an absolute path, the runner and each chore stop with an error and change nothing.

On Windows, a backslash only separates the parts of a path. Only `${` starts a variable, and every other `$` stays, as in `\\server\D$`.
The `root` of a chore must be a full path: a drive with a backslash or slash after it, as in `D:\caches`, or a share. `\caches` and `D:caches` are errors.
Write a path with backslashes in single quotes. In double quotes, a backslash starts an escape, so YAML changes the path or refuses the file.

```yaml
chores:
  npm:
    root: 'D:\caches\${USERNAME}\npm\_cacache'
```

The values below are the defaults, and the `chores` entry is an example.

```yaml
trash-dirs:
  - ${XDG_STATE_HOME:-~/.local/state}/housekeeping/trash
chores:
  npm:
    executable: ~/.local/share/fnm/aliases/default/bin/npm
log:
  path: ${XDG_STATE_HOME:-~/.local/state}/housekeeping/housekeeping.log
  rotate:
    count: 5
    age: null
    size: 10M
```

- `trash-dirs` lists the trash directories. A chore uses the first entry on the file system of the unit.
  A list that you write replaces the default list, so keep the default entry in it.
  When a disk holds a cache and has no trash directory, add an entry on that disk. Otherwise the runner keeps one small file for each directory where a chore deleted in place, and looks in each of these directories in every run.
- The runner purges only the trash directories that `trash-dirs` gives now, and chores ignore every directory named `.housekeeping-trash`.
  When you remove or change an entry, delete `.housekeeping-trash` in the old directory yourself. Otherwise a leftover in it can stay and take disk space.
  This also applies to the default entry: a `trash-dirs` list without it removes it, and a change of `XDG_STATE_HOME` moves it.
- Do not put a trash directory inside a cache that a chore cleans. The chore can delete it together with the cache item around it.
  The next delete then makes the directory of that item again, with only `.housekeeping-trash` in it, and the tool can take it for a cache item.
  If you run a chore file by hand at the same time as the runner, a unit can also be deleted only in part.
- With `log.path: null`, the runner writes the log to stderr.
- On macOS, the scheduler command appends that stderr to `${XDG_STATE_HOME:-~/.local/state}/housekeeping/launchd.log`.
- On Linux, systemd writes it to the journal.
- The runner does not rotate the stderr log.
- The runner rotates the log at the start of a run when the log is older than `age` or larger than `size`.
- `age` is `null`, a number of seconds, or a text such as `30d` or `1w`.
- `size` is `null`, a number of bytes, or a text such as `10M` or `500K`.
- The runner keeps at most `count` rotated files. After a rotation, it removes each rotated file with a number above `count`.
- With `count: 0`, the runner keeps no rotated file. At a rotation, it truncates the log.
- Each chore documents its own keys in the table below.
- Each state file has a format version.
- When a chore reads an unknown version of its state file, it starts with an empty state.
  The first-sighting rule then applies again.
- A pin is the `rev` or the `branch` of the runtime in the header of a chore.
- When the runner reads an unknown version of `runner.json`, it forgets the pins and the log start time.
  The runner then prunes the private uv cache if a chore has a pin. The log age starts again.

## Running the runner

```sh
housekeeping run [--dry-run] [--chore NAME]
```

- `--dry-run` is described in the next section.
- `--chore NAME` runs only the chore `NAME`. `NAME` is the file name of the chore without `.py`.
  The runner still purges the leftovers and prunes the private uv cache.
  When no chore has this name, the run exits 1.
- Each chore has a time limit of 7200 seconds. The prune of the private uv cache has the same limit.
  Set `HOUSEKEEPING_CHORE_TIMEOUT` to a number of seconds above zero to change the limit.
  The scheduler does not read your shell profile, so put the variable into the scheduler file.
  A value that is not a number above zero gives a warning, and the runner uses 7200 seconds.
- When a chore reaches the limit, the runner kills the chore and its child processes. The log says `timed out`. The runner starts the next chore when the killed chore has ended.
  If the chore cannot end, for example because a dead network drive holds it, the runner waits without a limit and keeps the run lock, so nothing is cleaned until that process ends.
  When the system refuses the kill, the chore may still run. The log then has an error that says so, and the runner starts the next chore.
- On macOS and Linux, the runner cannot kill a child process that runs as another user, for example through `sudo`, one that started a session or a process group of its own, or what such a process starts.
  On macOS, the runner waits up to 60 seconds for the killed child processes to end. When some have not ended by then, the log has an error with their PIDs. A child process that is still exiting can count as ended, and hold its files for a moment longer.
  On Linux, the runner does not wait for the killed child processes, so one can still hold its files when the next chore starts.
- On Windows, a process that a chore leaves running ends when the chore ends. When the runner ends for any reason, its chore and the child processes of the chore end too.
  Before the next chore, the runner waits for the end of these child processes without a limit, but not for one that denies it access. When such a process still runs at the kill, the log has a warning with its name and its PID.

### Exit codes

- `0`: no step failed.
- `1`: a step failed. These steps can fail:
  - the config file is not valid, or the runner cannot read it;
  - the runner cannot save its state file;
  - another run holds the run lock;
  - the state directory or the run lock cannot be used (the runner runs no chore then);
  - the runner cannot list the `chores` directory;
  - the log cannot open (the runner writes the log to stderr and runs the chores);
  - the log rotation, the trash purge or the prune of the private uv cache failed;
  - a chore exited with a code other than 0, reached the time limit, or did not start, or the runner could not see how it ended;
  - `--chore` names no chore.
- `2`: the command line is not valid.

## Dry run

`housekeeping run --dry-run` deletes nothing.
It changes no tool cache, no state and no file time of a unit.
Each chore gives the dry-run flags to its tool commands.
The run still appends to an existing log.
uv can still fill the private uv cache.

## Release

On `main`, each chore pins the runtime with `branch = "main"`.
A release replaces each pin with `rev = "<D>"`, where D is the tip of `main`.
A `rev` pin needs no network at night.

To release, run the `Release` workflow from the Actions tab with the `version` input.
The version must equal `version` in `pyproject.toml`.
The workflow works in three steps:

1. It checks that `test.yml` passed for the tip of `main`, and that the version matches.
   When a check fails, the workflow stops.
2. It builds the release tree with `scripts/release_tree.py`.
   The tree is the tree of D with the new pins.
   The script fails when a chore has no pin, or when anything else changes.
3. It commits the tree with two parents: the previous `release` commit and D.
   The first release has only D.
   It pushes the commit to `release` and tags it `v<version>`.

The release commit and D differ only in the pin lines.

## Chore table

On Windows, `<cache>` is `%LOCALAPPDATA%` and `~` is `%USERPROFILE%`. For `cargo-xwin`, `<cache>` is the local application data folder that Windows names, whatever `LOCALAPPDATA` says.

| Chore | What it cleans | Config keys |
|---|---|---|
| `uv` | The uv cache: environments, archives, the files that archives share, built wheels, git checkouts and interpreters. It never runs `uv cache prune`. | `root`: the cache directory, default `uv cache dir`. `executable`: the uv binary. |
| `npm` | The npm cache `_cacache`: the content files, the index files and the `tmp` entries. It never runs `npm cache verify`. | `root`: the `_cacache` directory, default `<npm config get cache>/_cacache`. `executable`: the npm binary. The chore uses it only when `root` is not set. |
| `prek` | The prek cache: the entries of `repos`, `hooks`, `scratch`, `tools` and `updates`, the entries two levels below `cache`, the archives, the files that archives share and the idle entries two levels below `cache/uv`, and the files in `patches`. It never runs `prek`, and it never touches the logs. | `root`: the cache directory, default `$PREK_HOME`, else `${XDG_CACHE_HOME:-~/.cache}/prek`, or `%LOCALAPPDATA%\prek` on Windows. |
| `pre-commit` | The pre-commit cache: the `repo*` directories with their rows in `db.db`, and the `patch*` files. It never runs `pre-commit`, and it never runs `pre-commit gc`. | `root`: the cache directory, default `$PRE_COMMIT_HOME`, else `${XDG_CACHE_HOME:-~/.cache}/pre-commit`. |
| `cargo` | The cargo download cache, with `cargo clean gc`. cargo decides what it deletes. | `executable`: the cargo binary. |
| `brew` | The entries of `<brew --cache>/downloads`. It never runs `brew cleanup`, and it never touches anything outside `downloads`. | `executable`: the brew binary. |
| `rustup` | The idle toolchains in `<root>/toolchains`, each with its file in `update-hashes`. | `root`: the rustup home, default `$RUSTUP_HOME`, else `~/.rustup`. `executable`: the rustup binary. |
| `bazelisk` | The entries two levels below `<root>/downloads`: the Bazel binaries, the digest files and the partial downloads. | `root`: the Bazelisk home, default `$BAZELISK_HOME_<OS>`, else `$BAZELISK_HOME` (each also from `~/.bazeliskrc`), else `<cache>/bazelisk`. |
| `diffoci` | The diffoci local cache. All entries of the root are one unit. The root stays. | `root`: the cache directory, default `$DIFFOCI_LOCAL_CACHE`, else `<cache>/diffoci`. |
| `cargo-xwin` | The entries of the cargo-xwin cache: `xwin`, `windows-msvc-sysroot`, `cmake` and the tool symlinks. | `root`: the cache directory, default `$XWIN_CACHE_DIR`, else `<cache>/cargo-xwin`. |
| `vscode-cpptools` | The IntelliSense cache of the VS Code C/C++ extension: the per-hash directories with the browse database, and the `ipch/<hash>` directories with the precompiled headers. | `root`: the cache directory, default `<cache>/vscode-cpptools`, or `%LOCALAPPDATA%\Microsoft\vscode-cpptools` on Windows. |

### uv

- The chore needs uv 0.12.23 or newer. It reports an error for an older uv.
- Without `root`, the chore asks uv for the cache with `uv cache dir`. It gives uv your `UV_CACHE_DIR`, which the runner passes as `HOUSEKEEPING_USER_UV_CACHE_DIR`. It never gives uv the private cache of the runner.
  The chore reports an error when `uv cache dir` prints an empty or relative path.
- A pointer names an archive. On macOS and Linux, uv makes a symlink to the archive. On Windows, uv writes a small text file such as `archive-v0/<id>`. The chore reads both kinds on every system. Pointers are in `wheels-v*`, `sdists-v*` and `environments-v*`.
- The chore follows a symlink at the root. It compares the symlinks that point into archives with the real path of the root.
- The chore skips a symlink at `builds-v*`, `git-v*`, `interpreter-v*`, `python-v*`, `binaries-v*`, `osv-v*`, `archive-v*`, `simple-v*` or `flat-index-v*` in the root, and logs a warning.
- The chore skips the night when uv holds the cache lock. A long-running uv process, such as a `uvx` MCP server, blocks the cleanup for as long as it runs.
- An archive that no pointer and no cached environment names goes after 14 days. Other entries go after 2 days without use.
- uv 0.14.0 and newer, and an older uv with a preview feature, can keep a file of a wheel once in `files-v*`. Every archive that has the file then holds a hard link to it. The chore deletes such a file when it has no other hard link. This is in the night that deletes its last archive, or in a later night when something else still has a hard link to it, such as a virtual environment or an archive that waits in the trash.
  A file with more hard links counts as freed only when its last hard link goes.
  Where the file system has no hard links, each archive has its own copy. The chore then deletes every file in `files-v*`, and uv makes it again when it needs it.
  The chore skips a symlink at `files-v*` and logs a warning. It keeps an entry in `files-v*` that uv does not make, and names it in the log.
- A cached environment goes with its build lock `<hash>.lock`.
- A build lock `<hash>.lock` with no environment `<hash>` beside it goes after 2 days without use, in every link mode.
- The chore keeps every archive when it finds the symlink link mode.
  It reads `UV_LINK_MODE`, and `link-mode` or `[pip] link-mode` in each `uv.toml` that uv reads at the user and system level.
  On Windows, these files are `%APPDATA%\uv\uv.toml` and `%SYSTEMDRIVE%\ProgramData\uv\uv.toml`. There, uv and the chore ignore `XDG_CONFIG_HOME` and `XDG_CONFIG_DIRS`.
- The chore cannot see a `uv.toml` or a `pyproject.toml` with `[tool.uv]` in the working directory of uv or a parent directory, such as `~/uv.toml`. It also cannot see the `--link-mode` flag.
  Such a setting can break an environment outside the cache after the cleanup.
- The chore assumes the symlink link mode when it cannot read or parse a `uv.toml` that uv uses. It also does this for a `uv.toml` that is larger than 64 KiB. On macOS and Linux, it skips a user `uv.toml` that it has no permission to read, as uv does. On Windows, such a file also causes this assumption.
  A relative `UV_CONFIG_FILE` also causes this assumption, and so does a relative `APPDATA` on Windows. A relative `XDG_CONFIG_DIRS` entry causes it only before the first entry with a `uv/uv.toml` file. The chore logs a warning for each assumption.
- Put `UV_LINK_MODE` into the scheduler file. Also put `XDG_CONFIG_HOME`, `XDG_CONFIG_DIRS` and `UV_CONFIG_FILE` there, each one that you set.
  The scheduler does not read the shell profile, and the chore reads these variables from its own environment.
- An entry of `environments-v*` that holds `pyvenv.cfg` or `CACHEDIR.TAG` is a virtual environment, finished or not. It goes as one unit after 2 days without use.
- `uv run --with` and `uvx` put a virtual environment into an archive, and a pointer in `environments-v*` names that archive. An archive with `pyvenv.cfg` or `CACHEDIR.TAG` at its top is such an environment. The chore reads no symlink in any other archive.
- A cached environment keeps the archives that it links to. uv makes such links in the symlink link mode.
  A symlink keeps an archive when it points directly into it. A symlink whose target is itself a symlink keeps every archive when its final target is in an archive.
  A symlink from an archive into the same archive keeps nothing.
  The chore does not see symlinks into the cache from a directory outside it, also when a cached environment uses that directory. A symlink to a directory that contains the cache is not seen as a use of the archives in it.
  A path can name the cache differently: through a second mount, or on Linux in another letter case when the file system ignores case. The chore does not see a symlink from a cached environment to a file in an archive by such a path.
- The chore deletes no archive that night when it cannot find every pointer, and logs the reason. This is so in these cases:
  - The chore cannot read the cache directory or an entry of a pointer directory or of a virtual environment, or cannot look up the target of a symlink there, for example in a loop of symlinks.
  - The chore cannot find out whether an archive is a virtual environment.
  - A symlink stands at `wheels-v*`, `sdists-v*` or `environments-v*`.
  - A symlink in a pointer directory names no archive. In a virtual environment, this counts only for a symlink to a directory of the cache outside that environment, for one whose target is itself a symlink and whose final target is in an archive, and on Windows also for a symlink that the chore cannot compare with the cache, such as one to a network share.
  - A file in a pointer directory should be a pointer and is none, for example a half-written one. The chore ignores such a file directly in `wheels-v*`, `sdists-v*` or `environments-v*`.
  - A pointer, or a symlink in a virtual environment, names an archive that exists, but the name of its directory is different, for example in letter case.
- A symlink that names no archive, a file that is no pointer, and a pointer with a different name than its archive go with their unit after 2 days without use. The chore then deletes archives again.
  An entry that the chore cannot read keeps the archives until you make it readable or remove it. On macOS and Linux, such an entry in a virtual environment in `environments-v*` goes with the environment after 2 days without use. On Windows, a directory that cannot be listed also keeps its environment.
  A virtual environment in an archive does not go while one of these cases holds. The archives then stay until you remove the entry that the log names or make it readable.
  A symlink at `wheels-v*`, `sdists-v*` or `environments-v*`, or directly in one of them, belongs to no unit. Neither does a directory in `environments-v*/<hash>`, or a symlink there that names no archive, or a pointer there with a different name than its archive. The archives then stay until you remove the entry that the log names.
- The chore does not read a file with a leading dot in its name, or with the extension `lock`, `whl`, `http`, `rev` or `msgpack`. In a virtual environment, it reads only the files directly in an entry of `environments-v*`, except `pyvenv.cfg` and `CACHEDIR.TAG`. Such a file counts when it is a valid pointer. The chore does not enter the directory `src` into which uv unpacks a source distribution in `sdists-v*`, so a symlink in it neither keeps an archive nor stops the cleaning. A package with the name `src` is not affected.

### npm

- Each content file, each index file and each `tmp` entry of `_cacache` is one unit.
- The chore asks npm for the cache path with `npm config get cache`. It does this only when `root` is not set.
  npm writes a log for each command and deletes the oldest logs beyond 10.
  So the chore sends the log of this command to a private temporary directory. Your npm logs stay as they are.
  The chore also turns off the npm update notifier for this command. The notifier writes a file beside the cache and uses the network.
- When fnm manages your Node.js, npm is on `PATH` only in your shell, so a scheduled run does not find it. Set `executable` or `root`.
  On Windows, the value depends on your setup:

  ```yaml
  chores:
    npm:
      executable: '${APPDATA}\fnm\aliases\default\npm.cmd'
      # or: root: '${LOCALAPPDATA}\npm-cache\_cacache'
  ```

  The `executable` is right when fnm uses its default directory and has an alias `default`. The `root` is right when npm uses its default cache.

- The chore does not read the index files, because a read would change their atime every night.
- A fresh index file can point to a content file that the chore deleted.
  The next npm command that uses this index file can fail once with the error `ENOENT`. It makes no request to the registry.
  The command after it gets the data from the registry again and works.
- The chore follows a symlink at `_cacache` and at the npm cache directory. It skips a symlink at `content-v2`, `index-v5` or `tmp`, and logs a warning.

### prek

- The chore never runs prek. Every prek command truncates `prek.log`, the log of your last real run.
  The chore never touches `prek.log` or a `_logs` directory.
- Each entry of `repos`, `hooks`, `scratch`, `tools` and `updates` is one unit. `updates` holds the Git history that `prek update` reads, one directory for each repository. prek fetches a missing one again. Each entry two levels below `cache` is one unit, except in `cache/uv`.
  A unit goes after 2 days without use.
- `cache/uv` is the uv cache of prek. The chore cleans it only while uv does not hold `cache/uv/.lock`. Each entry two levels below `cache/uv` is one unit, except the archives and the files in `files-v*`. The chore cleans `files-v*` by the rule of the [uv chore](#uv).
  It goes after 2 days without use.
- An archive in `cache/uv/archive-v*` goes after 14 days, when no pointer, no hook venv and no cached environment names it.
- Pointers to archives are in `cache/uv/wheels-v*`, `sdists-v*` and `environments-v*`, in every link mode. They are symlinks or, on Windows, small text files, as in the cache of the [uv chore](#uv).
  While the archive of a pointer is missing, uv cannot install a wheel from a local path, and cannot install a wheel from an index without the network. So the chore keeps each archive that a pointer names.
  A pointer goes with its unit after 2 days without use. Its archive can go the same night.
- A virtual environment in `cache/uv`, in `environments-v*` or in an archive, keeps the archives that it links to. The chore reads the files in it by the rules of the [uv chore](#uv).
  Unlike the [uv chore](#uv), this chore does not count a read of an archive as a use of its pointer.
- uv makes more symlinks when its link mode is `symlink`: `UV_LINK_MODE`, or `link-mode` in a `uv.toml`.
  A hook venv in `hooks` then links into its archives. The chore keeps each archive that such a link names.
  The chore does not see symlinks into `cache/uv` from a directory outside it and outside `hooks`, also when a hook or a cached environment uses that directory. A symlink to a directory that contains the cache is not seen as a use of the archives in it.
- The chore keeps every archive for the night, and logs one warning, when it is in doubt which archives are named.
- It is in doubt when it cannot read an entry, or cannot look up the target of a symlink.
- It is in doubt when `hooks` is a symlink.
- It is in doubt when a symlink in `hooks` points to `cache/uv` or to a directory in it that is in no archive.
- It is in doubt when the target of a symlink in `hooks` is itself a symlink, and its final target is in an archive.
- It is in doubt when a pointer bucket is a symlink.
- It is in doubt when a symlink in a pointer bucket, outside a virtual environment, points to no archive, or when a file there, except directly in the bucket, should be a pointer and is none, for example a half-written one.
  The archives then stay until the unit with that entry goes, 2 days after its last use, or until you remove the entry that the log names.
- It is in doubt when a symlink in a virtual environment in `cache/uv` points to `cache/uv` or to a directory in it that is outside that environment and in no archive, or when its target is itself a symlink and its final target is in an archive.
  A virtual environment in an archive does not go while such a symlink is in it. The archives then stay until you remove the symlink that the log names.
- It is in doubt when the file system finds an archive under another name than its directory has, for example in letter case.
- It is in doubt when a symlink points to a directory in `cache/uv` by a path that names `cache/uv` differently: through a second mount, or on Linux in another letter case when the file system ignores case. The chore does not see a symlink from a virtual environment to a file in an archive by such a path.
- A file in `patches` goes 90 days after its creation. It can hold your unstaged changes.
- The chore skips the night when prek holds `<root>/.lock`. prek 0.5.12 and newer hold it while any prek command runs. Older prek holds it while it clones a repository.
- The chore follows a symlink at the root. A symlink in a hook venv that points into the archives counts as a reference, by the real path or by the path through the symlinked root.
- The chore skips a symlink at `repos`, `hooks`, `scratch`, `tools`, `updates`, `cache`, `cache/uv` or `patches`, and logs a warning.
  A symlink that is a unit is removed. The chore does not follow it.
- A `PREK_HOME` that is not an absolute path is an error, after a leading `~` is expanded.
  The chore ignores an `XDG_CACHE_HOME` that is not absolute, as prek does. On Windows, prek and the chore ignore every `XDG_CACHE_HOME`, and a relative `LOCALAPPDATA` is an error.
- The scheduler does not read the shell profile. Set `root` when only the profile sets `PREK_HOME`.

### pre-commit

- The chore never runs pre-commit.
- Each `repo*` directory in the cache is one unit. A unit goes after 2 days without use.
  Before the chore deletes the directory, it deletes the rows of the directory from `db.db`.
  pre-commit stores real paths. The chore compares the real path of the directory with the real path of each row, so a row that uses another spelling of the path also goes.
  The next pre-commit run clones the repository again.
  When the directory cannot move, for example because a program on Windows has a file in it open, the chore puts the rows back.
  When the rows cannot go back, that is an error, and the next pre-commit run clones the repository although the directory is still there.
- The chore opens `db.db` for writing only. It never creates the file, and it never waits for the database.
  When another process holds the database, the chore keeps the directory for that night.
- A `db.db` that is missing, is not a database, or has no `repos` table counts as no rows. The chore deletes the directory.
  Any other database error is an error. The chore keeps the directory.
- A `db.db` that is not a regular file (a symlink, a directory or a FIFO) keeps every `repo*` directory for the night.
  The chore does not open it, and logs one warning. The rows cannot go, and a row without its directory breaks pre-commit.
- A `patch*` file goes 90 days after its creation. It can hold your unstaged changes.
- pre-commit takes `<root>/.lock` to create `db.db` and to install a repository. It does not take the lock to run a hook.
  The chore skips the night when pre-commit holds the lock. The in-use check protects a running hook.
- The chore follows a symlink at the root.
  A `repo*` directory or a `patch*` file that is a symlink is not a unit. The chore skips it and logs a warning.
- A cache path that is not absolute is an error. An empty `PRE_COMMIT_HOME` or `XDG_CACHE_HOME` counts as not set.
- The scheduler does not read the shell profile. Set `root` when only the profile sets `PRE_COMMIT_HOME`.

### cargo

- The chore runs `RUSTC_BOOTSTRAP=1 cargo -Zgc clean gc --max-download-age=2days`. In a dry run, it adds `--dry-run`.
  `cargo clean gc` is an unstable command, and `RUSTC_BOOTSTRAP=1` lets a stable cargo run it.
  cargo owns its cache and its database. It decides what it deletes.
- The cargo home is `$CARGO_HOME`, else `~/.cargo`. An empty `CARGO_HOME` counts as not set. A path that is not absolute is an error. The chore follows a symlink at the cargo home.
- When the cargo home does not exist, the chore does nothing and logs `not present: <path>`. cargo would create the home.
- In a dry run, cargo creates its database `.global-cache` and its lock files `.package-cache` and `.package-cache-mutate` when they are missing.
  So a dry run does nothing when one of them is missing, and logs `not present: <path>`. A real run makes them, and the next dry run works.
  A real run does not need them. cargo makes them itself.
- The chore runs the `cargo` on `PATH`. The scheduler `PATH` can hold only the rustup proxy `~/.cargo/bin/cargo`.
  The proxy reads `~/.rustup` and needs a default toolchain. Set `executable` to the cargo binary of a toolchain to avoid this.
- cargo waits for its package-cache lock while a build holds it. The chore takes no lock, and the time limit of the runner bounds the wait.
- cargo deletes by itself, so the chore cannot keep a single unit that a process uses.
  When the in-use check cannot finish, the chore does not run cargo.

### brew

- Homebrew does not run on Windows, so do not install this chore there.
- Each entry of `<brew --cache>/downloads` is one unit. The chore asks brew for the cache path with `brew --cache`.
  brew reads `HOMEBREW_CACHE` itself, so put that variable into the scheduler file when you set it.
- The chore never runs `brew cleanup`. That command also removes old versions of installed software.
- Homebrew does not record the use of a download. So a download goes 14 days after it was made.
  Homebrew downloads with `curl --remote-time`, so the mtime of a file can be the time of the server.
  The chore uses the newer of the mtime and the ctime, as Homebrew does.
- The chore never touches anything outside `<brew --cache>/downloads`.
- The chore follows a symlink at the cache. It skips a symlink at `downloads`, and logs a warning. A symlink inside `downloads` is a unit. The chore removes it and does not follow it.

### rustup

- The chore removes an idle directory from `<root>/toolchains`. A toolchain goes after 2 days without use.
  First it moves the hash file, which has the same name in `update-hashes`, to a trash directory, and then the toolchain. rustup installs the toolchain again when you need it.
  When the toolchain cannot move, for example because a program on Windows has a file in it open, the hash file goes back.
  When the hash file cannot go back, the chore logs that. The toolchain still works, but each `rustup update` reads the manifest of its channel again until the channel changes.
- A toolchain without a hash file is no error. A hash file that is not a regular file is an error, and the chore keeps the toolchain.
- The chore removes a toolchain only when rustup installed it. Three things show this:
  - The name is a dist name: `<channel>[-YYYY-MM-DD]-<target>`.
    The channel is `stable`, `beta`, `nightly`, or a version `X.Y[.Z]` with an optional `-beta[.N]`. The target is not empty.
  - The file `lib/rustlib/multirust-channel-manifest.toml` in the toolchain is a regular file. rustup writes it for each toolchain that it installs.
    A custom or copied toolchain has none. A symlink at this file or at `lib` or `rustlib` does not count.
  - The manifest lists the target of the name as a target of the `rust` package (the table `pkg.rust.target.<target>`).
    A name such as `nightly-my-custom-build` fails here, because no manifest lists `my-custom-build`.
    The chore does not keep a list of targets, so it also removes the toolchain of a target that only a newer rustup knows.
- The chore keeps a toolchain when it cannot read the manifest, when the manifest is not valid TOML, or when it is larger than 8 MiB.
  The chore leaves the access time of the manifest as it was. It cannot do this on macOS and Linux when another user owns the file, and on Windows when you may not change the attributes of the file.
- The chore never removes these entries:
  - the default toolchain;
  - a symlink, such as a toolchain from `rustup toolchain link`. The chore logs one warning for each symlink;
  - an entry that rustup did not install. A custom toolchain, such as the `esp` of espup, cannot be installed again by rustup.
- The chore asks rustup for the default toolchain with `rustup default`, and sets `RUSTUP_HOME` to `root` for it.
  The chore runs `rustup` only when `toolchains` has an entry that it can remove.
  When rustup reports no default toolchain, no toolchain is kept for that reason.
  When `rustup default` fails in another way, or names a toolchain without a directory, the chore deletes nothing and reports an error.
- When no trash directory is on the file system of the toolchain, the chore keeps the toolchain and its hash file. After a failed delete in place, rustup would list the renamed directory as a toolchain.
- The chore follows a symlink at `root`. It skips a symlink at `toolchains` or `update-hashes`, and logs a warning.
  With a symlinked `update-hashes`, it keeps every toolchain.
- The scheduler does not read the shell profile. Set `root` when only the profile sets `RUSTUP_HOME`.

### bazelisk

- Each entry two levels below `<root>/downloads` is one unit. These are `sha256/<digest>`, `metadata/<fork>` and `_tmp/<name>`.
  A unit goes after 2 days without use. Bazelisk downloads a missing Bazel binary again.
- The chore finds the root as Bazelisk 1.29.0 does.
  It reads `BAZELISK_HOME_DARWIN` on macOS, `BAZELISK_HOME_LINUX` on Linux or `BAZELISK_HOME_WINDOWS` on Windows, then `BAZELISK_HOME`.
  An empty variable counts as not set. The chore expands a leading `~` and the `$VAR` and `${VAR}` references.
  An unset variable gives an empty text, as in Bazelisk. On Windows, the leading `~` is `HOME` when that variable is set, else `%USERPROFILE%`.
  Without a variable, the root is `bazelisk` in the Go user cache directory: `~/Library/Caches` on macOS, `%LOCALAPPDATA%` on Windows, and on Linux `$XDG_CACHE_HOME`, else `~/.cache`.
  A relative `XDG_CACHE_HOME` on Linux and an empty `LOCALAPPDATA` on Windows are errors, as they are for Bazelisk.
  A relative `LOCALAPPDATA` is an error too: Bazelisk takes it from its working directory, which the chore cannot know.
- Bazelisk looks up each variable in the environment first, then in the `.bazeliskrc` of the workspace, then in `~/.bazeliskrc`.
  The chore reads `~/.bazeliskrc` and parses it as Bazelisk does: it skips a line that starts with `#`, and splits the other lines at the first `=`.
  It removes the spaces around the key and the value. A later line wins, and an empty value counts as not set.
  The environment wins for the same variable. A variable of the file for your OS wins over `BAZELISK_HOME` of the environment.
  The chore logs a warning and uses the default when it cannot read the file, or when the file is larger than 1 MiB.
- The chore does not read the `.bazeliskrc` of a workspace. It cannot find it without a scan. Set `root` when a workspace `.bazeliskrc` sets `BAZELISK_HOME`.
- The chore follows a symlink at the root. It skips a symlink at `downloads` or at a directory of level one, and logs a warning. A symlink two levels deep is a unit. The chore removes it and does not follow it.

### diffoci

- All entries of the root are one unit. The root is a containerd content store with a metadata database: `blobs`, `labels`, `ingest` and `diffoci.db`.
  The database names the blobs, so no entry is safe alone. The entries go together after 2 days without use of any entry. The root directory stays.
  An empty root has no unit.
- The chore finds the root as diffoci 0.1.8 does: `$DIFFOCI_LOCAL_CACHE`, else `diffoci` in the Go user cache directory for a user, and `/var/cache/diffoci` for root.
  diffoci takes `DIFFOCI_LOCAL_CACHE` as it is. An empty or relative value is an error.
  On Linux, a relative `XDG_CACHE_HOME` makes the user cache directory fail. diffoci then uses `/var/cache/diffoci`, and so does the chore.
  On Windows, the root is `%LOCALAPPDATA%\diffoci`, and an empty or relative `LOCALAPPDATA` is an error.
- The chore follows a symlink at the root. The entries of the directory that the symlink names are the unit. The symlink and the directory stay, so diffoci can make its files again.
- When the chore cannot read an entry of the root, it reports an error and logs a warning. It deletes nothing that night, because a store without one entry is not whole.

### cargo-xwin

- Each entry of the root is one unit: `xwin` (with its `DONE` marker), `windows-msvc-sysroot`, `cmake` and the symlinks `clang-cl`, `lld-link`, `llvm-lib` and `llvm-dlltool`.
  A unit goes after 2 days without use. cargo-xwin downloads a missing `xwin` or sysroot again, and makes the symlinks again at each run.
- The chore finds the root as cargo-xwin 0.23.1 does: `$XWIN_CACHE_DIR`, else `cargo-xwin` in the user cache directory.
  The user cache directory is `~/Library/Caches` on macOS. On Linux it is an absolute `$XDG_CACHE_HOME`, else `~/.cache`.
  On Windows it is the local application data folder that Windows names. cargo-xwin and the chore do not read the variable `LOCALAPPDATA`.
  An empty or relative `XWIN_CACHE_DIR` is an error.
- The chore removes a tool symlink as a link. It does not follow the link, so the tool binary stays.
- The chore follows a symlink at the root, as cargo-xwin does.

### vscode-cpptools

- Each entry of the root is one unit, except `ipch`. These are the per-hash directories with the browse database (`.browse.VC.db`).
  Each entry of `ipch` is also one unit. These are the `ipch/<hash>` directories with the precompiled headers.
  `ipch` is no unit, so a workspace in use does not keep the precompiled headers of other workspaces.
  A unit goes after 2 days without use. The extension builds the data again when it needs it.
- The chore finds the root as the extension 1.36.0 does: `vscode-cpptools` in `~/Library/Caches` on macOS.
  On Linux it is `$XDG_CACHE_HOME/vscode-cpptools`, else `~/.cache/vscode-cpptools`. A relative `XDG_CACHE_HOME` is an error.
  On Windows it is `%LOCALAPPDATA%\Microsoft\vscode-cpptools`. An empty or relative `LOCALAPPDATA` is an error.
- The extension has no environment variable for the path. The VS Code setting `C_Cpp.intelliSenseCachePath` sets it, and the chore does not read VS Code settings.
  Set `root` to the same path when you use that setting.
- The chore follows a symlink at the root. It skips a symlink at `ipch`, and logs a warning. A symlink in `ipch` is a unit. The chore removes it and does not follow it.

## License

The runner, in the directory `runner`, is licensed under the GNU General Public License, version 3 only (`runner/LICENSE`).
Everything else, including the chores and the library that they use, is licensed under the Apache License 2.0 (`LICENSE`).
