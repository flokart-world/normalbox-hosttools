# Replaces Add-Type for chrome-relay.ps1, so that the script gives the
# command of Chrome to a fake relay and starts no Chrome.
function Add-Type {
    param([string]$TypeDefinition, [object[]]$ReferencedAssemblies, [string]$AssemblyName)
    if ($AssemblyName) {
        Microsoft.PowerShell.Utility\Add-Type -AssemblyName $AssemblyName
        return
    }
    $references = @($ReferencedAssemblies)
    # PowerShell 5.1 adds the default references to -ReferencedAssemblies,
    # and PowerShell 7 does not ("Add-Type" in the documentation of
    # PowerShell), so PowerShell 7 is given the assemblies of the types that
    # chrome-relay.cs uses.
    if ($PSVersionTable.PSVersion.Major -ge 6) {
        $references += @(
            [object], [Console], [System.Runtime.InteropServices.Marshal],
            [System.Threading.Tasks.Task], [System.Text.StringBuilder], [System.IO.Path],
            [System.IO.Stream]
        ) | ForEach-Object { $_.Assembly.Location }
        $references += Join-Path (
            [System.IO.Path]::GetDirectoryName([object].Assembly.Location)) 'System.Runtime.dll'
    }
    $fakeRelay = @'
namespace Normalbox
{
    public static class ChromeRelay
    {
        // FAKE_RELAY_STATUS of test_relay.py.
        const int FakeRelayStatus = 7;

        public static int Run(ChromeCommand chromeCommand)
        {
            // A test checks the report of a failure of the relay with a path
            // that ends with fail.exe.
            if (chromeCommand.ExecutablePath.EndsWith("fail.exe"))
            {
                throw new System.InvalidOperationException(
                    "the fake relay failed for " + chromeCommand.ExecutablePath);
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
            return FakeRelayStatus;
        }
    }
}
'@
    # The real ChromeRelay gets another name, and the fake ChromeRelay is
    # compiled together with it. A compile error of the real relay still
    # fails the script, and the script uses the real ChromeCommand.
    Microsoft.PowerShell.Utility\Add-Type -TypeDefinition (
        $TypeDefinition.Replace('public static class ChromeRelay', 'public static class RealChromeRelay') +
        "`n" + $fakeRelay
    ) -ReferencedAssemblies ($references | Select-Object -Unique)
}
