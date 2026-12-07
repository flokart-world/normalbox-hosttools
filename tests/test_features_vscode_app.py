import enum
import os
import re
import subprocess
import unittest
import uuid

from normalbox import HOSTTOOLS_ROOT
from normalbox.builtin_registry import BUILTIN_REGISTRY
from tests.dev_user_image_fixtures import build_dev_user_image, dev_user_dockerfile
from tests.docker_build_fixtures import RELEASE
from tests.docker_run_fixtures import STARTUP_MARGIN_IN_SEC, run_container

APP_SCRIPT_SOURCE = HOSTTOOLS_ROOT / "image" / "features" / "vscode" / "app.sh"
(APP_SCRIPT,) = BUILTIN_REGISTRY.find_app("vscode").command()
# The layer of vscode creates the directory of the server in the image of a
# box. The script needs the directory for the record of the extensions.
IMAGE_DOCKERFILE = dev_user_dockerfile(
    "RUN install -d -o dev -g dev /home/dev/.vscode-server", "USER dev"
)
# The stub of `code` waits at most this long for each of its 2 events, the first
# request and the install of the last extension.
STUB_WAIT_IN_SEC = 60
RUN_TIMEOUT_IN_SEC = 2 * STUB_WAIT_IN_SEC + STARTUP_MARGIN_IN_SEC
# Replaces `code serve-web`. The stub has the following modes:
# - By default, it makes a server CLI after the first request. Then it runs
#   until the CLI has installed the last extension of NORMALBOX_VSCODE_EXTENSIONS,
#   and exits with 0. The CLI records its arguments, and fails for
#   bad.extension. Its list of the installed extensions has the following
#   ids, and an uninstalled id leaves the list. Like the real CLI, it ignores
#   the case of an id.
#   - normalbox.harness, the harness.
#   - normalbox.status, a dropped extension of normalbox.
#   - normalbox.configured, which the configuration names in another case.
#   - Other.Extension, of another publisher, which the configuration does
#     not name.
#   - Removed.Extension, which a test can put in the record.
# - STUB_FAIL_HARNESS makes the CLI fail for the harness.
# - STUB_FAIL_LIST makes the CLI fail to list the installed extensions.
# - STUB_FAIL_UNINSTALL makes the CLI fail to uninstall an extension.
# - STUB_NO_SERVER makes no CLI, and makes the stub run until the script
#   reports a problem.
# - STUB_CODE_STATUS makes the stub exit at once with that status.
STUB_CODE = """\
#!/bin/sh
if [ -n "${STUB_CODE_STATUS:-}" ]; then
    exit "$STUB_CODE_STATUS"
fi
if [ -n "${STUB_NO_SERVER:-}" ]; then
    for _ in $(seq @STUB_WAIT_IN_SEC@); do
        [ -s "$NORMALBOX_STATUS_DIR/problems" ] && exit 0
        sleep 1
    done
    exit 9
fi
# serve-web downloads the server on the first request.
for _ in $(seq @STUB_WAIT_IN_SEC@); do
    [ -e /tmp/curl-config ] && break
    sleep 1
done
cli="$HOME/.vscode/cli/serve-web/$NORMALBOX_VSCODE_COMMIT/bin/code-server"
mkdir -p "${cli%/*}"
cat >"$cli" <<'CLI'
#!/bin/sh
echo "$*" >>/tmp/stub-calls
: >>/tmp/stub-uninstalled
case "$1" in
    --list-extensions)
        [ -z "${STUB_FAIL_LIST:-}" ] || exit 1
        printf '%s\\n' normalbox.harness normalbox.status normalbox.configured \\
            Other.Extension Removed.Extension \\
            | grep -vixF -f /tmp/stub-uninstalled
        exit 0 ;;
    --uninstall-extension)
        [ -z "${STUB_FAIL_UNINSTALL:-}" ] || exit 1
        echo "$2" >>/tmp/stub-uninstalled
        exit 0 ;;
esac
case "$2" in
    bad.extension) exit 1 ;;
    *.vsix) [ -z "${STUB_FAIL_HARNESS:-}" ] ;;
esac
CLI
chmod 755 "$cli"
last_extension=${NORMALBOX_VSCODE_EXTENSIONS##* }
for _ in $(seq @STUB_WAIT_IN_SEC@); do
    grep -qxF -e "--install-extension $last_extension" /tmp/stub-calls 2>/dev/null && exit 0
    sleep 1
done
exit 9
""".replace("@STUB_WAIT_IN_SEC@", str(STUB_WAIT_IN_SEC))
# Replaces curl, and records its arguments and its config from stdin.
STUB_CURL = """\
#!/bin/sh
echo "$*" >>/tmp/curl-argv
cat >>/tmp/curl-config
"""
RECORD_NAME = "configured-extensions"
RECORD_PATH = f"/home/dev/.vscode-server/normalbox/{RECORD_NAME}"
RECORD_SENTINEL = "sentinel"
# The record that the configuration of APP_ENV makes. The record keeps the
# ids in lower case.
CONFIGURED_RECORD = "bad.extension\ngood.extension\nnormalbox.configured\n"
PROBLEMS_PATH = "/tmp/normalbox/problems"
APP_ENV = {
    # The layer of vscode sets these variables in the image of a box.
    "NORMALBOX_VSCODE_COMMIT": RELEASE.commit,
    "NORMALBOX_VSCODE_HARNESS_ID": "normalbox.harness",
    # The entrypoint of the host tools sets the variable.
    "NORMALBOX_STATUS_DIR": "/tmp/normalbox",
    "NORMALBOX_WORKSPACE": "/home/dev/ws",
    "NORMALBOX_APP_PORT": "8000",
    "NORMALBOX_VSCODE_EXTENSIONS": "bad.extension good.extension NormalBox.Configured@1.0.0",
}


