' Pure-ASCII VBScript launcher (immune to CP936/UTF-8 codepage differences on Windows)
Option Explicit

Dim shell, fso, folder, scriptPath, candidates, runner, cmd, exitCode, launched, title
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
title = ChrW(23398) & ChrW(20064) & ChrW(36890) & ChrW(21518) & ChrW(21488) & ChrW(21047) & ChrW(35838) & ChrW(21161) & ChrW(25163)
scriptPath = folder & "\" & ChrW(19968) & ChrW(38190) & ChrW(21551) & ChrW(21160) & ".py"

If Not fso.FileExists(scriptPath) Then
    MsgBox "Cannot find " & scriptPath, 16, title
    WScript.Quit 1
End If

shell.CurrentDirectory = folder
candidates = Array("pythonw.exe", "pyw.exe", "python.exe", "py.exe")
launched = False
exitCode = 1

On Error Resume Next
For Each runner In candidates
    Err.Clear
    cmd = runner & " " & Chr(34) & scriptPath & Chr(34)
    exitCode = shell.Run(cmd, 0, True)
    If Err.Number = 0 Then
        launched = True
        Exit For
    End If
Next
On Error GoTo 0

If Not launched Then
    MsgBox ChrW(26410) & ChrW(26816) & ChrW(27979) & ChrW(21040) & " Python 3.10+ (Add Python to PATH).", 16, title
    WScript.Quit 1
End If

If exitCode <> 0 Then
    MsgBox ChrW(21551) & ChrW(21160) & ChrW(22833) & ChrW(36133) & " (logs\service.log)", 16, title
End If
WScript.Quit exitCode
