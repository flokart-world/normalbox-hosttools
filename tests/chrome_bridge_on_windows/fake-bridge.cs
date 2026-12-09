namespace Normalbox
{
    public static class ChromeBridge
    {
        // FAKE_BRIDGE_STATUS of test_chrome_bridge_on_windows.py.
        const int FakeBridgeStatus = 7;

        public static int Run(ChromeCommand chromeCommand)
        {
            // A test checks the report of a failure of the bridge with a path
            // that ends with fail.exe.
            if (chromeCommand.ExecutablePath.EndsWith("fail.exe"))
            {
                throw new System.InvalidOperationException(
                    "the fake bridge failed for " + chromeCommand.ExecutablePath);
            }
            // Console.Out of PowerShell 5.1 on Windows writes in the code page
            // of the console, and the test reads the report as UTF-8.
            byte[] report = System.Text.Encoding.UTF8.GetBytes(
                "path=" + chromeCommand.ExecutablePath + "\n" +
                "arguments=" + chromeCommand.Arguments + "\n");
            using (var output = System.Console.OpenStandardOutput())
            {
                output.Write(report, 0, report.Length);
            }
            return FakeBridgeStatus;
        }
    }
}
