# normalbox-hosttools

The host tools of normalbox.

normalbox runs an AI agent and its editor (`code serve-web`) in 1
container. A person uses the editor in a browser window on the host.
The editor therefore reaches the host only through the browser, which
treats the page as untrusted.

normalbox is named after the normal suit of the Universal Century. The
normal suit protects a pilot in vacuum. In the same way, normalbox
protects a person who works in a hostile environment, which is the
container of an AI agent. The agent works in the container as in a
normal development environment. The name does not mean that the
container is not isolated.

## Where to run the tools

The tools decide the settings of the container, such as mounts,
capabilities, the seccomp profile and published ports. An AI that can
change the tools can therefore escape the container. Follow these rules:

- Run the tools only from a clone that no AI can write. Do not run them
  from a clone inside a workspace, such as a submodule. A clone inside a
  workspace is for development only.
- Update the clone on the host only after a person reviews the diff.
- Do not run a file of a workspace on the host. The tools read
  `.normalbox/config.yaml` of a workspace only as data, and they
  validate it.
