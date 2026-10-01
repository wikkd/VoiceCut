# Screen off at boot before 08:00 (dorm auto power-on should not light up
# the room). Manual daytime boots unaffected. ASCII only (PS5.1 + GBK).
if ((Get-Date).Hour -lt 8) {
  Add-Type -Namespace W -Name U -MemberDefinition '[DllImport("user32.dll")] public static extern int SendMessage(int h, int m, int w, int l);' | Out-Null
  [W.U]::SendMessage(0xffff, 0x0112, 0xF170, 2) | Out-Null
  Write-Output ("screen off at " + (Get-Date -Format HH:mm:ss))
} else {
  Write-Output ("after 08:00, screen kept on")
}
