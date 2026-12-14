' Start supervisor silently. Create a shortcut (.lnk) to this file in shell:startup (do not copy the .vbs itself).
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = root
shell.Run """" & root & "\.venv\Scripts\pythonw.exe"" -m bili.supervisor", 0, False
