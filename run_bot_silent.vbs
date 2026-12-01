Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
localAppData = WshShell.ExpandEnvironmentStrings("%LOCALAPPDATA%")
pyPath = localAppData & "\Python\bin\pythonw.exe"
If Not fso.FileExists(pyPath) Then
    pyPath = "pythonw"
End If
WshShell.Run """" & pyPath & """ """ & scriptDir & "\scanner.py"" --listen", 0, False
