Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = here

args = "--silent"
For Each a In WScript.Arguments
    args = args & " """ & Replace(a, """", """""") & """"
Next

sh.Run """" & here & "\start.cmd"" " & args, 0, False
