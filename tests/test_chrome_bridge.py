import tempfile
import unittest
from pathlib import Path

from normalbox import browser, chrome_bridge
from normalbox.app_endpoint import AppEndpoint
from normalbox.errors import CommandError
from normalbox.workspace import Workspace
from tests.grant_fixtures import make_grant

# MAX_PATH of the Windows SDK, as a long path of a test. A path of Windows can
# be longer.
LONG_PATH_LENGTH = 260
LONG_PATH = "C:\\" + "p" * (LONG_PATH_LENGTH - len("C:\\"))
# A port with the most digits, so that the command line is the longest.
FIVE_DIGIT_PORT = 65535
# The longest name of a workspace, which has 63 characters.
LONG_HOST = "w" * 63 + ".localhost"


class _CommandRecorder:
    command: list[str] = []

    @classmethod
    def start(cls, command: list[str]) -> None:
        cls.command = command


class CommandLengthTest(unittest.TestCase):
    def test_the_command_of_the_window_of_the_app_fits_the_limit(self):
        """Checks the command of the window of the app with long paths.

        build_powershell_command raises CommandError over the limit, so the
        test fails when the bridge grows too large for this command.
        """
        with tempfile.TemporaryDirectory() as base:
            launcher = browser.ChromeLauncher(
                ws=Workspace(make_grant(name="ws", path=Path(base).resolve())),
                endpoint=AppEndpoint(app_host=LONG_HOST, gateway_port=FIVE_DIGIT_PORT),
                executable=LONG_PATH,
                user_data_dir=LONG_PATH,
                cwd=None,
                to_file_url=Path.as_uri,
                chrome_class=_CommandRecorder,
            )
            launcher.start_with_pipe(browser._build_app_switch(launcher.endpoint.app_url))
        chrome_path, *chrome_arguments = _CommandRecorder.command
        chrome_bridge.build_powershell_command(
            powershell=LONG_PATH,
            script=chrome_bridge.compose_script(
                chrome_path=chrome_path, arguments=chrome_arguments
            ),
        )

    def test_a_command_over_the_limit_raises(self):
        # Each character of the script takes more than 1 character of the
        # command line, so the script alone exceeds the limit.
        with self.assertRaisesRegex(CommandError, "Windows accepts fewer than 32767"):
            chrome_bridge.build_powershell_command(
                powershell="powershell.exe", script="x" * chrome_bridge.COMMAND_LINE_LIMIT
            )


if __name__ == "__main__":
    unittest.main()
