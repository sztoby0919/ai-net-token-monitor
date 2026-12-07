Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = scriptDir & "\.venv\Scripts\pythonw.exe"
launcher = scriptDir & "\launch.pyw"
WshShell.CurrentDirectory = scriptDir
WshShell.Run """" & pythonw & """ """ & launcher & """ --open-browser", 0, False
