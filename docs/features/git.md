# The feature git

The system configuration of git, which the host gives.

Only `trust.yaml` can enable this feature, because the global scope can
hold values that the host gives only to some workspaces, such as the name
of an author. This feature cannot be the `app` of a flavor.

## What the container gets

`/etc/gitconfig` with the values of the setting `system`. The file
replaces the `/etc/gitconfig` of the image of the workspace, so a git
that reads its system configuration from another path does not read it.

git reads `~/.gitconfig` after `/etc/gitconfig`, so a value that a program
in the box sets with `git config --global` takes precedence.
`~/.gitconfig` is not a volume, so the value is lost when the container is
created again.

## Settings

The feature accepts settings only in the global scope. A workspace with
`git` does not start without them.

| Setting | Use |
|---|---|
| `system` | Required. The values of `/etc/gitconfig`, by the names of the settings, such as `user.name`. |

A name has the form `section.variable` or `section.subsection.variable`.
The section ends at the first `.`, and the variable starts after the last
`.`, so the subsection can have `.`, as in
`url.https://gitlab.example.com/.insteadOf`. A value must be a string, a
boolean or an integer.
