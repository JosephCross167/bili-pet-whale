' 启动 supervisor（无窗口）。放进 shell:startup 即可开机自启，不需要管理员权限。
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = root
shell.Run """" & root & "\.venv\Scripts\pythonw.exe"" -m bili.supervisor", 0, False
