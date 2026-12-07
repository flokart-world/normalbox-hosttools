// Replaces chrome.exe in the tests of chrome-bridge.cs. The fake reads
// the NUL-ended messages of the pipe of --remote-debugging-io-pipes, and
// answers each with a report of the start of the fake. After the message
// "exit", the fake exits with ExitStatus. After the command Browser.close,
// the fake exits with CloseStatus. After the message "hold", the fake
// ignores Browser.close and the end of the pipe. After the message "stall",
// the fake reads nothing more. After the message "spawn", the fake starts a
// child process that does nothing, and the report has its id. A fake that
// holds or stalls, and a child, wait for HoldTimeoutInMs and exit with
// HoldEndStatus, so that a failed test leaves no process.
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Microsoft.Win32.SafeHandles;

static class FakeChrome
{
    const int ExitStatus = 42;
    const string ChildArgument = "--child";
    // Longer than the timeout of a test in test_chrome_bridge_on_windows.py.
    const int HoldTimeoutInMs = 300000;
    const int HoldEndStatus = 44;
    // MAX_PATH of the Windows SDK, enough for the directory of the tests.
    const int MaxPathLength = 260;
    const int CloseStatus = 43;
    // The pipe ended before the message "exit".
    const int EarlyEndStatus = 1;
    // The values of the Windows SDK, under their names in the SDK.
    const uint FILE_TYPE_PIPE = 3;
    const int STD_OUTPUT_HANDLE = -11;
    // On Windows, the value of each handle of a process is a multiple of 4,
    // and a new process has far fewer handles than this.
    const int LastProbedHandle = 16384;

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetHandleInformation(IntPtr handle, out uint flags);

