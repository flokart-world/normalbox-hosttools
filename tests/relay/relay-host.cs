// Runs Normalbox.ChromeRelay.Run instead of chrome-relay.ps1, because
// PowerShell 5.1 is a part of Windows, and Wine 10.0 with Wine Mono 9.4.0
// does not include it. The arguments are the path of chrome.exe and the
// Windows command line of its arguments. An optional third argument is the
// path of a file. When the file exists, the host ends its own process without
// a cleanup.
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;

static class RelayHost
{
    // The status of a relay that failed before Chrome exited, as in
    // chrome-relay.ps1.
    const int RelayFailureStatus = 1;
    const uint AbortStatus = 3;
    const int AbortPollIntervalInMs = 50;

    [DllImport("kernel32.dll")]
    static extern IntPtr GetCurrentProcess();

    [DllImport("kernel32.dll")]
    static extern bool TerminateProcess(IntPtr process, uint exitCode);

    static int Main(string[] args)
    {
        if (args.Length > 2)
        {
            // TerminateProcess runs no finally block, so the relay cannot
            // close its handles itself.
            new Thread(() =>
            {
                while (!File.Exists(args[2]))
                {
                    Thread.Sleep(AbortPollIntervalInMs);
                }
                TerminateProcess(GetCurrentProcess(), AbortStatus);
            }) { IsBackground = true }.Start();
        }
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
