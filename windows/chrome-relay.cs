// Starts Chrome with a DevTools pipe of 2 anonymous pipes, writes the
// standard input of this process to Chrome, and writes what Chrome sends to
// the standard output of this process. Add-Type of PowerShell 5.1 compiles
// this file.

using System;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading.Tasks;

namespace Normalbox
{
// Names the 2 strings of the command of Chrome, which a call by position
// could swap.
public sealed class ChromeCommand
{
    public string ExecutablePath { get; set; }
    // A Windows command line without the program.
    public string Arguments { get; set; }
}

public static class ChromeRelay
{
    // The values of the Windows SDK, under their names in the SDK.
    const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
    const int STARTF_USESTDHANDLES = 0x00000100;
    static readonly IntPtr PROC_THREAD_ATTRIBUTE_HANDLE_LIST = (IntPtr)0x00020002;
    const uint INFINITE = 0xFFFFFFFF;

    const int DownstreamDrainTimeoutInMs = 5000;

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
    struct StartupInfoEx
    {
        public StartupInfo StartupInfo;
        public IntPtr lpAttributeList;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct ProcessInformation
    {
        public IntPtr hProcess, hThread;
        public int dwProcessId, dwThreadId;
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool InitializeProcThreadAttributeList(
        IntPtr list, int count, int flags, ref IntPtr size);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool UpdateProcThreadAttribute(
        IntPtr list, uint flags, IntPtr attribute, IntPtr value, IntPtr size,
        IntPtr previousValue, IntPtr returnSize);

    [DllImport("kernel32.dll")]
    static extern void DeleteProcThreadAttributeList(IntPtr list);

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool CreateProcessW(
        string applicationName, StringBuilder commandLine, IntPtr processAttributes,
        IntPtr threadAttributes, bool inheritHandles, uint creationFlags,
        IntPtr environment, string currentDirectory, ref StartupInfoEx startupInfo,
        out ProcessInformation processInformation);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetExitCodeProcess(IntPtr process, out uint exitCode);

    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr handle);

    // The exception names the function, because its message is the only
    // report of the failure.
    static InvalidOperationException CreateFailure(string function)
    {
        return new InvalidOperationException(string.Format(
            "{0} failed with the Windows error {1}", function, Marshal.GetLastWin32Error()));
    }

    // Starts Chrome so that it inherits only the 2 ends of the pipes.
    // Chrome would otherwise inherit every inheritable handle of this
    // process, such as the standard output, which carries the messages of
    // Chrome.
    static ProcessInformation StartChrome(
        ChromeCommand chromeCommand, string pipeSwitch, IntPtr[] handles)
    {
        string commandLine = string.Format(
            "\"{0}\" --remote-debugging-pipe {1} {2}",
            chromeCommand.ExecutablePath, pipeSwitch, chromeCommand.Arguments);
        IntPtr size = IntPtr.Zero;
        InitializeProcThreadAttributeList(IntPtr.Zero, 1, 0, ref size);
        IntPtr list = Marshal.AllocHGlobal(size);
        IntPtr handleArray = Marshal.AllocHGlobal(IntPtr.Size * handles.Length);
        bool listInitialized = false;
        try
        {
            if (!InitializeProcThreadAttributeList(list, 1, 0, ref size))
            {
                throw CreateFailure("InitializeProcThreadAttributeList");
            }
            listInitialized = true;
            Marshal.Copy(handles, 0, handleArray, handles.Length);
            if (!UpdateProcThreadAttribute(
                list, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handleArray,
                (IntPtr)(IntPtr.Size * handles.Length), IntPtr.Zero, IntPtr.Zero))
            {
                throw CreateFailure("UpdateProcThreadAttribute");
            }
            var startupInfo = new StartupInfoEx();
            startupInfo.StartupInfo.cb = Marshal.SizeOf(typeof(StartupInfoEx));
            // Without standard handles of its own, Chrome would get the
            // values of the standard handles of this process, which are not
            // in the list.
            startupInfo.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
            startupInfo.lpAttributeList = list;
            ProcessInformation process;
            if (!CreateProcessW(
                null, new StringBuilder(commandLine), IntPtr.Zero, IntPtr.Zero, true,
                EXTENDED_STARTUPINFO_PRESENT, IntPtr.Zero,
                Path.GetDirectoryName(chromeCommand.ExecutablePath), ref startupInfo,
                out process))
            {
                throw CreateFailure("CreateProcessW");
            }
            CloseHandle(process.hThread);
            return process;
        }
        finally
        {
            if (listInitialized)
            {
                DeleteProcThreadAttributeList(list);
            }
            Marshal.FreeHGlobal(handleArray);
            Marshal.FreeHGlobal(list);
        }
    }

    public static int Run(ChromeCommand chromeCommand)
    {
        using (var toChrome = new AnonymousPipeServerStream(
            PipeDirection.Out, HandleInheritability.Inheritable))
        using (var fromChrome = new AnonymousPipeServerStream(
            PipeDirection.In, HandleInheritability.Inheritable))
        {
            // Chrome takes the handle that it reads first
            // (--remote-debugging-io-pipes in the Chromium source). In a probe
            // with Chrome 158.0.8127.88, the switch worked only together with
            // --remote-debugging-pipe.
            string pipeSwitch = string.Format(
                "--remote-debugging-io-pipes={0},{1}",
                toChrome.GetClientHandleAsString(), fromChrome.GetClientHandleAsString());
            ProcessInformation chrome = StartChrome(
                chromeCommand, pipeSwitch,
                new[] {
                    toChrome.ClientSafePipeHandle.DangerousGetHandle(),
                    fromChrome.ClientSafePipeHandle.DangerousGetHandle(),
                });
            try
            {
                // Chrome closes its ends when it exits. The pipes end only when
                // this process has closed its copies of those ends too.
                toChrome.DisposeLocalCopyOfClientHandle();
                fromChrome.DisposeLocalCopyOfClientHandle();
                Stream input = Console.OpenStandardInput();
                Stream output = Console.OpenStandardOutput();
                // The copy to Chrome ends when the standard input or Chrome
                // closes its end. Either way nothing more can reach Chrome, so
                // its failure is not observed.
                input.CopyToAsync(toChrome);
                Task downstream = fromChrome.CopyToAsync(output);
                WaitForSingleObject(chrome.hProcess, INFINITE);
                uint exitCode;
                if (!GetExitCodeProcess(chrome.hProcess, out exitCode))
                {
                    throw CreateFailure("GetExitCodeProcess");
                }
                // The last messages of Chrome are relayed before the exit.
                // A failed or late copy is ignored, because the messages of a
                // Chrome that has exited only describe targets that are gone.
                try
                {
                    downstream.Wait(DownstreamDrainTimeoutInMs);
                }
                catch (AggregateException)
                {
                }
                output.Flush();
                return unchecked((int)exitCode);
            }
            finally
            {
                CloseHandle(chrome.hProcess);
            }
        }
    }
}
}