    [DllImport("kernel32.dll")]
    static extern uint GetFileType(IntPtr handle);

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct StartupInfo
    {
        public int cb;
        public string lpReserved;
        public string lpDesktop;
        public string lpTitle;
        public int dwX, dwY, dwXSize, dwYSize, dwXCountChars, dwYCountChars, dwFillAttribute;
        public int dwFlags;
        public short wShowWindow, cbReserved2;
        public IntPtr lpReserved2, hStdInput, hStdOutput, hStdError;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct ProcessInformation
    {
        public IntPtr hProcess, hThread;
        public int dwProcessId, dwThreadId;
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool CreateProcessW(
        string applicationName, StringBuilder commandLine, IntPtr processAttributes,
        IntPtr threadAttributes, bool inheritHandles, uint creationFlags,
        IntPtr environment, string currentDirectory, ref StartupInfo startupInfo,
        out ProcessInformation processInformation);

    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr handle);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    static extern int GetModuleFileNameW(IntPtr module, StringBuilder fileName, int size);

    [DllImport("kernel32.dll")]
    static extern IntPtr GetStdHandle(int which);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    static extern IntPtr GetCommandLineW();

    [DllImport("shell32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CommandLineToArgvW(IntPtr commandLine, out int count);

    [DllImport("kernel32.dll")]
    static extern IntPtr LocalFree(IntPtr memory);

    // Returns the arguments after the program, as Chrome reads them with
    // CommandLineToArgvW, and not as the runtime of .NET reads them.
    static string[] ReadArgumentsAsChrome()
    {
        int count;
        IntPtr argv = CommandLineToArgvW(GetCommandLineW(), out count);
        if (argv == IntPtr.Zero)
        {
            throw new InvalidOperationException(
                "CommandLineToArgvW failed with the Windows error " + Marshal.GetLastWin32Error());
        }
        try
        {
            var args = new string[count - 1];
            for (int index = 1; index < count; index++)
            {
                args[index - 1] = Marshal.PtrToStringUni(
                    Marshal.ReadIntPtr(argv, index * IntPtr.Size));
            }
            return args;
        }
        finally
        {
            LocalFree(argv);
        }
    }

    // Counts the pipes of this process other than `ends`. A pipe that the
    // bridge did not put in the handle list is counted here.
    static int CountOtherPipes(long[] ends)
    {
        int count = 0;
        for (long value = 4; value <= LastProbedHandle; value += 4)
        {
            if (Array.IndexOf(ends, value) >= 0)
            {
                continue;
            }
            uint flags;
            var handle = (IntPtr)value;
            if (GetHandleInformation(handle, out flags) && GetFileType(handle) == FILE_TYPE_PIPE)
            {
                count++;
            }
        }
        return count;
    }

    // Starts a copy of the fake with ChildArgument, and returns its process
    // id.
    static int StartChild()
    {
        var path = new StringBuilder(MaxPathLength);
        GetModuleFileNameW(IntPtr.Zero, path, path.Capacity);
        var startupInfo = new StartupInfo();
        startupInfo.cb = Marshal.SizeOf(typeof(StartupInfo));
        ProcessInformation process;
        // CreateProcessW is called directly, because Process.Start of Wine
        // Mono 9.4.0 did not find the fake in its directory, whose name has
        // single quotes.
        if (!CreateProcessW(
            path.ToString(), new StringBuilder("\"" + path + "\" " + ChildArgument),
            IntPtr.Zero, IntPtr.Zero,
            // The child inherits no handle, so that the bridge sees the end of
            // the pipe when the fake exits.
            false,
            0, IntPtr.Zero, null, ref startupInfo, out process))
        {
            throw new InvalidOperationException(
                "CreateProcessW failed with the Windows error " + Marshal.GetLastWin32Error());
        }
        CloseHandle(process.hThread);
        CloseHandle(process.hProcess);
        return process.dwProcessId;
    }

    static int Main()
    {
        string[] args = ReadArgumentsAsChrome();
        if (args.Length == 1 && args[0] == ChildArgument)
        {
            Thread.Sleep(HoldTimeoutInMs);
            return HoldEndStatus;
        }
        const string PipeSwitchPrefix = "--remote-debugging-io-pipes=";
        string pipeSwitch = null;
        foreach (var arg in args)
        {
            if (arg.StartsWith(PipeSwitchPrefix))
            {
                pipeSwitch = arg.Substring(PipeSwitchPrefix.Length);
            }
        }
        string[] values = pipeSwitch.Split(',');
        var ends = new[] { long.Parse(values[0]), long.Parse(values[1]) };
        string report = string.Join("\n", new[] {
            "args=" + string.Join("|", args),
            "other_pipe_count=" + CountOtherPipes(ends),
            "stdout=" + GetStdHandle(STD_OUTPUT_HANDLE).ToInt64(),
            "cwd=" + Environment.CurrentDirectory,
            "pid=" + System.Diagnostics.Process.GetCurrentProcess().Id,
        });
        var input = new FileStream(new SafeFileHandle((IntPtr)ends[0], true), FileAccess.Read);
        var output = new FileStream(new SafeFileHandle((IntPtr)ends[1], true), FileAccess.Write);
        var message = new MemoryStream();
        bool holds = false;
        while (true)
        {
            int next = input.ReadByte();
            if (next < 0)
            {
                if (holds)
                {
                    Thread.Sleep(HoldTimeoutInMs);
                    return HoldEndStatus;
                }
                return EarlyEndStatus;
            }
            if (next != 0)
            {
                message.WriteByte((byte)next);
                continue;
            }
            string text = Encoding.UTF8.GetString(message.ToArray());
            message.SetLength(0);
            string spawned = "";
            if (text == "spawn")
            {
                spawned = "child_pid=" + StartChild() + "\n";
            }
            byte[] answer = Encoding.UTF8.GetBytes(
                "got=" + text + "\n" + spawned + report + "\0");
            output.Write(answer, 0, answer.Length);
            output.Flush();
            if (text == "exit")
            {
                return ExitStatus;
            }
            if (text == "hold")
            {
                holds = true;
            }
            if (text == "stall")
            {
                Thread.Sleep(HoldTimeoutInMs);
                return HoldEndStatus;
            }
            if (text.StartsWith("{") && text.Contains("\"method\":\"Browser.close\"")
                && !holds)
            {
                return CloseStatus;
            }
        }
    }
}
