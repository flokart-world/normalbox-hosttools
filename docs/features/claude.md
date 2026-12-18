# The feature claude

Claude Code.

`trust.yaml` and `config.yaml` can enable this feature. This feature
cannot be the `app` of a flavor.

## What the container gets

- Claude Code, which the image installs as the Unix user of the container.
- The volume `~/.claude`. `CLAUDE_CONFIG_DIR` is set to this directory.
- When the global scope has the setting `config_dir`, the following file
  and directory of that directory on the host:
  - `CLAUDE.md`, which is mounted read-only.
  - The directory for the workspace in `projects/`, which holds the
    transcripts of Claude Code in the workspace. The directories for the
    other workspaces are not mounted.

The installer of Claude Code puts `claude` in `~/.local/bin`. The
Dockerfile of the workspace must include that directory in `PATH`.

Claude Code updates itself, but the update is lost when the container is
created again. A `start` without `--rebuild` reuses the layer of Claude
Code from the cache of the build, and a `start` with `--rebuild` installs
the newest release.

## Settings

The global scope accepts this setting:

| Setting | Use |
|---|---|
| `config_dir` | Optional. A directory on the host whose `CLAUDE.md` and `projects/` the container shares. Without it, the tools warn that the container does not share them. The `path` of no workspace may overlap this directory or its `CLAUDE.md`. The directory of a workspace in its `projects/` must meet the conditions of ["Paths that the box can write"](../trust.md#paths-that-the-box-can-write). |

The flavor scope accepts these settings:

| Setting | Use |
|---|---|
| `global` | The settings in `.claude.json` of `~/.claude`, which are the global config settings of Claude Code. |
| `user` | The settings in `settings.json` of `~/.claude`, which are the user settings of Claude Code. |

The image holds each file, and Docker copies it only into a new volume.
So a change of `global` or `user` does not reach an existing volume, and
the file in the volume must be changed in the container instead. The
tools do not write the files at each start of the container, because
such a write would overwrite a value that was changed in the volume.

The keys of the settings in `global` and in `user` are defined by Claude
Code. The tools check only that each value can be written as JSON, so a
misspelled key is not reported.

The tools set the following defaults in `global`. A value in `global`
replaces the default of the same key. `user` has no defaults.

| Default | Reason |
|---|---|
| `copyOnSelect: false` | Claude Code 2.1.337 copies when the button of the mouse is released. Chromium refuses the copy when the button was pressed more than 5 seconds before (`kActivationLifespan` in `user_activation_state.h`). `Ctrl+C` copies instead. |
| `installMethod: native` | Without it, `claude doctor` of Claude Code 2.1.337 warns "Running native installation but config install method is 'not set'" in a new volume. |
