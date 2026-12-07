# The feature claude

Claude Code.

`trust.yaml` and `config.yaml` can enable this feature. This feature
cannot be the `app` of a flavor.

## What the container gets

- Claude Code, which the image installs as the Unix user of the container.
- The volume `~/.claude`. `CLAUDE_CONFIG_DIR` names it.
- When `trust.yaml` has `home`, the following files of `home`:
  - `.claude/CLAUDE.md`, which is mounted read-only.
  - The directory of the workspace in `.claude/projects/`, which holds the
    transcripts. Only the directory of this workspace is mounted.

The installer of Claude Code puts `claude` in `~/.local/bin`. The
Dockerfile of the workspace must put that directory in `PATH`.

Claude Code updates itself, but the update is lost when the container is
created again. A `start` without `--rebuild` reuses the layer of Claude
Code from the cache of the build, and `--rebuild` installs the newest
release.

## Settings

The feature accepts settings only in the flavor scope.

| Setting | Use |
|---|---|
| `global` | The settings in `.claude.json` of `~/.claude`. |
| `user` | The settings in `settings.json` of `~/.claude`, which are the user settings of Claude Code. |

The image holds each file, and Docker copies it only into a new volume.
Change the file in an existing volume in the container. The tools do not
write the files at each start of the container, because such a write
would overwrite a value that you changed in the volume.

The names of the settings in `global` and in `user` are defined by Claude
Code. The tools check only that each value can be written as JSON, so a
misspelled name is not reported.

The tools set the following defaults in `global`. A value in `global`
replaces the default of the same name. `user` has no defaults.

| Default | Reason |
|---|---|
| `copyOnSelect: false` | Claude Code 2.1.335 copies when the button of the mouse is released. Chromium refuses the copy when the button was pressed more than 5 seconds before (`kActivationLifespan` in `user_activation_state.h`). Use `Ctrl+C` to copy. |
| `installMethod: native` | Without it, `claude doctor` of Claude Code 2.1.337 warns "Running native installation but config install method is 'not set'" in a new volume. |
