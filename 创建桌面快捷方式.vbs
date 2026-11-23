' Pure-ASCII VBScript desktop shortcut creator (immune to CP936/UTF-8 codepage differences)
Option Explicit

Dim shell, fso, folder, targetVbs, desktopPath, shortcutPath, lnk, title, shortcutName
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

title = ChrW(23398) & ChrW(20064) & ChrW(36890) & ChrW(21518) & ChrW(21488) & ChrW(21047) & ChrW(35838) & ChrW(21161) & ChrW(25163)
folder = fso.GetParentFolderName(WScript.ScriptFullName)
targetVbs = folder & "\" & ChrW(19968) & ChrW(38190) & ChrW(21551) & ChrW(21160) & ".vbs"

If Not fso.FileExists(targetVbs) Then
    MsgBox "Cannot find " & targetVbs, 16, title
    WScript.Quit 1
End If

shortcutName = ChrW(23398) & ChrW(20064) & ChrW(36890) & ChrW(19968) & ChrW(38190) & ChrW(21551) & ChrW(21160) & ".lnk"
desktopPath = shell.SpecialFolders("Desktop")
shortcutPath = desktopPath & "\" & shortcutName

Set lnk = shell.CreateShortcut(shortcutPath)
lnk.TargetPath = "C:\Windows\System32\wscript.exe"
lnk.Arguments = Chr(34) & targetVbs & Chr(34)
lnk.WorkingDirectory = folder
lnk.Description = title
lnk.IconLocation = "C:\Windows\System32\shell32.dll,13"
lnk.Save

MsgBox "OK: " & shortcutPath, 64, title