class BrokenRecord(enum.Enum):
    # The record is a directory with the file RECORD_SENTINEL, so cat cannot
    # read it.
    UNREADABLE = enum.auto()
    # The directory of the record is a file, so the record can be neither
    # read nor written.
    UNWRITABLE = enum.auto()


def uninstall_calls(read):
    """Returns the calls of the stub CLI that uninstalled an extension."""
    return [call for call in read("/tmp/stub-calls").splitlines() if "--uninstall" in call]


@unittest.skipUnless(
    os.environ.get("NORMALBOX_DOCKER_TESTS") == "1",
    "set NORMALBOX_DOCKER_TESTS=1 to build images with Docker and the network",
)
class VscodeAppScriptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image_name = f"normalbox-test-{uuid.uuid4().hex[:12]}"
        cls.addClassCleanup(
            subprocess.run, ["docker", "rmi", "-f", cls.image_name], capture_output=True
        )
        build_dev_user_image(cls.image_name, dockerfile=IMAGE_DOCKERFILE)

    def run_script(self, *, env=APP_ENV, record=None, server_download_timeout_in_sec=None):
        """Runs the script of the app with the stub of `code`.

        When `record` is a string, the record of the configured extensions
        holds it. A BrokenRecord makes a record that the script cannot use.
        When `server_download_timeout_in_sec` is given, the script runs as a
        copy that has only that value changed.
        """
        original_script = APP_SCRIPT_SOURCE.read_text()
        script = original_script
        if server_download_timeout_in_sec is not None:
            setting = "server_download_timeout_in_sec="
            self.assertEqual(original_script.count(f"\n{setting}"), 1)
            script = re.sub(
                rf"^{setting}\d+$",
                f"{setting}{server_download_timeout_in_sec}",
                original_script,
                flags=re.MULTILINE,
            )
        files = {
            "/usr/local/bin": {"code": STUB_CODE, "curl": STUB_CURL},
            "/usr/local/lib": {os.path.relpath(APP_SCRIPT, "/usr/local/lib"): script},
            "/run": {"normalbox/token": "token\n"},
        }
        if record is BrokenRecord.UNWRITABLE:
            files["/home/dev/.vscode-server"] = {"normalbox": ""}
        elif record is BrokenRecord.UNREADABLE:
            files["/home/dev/.vscode-server"] = {f"normalbox/{RECORD_NAME}/{RECORD_SENTINEL}": ""}
        elif record is not None:
            files["/home/dev/.vscode-server"] = {f"normalbox/{RECORD_NAME}": record}
        return run_container(
            test=self,
            image_name=self.image_name,
            env=env,
            # The entrypoint of the host tools creates the status directory.
            command=["bash", "-c", 'mkdir -p "$NORMALBOX_STATUS_DIR" && exec "$0"', APP_SCRIPT],
            files=files,
            timeout_in_seconds=RUN_TIMEOUT_IN_SEC,
        )

    def run_to_success(self, *, env=APP_ENV, record=None):
        run = self.run_script(env=env, record=record)
        self.assertEqual(run.result.returncode, 0, run.result.stderr)
        return run

    def test_keeps_vscode_after_an_extension_that_cannot_be_installed(self):
        result, read = self.run_to_success()
        problem = "cannot install bad.extension"
        self.assertEqual(read(PROBLEMS_PATH).splitlines(), [problem])
        self.assertIn(f"normalbox: {problem}", result.stderr)
        self.assertIn(f"normalbox: {problem}", read("/tmp/normalbox/start.log"))

    def test_installs_the_harness_first_and_removes_dropped_extensions(self):
        _, read = self.run_to_success()
        self.assertEqual(
            read("/tmp/stub-calls").splitlines(),
            [
                "--install-extension /usr/local/lib/normalbox/vscode/harness.vsix",
                "--list-extensions",
                "--uninstall-extension normalbox.status",
                "--list-extensions",
                "--install-extension bad.extension",
                "--install-extension good.extension",
                "--install-extension NormalBox.Configured@1.0.0",
            ],
        )

    def test_records_the_configured_extensions(self):
        _, read = self.run_to_success()
        self.assertEqual(read(RECORD_PATH), CONFIGURED_RECORD)

    def test_removes_extensions_that_the_configuration_no_longer_names(self):
        _, read = self.run_to_success(
            record="removed.extension\ngood.extension\nnormalbox.status\n"
        )
        self.assertEqual(
            uninstall_calls(read),
            [
                "--uninstall-extension normalbox.status",
                "--uninstall-extension removed.extension",
            ],
        )
        self.assertEqual(read(RECORD_PATH), CONFIGURED_RECORD)

    def test_keeps_a_harness_whose_id_has_another_case(self):
        _, read = self.run_to_success(
            env={**APP_ENV, "NORMALBOX_VSCODE_HARNESS_ID": "NormalBox.Harness"}
        )
        self.assertEqual(uninstall_calls(read), ["--uninstall-extension normalbox.status"])

    def test_keeps_a_record_that_cannot_be_read(self):
        _, read = self.run_to_success(record=BrokenRecord.UNREADABLE)
        self.assertIn(
            f"cannot read {RECORD_PATH}, so the extensions that the record lists were not removed",
            read(PROBLEMS_PATH).splitlines(),
        )
        self.assertEqual(uninstall_calls(read), ["--uninstall-extension normalbox.status"])
        self.assertEqual(read(f"{RECORD_PATH}/{RECORD_SENTINEL}"), "")
        for new_record in (f"{RECORD_PATH}.new", f"{RECORD_PATH}/{RECORD_NAME}.new"):
            with self.assertRaises(subprocess.CalledProcessError):
                read(new_record)

    def test_reports_a_record_that_cannot_be_written(self):
        _, read = self.run_to_success(record=BrokenRecord.UNWRITABLE)
        self.assertIn(
            f"cannot write {RECORD_PATH}, so an extension that is later removed from"
            " the configuration can remain installed",
            read(PROBLEMS_PATH).splitlines(),
        )
        self.assertIn("--install-extension good.extension", read("/tmp/stub-calls").splitlines())

    def test_gives_the_token_to_curl_only_through_stdin(self):
        _, read = self.run_to_success()
        self.assertNotIn("token", read("/tmp/curl-argv"))
        self.assertIn('url = "http://127.0.0.1:8000/?tkn=token"', read("/tmp/curl-config"))

    def test_reports_a_list_that_cannot_be_read(self):
        _, read = self.run_to_success(
            env={**APP_ENV, "STUB_FAIL_LIST": "1"}, record="removed.extension\ngood.extension\n"
        )
        problems = read(PROBLEMS_PATH).splitlines()
        self.assertIn(
            "cannot list the installed extensions, so no dropped extension was removed", problems
        )
        self.assertIn(
            "cannot list the installed extensions, so the record keeps every recorded extension",
            problems,
        )
        self.assertIn("--install-extension good.extension", read("/tmp/stub-calls").splitlines())
        self.assertEqual(read(RECORD_PATH), CONFIGURED_RECORD + "removed.extension\n")

    def test_reports_an_extension_that_cannot_be_uninstalled(self):
        _, read = self.run_to_success(
            env={**APP_ENV, "STUB_FAIL_UNINSTALL": "1"}, record="removed.extension\n"
        )
        problems = read(PROBLEMS_PATH).splitlines()
        self.assertIn("cannot uninstall normalbox.status", problems)
        self.assertIn("cannot uninstall removed.extension", problems)
        self.assertIn("--install-extension good.extension", read("/tmp/stub-calls").splitlines())
        self.assertEqual(read(RECORD_PATH), CONFIGURED_RECORD + "removed.extension\n")

    def test_reports_a_harness_that_cannot_be_installed(self):
        _, read = self.run_to_success(env={**APP_ENV, "STUB_FAIL_HARNESS": "1"})
        self.assertEqual(
            read(PROBLEMS_PATH).splitlines()[0], "cannot install the harness of normalbox"
        )

    def test_reports_a_server_that_is_not_downloaded(self):
        result, read = self.run_script(
            env={**APP_ENV, "STUB_NO_SERVER": "1"}, server_download_timeout_in_sec=2
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            read(PROBLEMS_PATH).splitlines(),
            ["the server of VS Code was not downloaded, so no extension was installed"],
        )

    def test_exits_when_vscode_exits_before_the_download(self):
        for code_status, expected_script_status in ((3, 3), (0, 1)):
            with self.subTest(code_status=code_status):
                result, _ = self.run_script(env={**APP_ENV, "STUB_CODE_STATUS": str(code_status)})
                self.assertEqual(result.returncode, expected_script_status)
                self.assertIn("VS Code exited before its server was downloaded", result.stderr)


if __name__ == "__main__":
    unittest.main()
