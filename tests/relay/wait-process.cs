// Waits until the process of the first argument, a process id, ends. The
// second argument is the timeout in milliseconds. Exits with 0 when the
// process has ended, and with StillRunningStatus otherwise.
using System;
using System.Diagnostics;

static class WaitProcess
{
    const int StillRunningStatus = 1;

    static int Main(string[] args)
    {
        Process process;
        try
        {
            process = Process.GetProcessById(int.Parse(args[0]));
        }
        catch (ArgumentException)
        {
            // GetProcessById raises the exception when no process has the id.
            return 0;
        }
        return process.WaitForExit(int.Parse(args[1])) ? 0 : StillRunningStatus;
    }
}
