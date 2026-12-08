// Starts Chrome with a DevTools pipe of 2 anonymous pipes, writes the
// standard input of this process to Chrome, and writes what Chrome sends to
// the standard output of this process. When the standard input ends, asks
// Chrome to close with CloseCommand, and ends Chrome when it does not exit
// within CloseTimeoutInMs. The reply of Chrome to CloseCommand can reach the
// standard output. Chrome also ends when this process ends. Add-Type of
// PowerShell 5.1 compiles this file.

using System;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Win32.SafeHandles;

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

public static class ChromeBridge
{
    // The values of the Windows SDK, under their names in the SDK.
    const uint CREATE_SUSPENDED = 0x00000004;
    const uint EXTENDED_STARTUPINFO_PRESENT = 0x00080000;
    const int STARTF_USESTDHANDLES = 0x00000100;
    static readonly IntPtr PROC_THREAD_ATTRIBUTE_HANDLE_LIST = (IntPtr)0x00020002;
    const uint INFINITE = 0xFFFFFFFF;
    const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000;
    // The return value of ResumeThread for a failure, (DWORD)-1 in the
    // documentation of ResumeThread.
    const uint ResumeThreadFailure = 0xFFFFFFFF;

    const int DownstreamDrainTimeoutInMs = 5000;
    const int CloseTimeoutInMs = 10000;
    const uint TerminationStatus = 2;
    // Chrome ends each message on the pipe with a NUL byte
    // (--remote-debugging-pipe in the Chromium source).
    const byte MessageEnd = 0;
    const string CloseCommand = "{\"id\":1,\"method\":\"Browser.close\"}";
    const int CopyBufferSize = 65536;

    // The value of JOBOBJECTINFOCLASS of the Windows SDK, under its name in
    // the SDK.
    enum JobObjectInfoClass
    {
        JobObjectExtendedLimitInformation = 9,
    }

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

    [StructLayout(LayoutKind.Sequential)]
    struct JobObjectBasicLimitInformation
    {
        public long PerProcessUserTimeLimit, PerJobUserTimeLimit;
        public uint LimitFlags;
        public UIntPtr MinimumWorkingSetSize, MaximumWorkingSetSize;
        public uint ActiveProcessLimit;
        public UIntPtr Affinity;
        public uint PriorityClass, SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct IoCounters
    {
        public ulong ReadOperationCount, WriteOperationCount, OtherOperationCount;
        public ulong ReadTransferCount, WriteTransferCount, OtherTransferCount;
    }

    [StructLayout(LayoutKind.Sequential)]
    struct JobObjectExtendedLimitInformation
    {
        public JobObjectBasicLimitInformation BasicLimitInformation;
        public IoCounters IoInfo;
        public UIntPtr ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemoryUsed, PeakJobMemoryUsed;
    }

    // Signals when a process ends. The handle of the process stays open after
    // the wait handle closes, because the caller owns it.
    sealed class ProcessExit : WaitHandle
    {
        public ProcessExit(IntPtr process)
        {
            SafeWaitHandle = new SafeWaitHandle(process, false);
        }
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

    // A handle of a job. The type differs from IntPtr, the type of the handle
    // of a process, so the compiler rejects a call that swaps the 2 handles.
    sealed class JobHandle : SafeHandleZeroOrMinusOneIsInvalid
    {
        // The marshaler creates the handle of CreateJobObjectW.
        JobHandle() : base(true)
        {
        }

        protected override bool ReleaseHandle()
        {
            return CloseHandle(handle);
        }
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern JobHandle CreateJobObjectW(IntPtr jobAttributes, string name);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool SetInformationJobObject(
        JobHandle job, JobObjectInfoClass infoClass, ref JobObjectExtendedLimitInformation info,
        int length);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool AssignProcessToJobObject(JobHandle job, IntPtr process);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateJobObject(JobHandle job, uint exitCode);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern uint ResumeThread(IntPtr thread);

    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool TerminateProcess(IntPtr process, uint exitCode);

    // The exception names the function, because its message is the only
    // report of the failure.
    static InvalidOperationException CreateFailure(string function)
    {
        return new InvalidOperationException(string.Format(
            "{0} failed with the Windows error {1}", function, Marshal.GetLastWin32Error()));
    }

