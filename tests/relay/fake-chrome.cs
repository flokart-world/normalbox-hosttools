// Replaces chrome.exe in the tests of chrome-relay.cs. The fake reads
// the NUL-ended messages of the pipe of --remote-debugging-io-pipes, and
// answers each with a report of the start of the fake. After the message
// "exit", the fake exits with ExitStatus.
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

static class FakeChrome
{
    const int ExitStatus = 42;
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
    // relay did not put in the handle list is counted here.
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

    static int Main()
    {
        string[] args = ReadArgumentsAsChrome();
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
        });
        var input = new FileStream(new SafeFileHandle((IntPtr)ends[0], true), FileAccess.Read);
        var output = new FileStream(new SafeFileHandle((IntPtr)ends[1], true), FileAccess.Write);
        var message = new MemoryStream();
        while (true)
        {
            int next = input.ReadByte();
            if (next < 0)
            {
                return EarlyEndStatus;
            }
            if (next != 0)
            {
                message.WriteByte((byte)next);
                continue;
            }
            string text = Encoding.UTF8.GetString(message.ToArray());
            message.SetLength(0);
            byte[] answer = Encoding.UTF8.GetBytes("got=" + text + "\n" + report + "\0");
            output.Write(answer, 0, answer.Length);
            output.Flush();
            if (text == "exit")
            {
                return ExitStatus;
            }
        }
    }
}
