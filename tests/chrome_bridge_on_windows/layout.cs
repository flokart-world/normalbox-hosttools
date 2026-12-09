// Prints the marshaled size of each struct of chrome-bridge.cs, and the
// offsets that Windows reads, so that the tests compare them with the
// structs of the Windows SDK.
using System;
using System.Reflection;
using System.Runtime.InteropServices;

static class Layout
{
    static Type Nested(Type bridge, string name)
    {
        return bridge.GetNestedType(name, BindingFlags.NonPublic);
    }

    static int Main(string[] args)
    {
        Type bridge = Assembly.LoadFrom(args[0]).GetType("Normalbox.ChromeBridge");
        Type startupInfo = Nested(bridge, "StartupInfo");
        Type startupInfoEx = Nested(bridge, "StartupInfoEx");
        Console.WriteLine("StartupInfo=" + Marshal.SizeOf(startupInfo));
        Console.WriteLine("StartupInfo.dwFlags=" + Marshal.OffsetOf(startupInfo, "dwFlags"));
        Console.WriteLine("StartupInfo.wShowWindow=" + Marshal.OffsetOf(startupInfo, "wShowWindow"));
        Console.WriteLine("StartupInfo.cbReserved2=" + Marshal.OffsetOf(startupInfo, "cbReserved2"));
        Console.WriteLine("StartupInfo.lpReserved2=" + Marshal.OffsetOf(startupInfo, "lpReserved2"));
        Console.WriteLine("StartupInfo.hStdInput=" + Marshal.OffsetOf(startupInfo, "hStdInput"));
        Console.WriteLine("StartupInfoEx=" + Marshal.SizeOf(startupInfoEx));
        Console.WriteLine(
            "StartupInfoEx.lpAttributeList=" + Marshal.OffsetOf(startupInfoEx, "lpAttributeList"));
        Console.WriteLine("ProcessInformation=" + Marshal.SizeOf(Nested(bridge, "ProcessInformation")));
        Type basicLimit = Nested(bridge, "JobObjectBasicLimitInformation");
        Type extendedLimit = Nested(bridge, "JobObjectExtendedLimitInformation");
        Console.WriteLine("JobObjectBasicLimitInformation=" + Marshal.SizeOf(basicLimit));
        Console.WriteLine(
            "JobObjectBasicLimitInformation.LimitFlags="
            + Marshal.OffsetOf(basicLimit, "LimitFlags"));
        Console.WriteLine("JobObjectExtendedLimitInformation=" + Marshal.SizeOf(extendedLimit));
        Console.WriteLine(
            "JobObjectExtendedLimitInformation.ProcessMemoryLimit="
            + Marshal.OffsetOf(extendedLimit, "ProcessMemoryLimit"));
        return 0;
    }
}
