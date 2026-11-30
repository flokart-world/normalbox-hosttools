// Runs Normalbox.ChromeRelay.Run instead of chrome-relay.ps1, because
// PowerShell 5.1 is a part of Windows, and Wine 10.0 with Wine Mono 9.4.0
// does not include it. The arguments are the path of chrome.exe and the
// Windows command line of its arguments.
using System;

static class RelayHost
{
    // The status of a relay that failed before Chrome exited, as in
    // chrome-relay.ps1.
    const int RelayFailureStatus = 1;

    static int Main(string[] args)
    {
        var chromeCommand = new Normalbox.ChromeCommand();
        chromeCommand.ExecutablePath = args[0];
        chromeCommand.Arguments = args[1];
        try
        {
            return Normalbox.ChromeRelay.Run(chromeCommand);
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error.Message);
            return RelayFailureStatus;
        }
    }
}
