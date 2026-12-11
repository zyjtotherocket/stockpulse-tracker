Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = baseDir & "\.venv\Scripts\pythonw.exe"
scriptPath = baseDir & "\run.py"

If fso.FileExists(pythonw) Then
    shell.CurrentDirectory = baseDir
    shell.Run """" & pythonw & """ """ & scriptPath & """", 0, False
    WScript.Sleep 1500
    shell.Run "http://127.0.0.1:8765", 1, False
Else
    MsgBox "未找到 .venv\Scripts\pythonw.exe，请先完成环境安装。", vbExclamation, "StockPulse"
End If