    // Returns a job that ends its processes when its last handle closes.
    // Throws InvalidOperationException when a function of Windows fails.
    static JobHandle CreateKillOnCloseJob()
    {
        JobHandle job = CreateJobObjectW(IntPtr.Zero, null);
        if (job.IsInvalid)
        {
            throw CreateFailure("CreateJobObjectW");
        }
        var info = new JobObjectExtendedLimitInformation();
        // The flag ends Chrome also when this process ends without a
        // cleanup, because after that nothing can send commands to Chrome,
        // and Chrome would keep running on its profile unattended.
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if (!SetInformationJobObject(
            job, JobObjectInfoClass.JobObjectExtendedLimitInformation, ref info,
            Marshal.SizeOf(typeof(JobObjectExtendedLimitInformation))))
        {
            InvalidOperationException failure = CreateFailure("SetInformationJobObject");
            job.Dispose();
            throw failure;
        }
        return job;
    }

    // Returns the handles of a Chrome that starts suspended and inherits only
    // `handles`. The caller must close both handles. Throws
    // InvalidOperationException when a function of Windows fails.
    static ProcessInformation StartSuspendedChrome(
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
            // Without the list, Chrome would inherit every inheritable handle
            // of this process, such as the standard output, which carries the
            // messages of Chrome.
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
            // Chrome starts suspended, because a process that Chrome starts
            // before Chrome joins a job would stay outside the job
            // (AssignProcessToJobObject in the documentation of Windows).
            if (!CreateProcessW(
                null, new StringBuilder(commandLine), IntPtr.Zero, IntPtr.Zero, true,
                CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT, IntPtr.Zero,
                Path.GetDirectoryName(chromeCommand.ExecutablePath), ref startupInfo,
                out process))
            {
                throw CreateFailure("CreateProcessW");
            }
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

    sealed class ChromeProcess : IDisposable
    {
        public readonly IntPtr ProcessHandle;
        public readonly JobHandle Job;

        public ChromeProcess(IntPtr processHandle, JobHandle job)
        {
            ProcessHandle = processHandle;
            Job = job;
        }

        public void Dispose()
        {
            CloseHandle(ProcessHandle);
            Job.Dispose();
        }
    }

    // Writes to Chrome in the order of the calls to Enqueue, on threads of the
    // pool, so that a write that waits for Chrome to read does not stop the
    // caller. Enqueue must be called from 1 thread, because each call
    // replaces lastWrite. The data of a write that waits stays in memory
    // until Chrome reads it or the write fails. The writer sets no limit,
    // because a limit would stop the read of the input, and the bridge would
    // then not see the end of the input while Chrome does not read.
    sealed class ChromeWriter
    {
        readonly Stream toChrome;
        Task lastWrite = Task.FromResult(0);

        public ChromeWriter(Stream toChrome)
        {
            this.toChrome = toChrome;
        }

        void WriteNow(byte[] data)
        {
            try
            {
                toChrome.Write(data, 0, data.Length);
            }
            catch (IOException)
            {
                // Chrome has closed the end that it reads, so nothing more
                // can reach Chrome. Without the catch, the exception would
                // become an unobserved exception of a task, which ends the
                // process when the configuration of .NET Framework 4.5 or
                // later enables ThrowUnobservedTaskExceptions
                // ("<ThrowUnobservedTaskExceptions> Element" in the
                // documentation of .NET Framework).
            }
        }

        public void Enqueue(byte[] data)
        {
            lastWrite = lastWrite.ContinueWith(previous => WriteNow(data));
        }
    }

    // Returns Chrome, which runs in a job of CreateKillOnCloseJob and inherits
    // only `handles`. Throws InvalidOperationException when a function of
    // Windows fails.
    static ChromeProcess StartChrome(
        ChromeCommand chromeCommand, string pipeSwitch, IntPtr[] handles)
    {
        JobHandle job = CreateKillOnCloseJob();
        ProcessInformation process;
        try
        {
            process = StartSuspendedChrome(chromeCommand, pipeSwitch, handles);
        }
        catch (InvalidOperationException)
        {
            job.Dispose();
            throw;
        }
        try
        {
            if (!AssignProcessToJobObject(job, process.hProcess))
            {
                throw CreateFailure("AssignProcessToJobObject");
            }
            if (ResumeThread(process.hThread) == ResumeThreadFailure)
            {
                throw CreateFailure("ResumeThread");
            }
        }
        catch (InvalidOperationException)
        {
            // A Chrome outside the job would not end with this process. The
            // termination is safe, because Chrome started suspended and has
            // run no code, so its threads are in known states ("Terminating
            // a Process" in the documentation of Windows).
            TerminateProcess(process.hProcess, TerminationStatus);
            CloseHandle(process.hProcess);
            job.Dispose();
            throw;
        }
        finally
        {
            CloseHandle(process.hThread);
        }
        return new ChromeProcess(process.hProcess, job);
    }

    // Writes `message` to the standard error as UTF-8, as chrome-bridge.ps1
    // writes its errors.
    static void ReportError(string message)
    {
        byte[] bytes = Encoding.UTF8.GetBytes(message + "\n");
        Stream errorOutput = Console.OpenStandardError();
        errorOutput.Write(bytes, 0, bytes.Length);
        errorOutput.Flush();
    }

    static void RelayInputThenClose(Stream input, ChromeWriter writer)
    {
        var buffer = new byte[CopyBufferSize];
        // The input can end inside a message, and the command that closes
        // Chrome must start a message of its own.
        bool insideMessage = false;
        while (true)
        {
            int count;
            try
            {
                count = input.Read(buffer, 0, buffer.Length);
            }
            catch (IOException readError)
            {
                // Nothing more can come from the input, so the bridge handles
                // the error as the end of the input. The report distinguishes
                // this case from the end of the input.
                ReportError("cannot read the standard input: " + readError.Message);
                count = 0;
            }
            if (count == 0)
            {
                break;
            }
            var chunk = new byte[count];
            Array.Copy(buffer, chunk, count);
            writer.Enqueue(chunk);
            insideMessage = chunk[count - 1] != MessageEnd;
        }
        var closeMessage = new MemoryStream();
        if (insideMessage)
        {
            closeMessage.WriteByte(MessageEnd);
        }
        byte[] command = Encoding.UTF8.GetBytes(CloseCommand);
        closeMessage.Write(command, 0, command.Length);
        closeMessage.WriteByte(MessageEnd);
        writer.Enqueue(closeMessage.ToArray());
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
            using (ChromeProcess chrome = StartChrome(
                chromeCommand, pipeSwitch,
                new[] {
                    toChrome.ClientSafePipeHandle.DangerousGetHandle(),
                    fromChrome.ClientSafePipeHandle.DangerousGetHandle(),
                }))
            {
                // Chrome closes its ends when it exits. The pipes end only when
                // this process has closed its copies of those ends too.
                toChrome.DisposeLocalCopyOfClientHandle();
                fromChrome.DisposeLocalCopyOfClientHandle();
                Stream input = Console.OpenStandardInput();
                Stream output = Console.OpenStandardOutput();
                var writer = new ChromeWriter(toChrome);
                // The read waits for the input, so it runs on a dedicated
                // thread.
                Task inputEnd = Task.Factory.StartNew(
                    () => RelayInputThenClose(input, writer), TaskCreationOptions.LongRunning);
                Task downstream = fromChrome.CopyToAsync(output);
                using (var chromeExit = new ProcessExit(chrome.ProcessHandle))
                {
                    WaitHandle inputEndHandle = ((IAsyncResult)inputEnd).AsyncWaitHandle;
                    WaitHandle[] chromeExitOrInputEnd = { chromeExit, inputEndHandle };
                    bool inputEndedFirst =
                        chromeExitOrInputEnd[WaitHandle.WaitAny(chromeExitOrInputEnd)]
                        == inputEndHandle;
                    if (inputEndedFirst && !chromeExit.WaitOne(CloseTimeoutInMs))
                    {
                        // Ends Chrome even if the data of its profile stays
                        // incomplete, because after the end of the standard
                        // input nothing can send commands to Chrome.
                        if (!TerminateJobObject(chrome.Job, TerminationStatus))
                        {
                            throw CreateFailure("TerminateJobObject");
                        }
                    }
                }
                WaitForSingleObject(chrome.ProcessHandle, INFINITE);
                uint exitCode;
                if (!GetExitCodeProcess(chrome.ProcessHandle, out exitCode))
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
        }
    }
}
}
