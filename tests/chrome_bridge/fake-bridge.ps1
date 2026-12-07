# Replaces Add-Type for chrome-bridge.ps1, so that the script gives the
# command of Chrome to a fake bridge and starts no Chrome.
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
    # chrome-bridge.cs uses.
    if ($PSVersionTable.PSVersion.Major -ge 6) {
        $references += @(
            [object], [Console], [System.Runtime.InteropServices.Marshal],
            [System.Threading.Tasks.Task], [System.Text.StringBuilder], [System.IO.Path],
            [System.IO.Stream]
        ) | ForEach-Object { $_.Assembly.Location }
        $references += Join-Path (
            [System.IO.Path]::GetDirectoryName([object].Assembly.Location)) 'System.Runtime.dll'
    }
    $fakeBridge = @'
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
'@
    # The real ChromeBridge gets another name, and the fake ChromeBridge is
    # compiled together with it. A compile error of the real bridge still
    # fails the script, and the script uses the real ChromeCommand.
    Microsoft.PowerShell.Utility\Add-Type -TypeDefinition (
        $TypeDefinition.Replace('public static class ChromeBridge', 'public static class RealChromeBridge') +
        "`n" + $fakeBridge
    ) -ReferencedAssemblies ($references | Select-Object -Unique)
}
