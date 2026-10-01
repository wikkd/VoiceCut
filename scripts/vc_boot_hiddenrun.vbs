' vc-boot hidden launcher: Startup folder entry calls this so no console
' window flashes at logon. ASCII only.
args = WScript.Arguments
if args.Count < 1 then WScript.Quit 1
dir = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
CreateObject("WScript.Shell").Run """" & dir & "\" & args(0) & """", 0, False
