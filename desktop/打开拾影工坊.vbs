Option Explicit
Dim shell, fs, launcher
Set shell = CreateObject("WScript.Shell")
Set fs = CreateObject("Scripting.FileSystemObject")
launcher = fs.BuildPath(fs.GetParentFolderName(WScript.ScriptFullName), "scripts\bootstrap.ps1")
shell.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File " & Chr(34) & launcher & Chr(34), 0, False
