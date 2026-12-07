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
    # setUp of test_chrome_bridge_on_windows.py copies fake-bridge.cs into the
    # directory where PowerShell starts.
    $fakeBridge = [System.IO.File]::ReadAllText('fake-bridge.cs')
    # The real ChromeBridge gets another name, and the fake ChromeBridge is
    # compiled together with it. A compile error of the real bridge still
    # fails the script, and the script uses the real ChromeCommand.
    Microsoft.PowerShell.Utility\Add-Type -TypeDefinition (
        $TypeDefinition.Replace('public static class ChromeBridge', 'public static class RealChromeBridge') +
        "`n" + $fakeBridge
    ) -ReferencedAssemblies ($references | Select-Object -Unique)
}
