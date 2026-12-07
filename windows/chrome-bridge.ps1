# Compiles chrome-bridge.cs and runs its bridge with the standard input and
# output of this script. The script exits with the status of Chrome, or
# with $BridgeFailureStatus when the bridge fails.
#
# The caller defines these variables before this script, each as Base64:
# - $ChromePathBase64: the path of chrome.exe in UTF-8.
# - $ChromeArgumentsBase64: a Windows command line without the program, in
#   UTF-8.
# - $BridgeSourceGzipBase64: chrome-bridge.cs in UTF-8, compressed with gzip.
#
# chrome.exe takes the DevTools pipe as handles of Windows, and a pipe of WSL
# has no such handle, so the bridge creates the pipes in Windows.

$ErrorActionPreference = 'Stop'
$BridgeFailureStatus = 1
# Add-Type reports progress. In a probe with PowerShell 5.1, the progress
# reached the standard error, which was a pipe, as CLIXML.
$ProgressPreference = 'SilentlyContinue'

function ConvertFrom-Utf8Base64([string]$Text) {
    [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($Text))
}

function ConvertFrom-GzipBase64([string]$Text) {
    $compressed = New-Object System.IO.MemoryStream(, [System.Convert]::FromBase64String($Text))
    $gzip = New-Object System.IO.Compression.GZipStream(
        $compressed, [System.IO.Compression.CompressionMode]::Decompress)
    (New-Object System.IO.StreamReader($gzip, [System.Text.Encoding]::UTF8)).ReadToEnd()
}

try {
    # The pipes are in System.Core. The reference names the file of the
    # assembly, so that the compile does not depend on the default
    # references of Add-Type.
    Add-Type -AssemblyName System.Core
    Add-Type -TypeDefinition (ConvertFrom-GzipBase64 $BridgeSourceGzipBase64) -ReferencedAssemblies (
        [System.IO.Pipes.AnonymousPipeServerStream].Assembly.Location)
    $chromeCommand = New-Object Normalbox.ChromeCommand
    $chromeCommand.ExecutablePath = ConvertFrom-Utf8Base64 $ChromePathBase64
    $chromeCommand.Arguments = ConvertFrom-Utf8Base64 $ChromeArgumentsBase64
    exit ([Normalbox.ChromeBridge]::Run($chromeCommand))
} catch {
    # The message goes to the standard error as UTF-8 bytes. In a probe with
    # PowerShell 5.1, text on the standard error came as CLIXML in the code
    # page of the console.
    $message = [System.Text.Encoding]::UTF8.GetBytes($_.Exception.Message + "`n")
    $errorOutput = [Console]::OpenStandardError()
    $errorOutput.Write($message, 0, $message.Length)
    $errorOutput.Flush()
    exit $BridgeFailureStatus
}
