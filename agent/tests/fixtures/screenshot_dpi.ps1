param([string]$Source, [string]$OutputFile)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class DpiProbe {
  [DllImport("user32.dll")]
  public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
  [DllImport("user32.dll")]
  public static extern IntPtr GetThreadDpiAwarenessContext();
  [DllImport("user32.dll")]
  public static extern int GetAwarenessFromDpiAwarenessContext(IntPtr context);
}
"@
function Get-ProbeAwareness {
  [DpiProbe]::GetAwarenessFromDpiAwarenessContext([DpiProbe]::GetThreadDpiAwarenessContext())
}

# Stop at the boundary between measuring and capturing. No desktop pixels are read.
$observation = @{}
function New-Object([string]$TypeName, [object[]]$ArgumentList) {
  if ($TypeName -eq 'System.Drawing.Bitmap') {
    $observation.awareness = Get-ProbeAwareness
    $observation.bounds = @($bounds.X, $bounds.Y, $bounds.Width, $bounds.Height)
    throw 'probe stopped before capture'
  }
  Microsoft.PowerShell.Utility\New-Object @PSBoundParameters
}

$previous = [DpiProbe]::SetThreadDpiAwarenessContext([IntPtr](-3))
if ($previous -eq [IntPtr]::Zero) { throw 'cannot set per-monitor awareness' }
$window = [System.Windows.Forms.NativeWindow]::new()
try {
  $params = [System.Windows.Forms.CreateParams]::new()
  $params.ClassName = 'STATIC'
  $params.Style = [int]::MinValue # WS_POPUP without WS_VISIBLE
  $params.X = 12
  $params.Y = 12
  $params.Width = 64
  $params.Height = 64
  $window.CreateHandle($params)
  if ([DpiProbe]::SetThreadDpiAwarenessContext([IntPtr](-1)) -eq [IntPtr]::Zero) {
    throw 'cannot set initial DPI-unaware context'
  }
  try {
    & $Source -WindowHandle $window.Handle.ToInt32() -Path $OutputFile
  } catch {
    if ($_.Exception.Message -ne 'probe stopped before capture') { throw }
  }
  $observation.afterFailure = Get-ProbeAwareness
} finally {
  $window.DestroyHandle()
  [void][DpiProbe]::SetThreadDpiAwarenessContext($previous)
}
$observation | ConvertTo-Json -Compress
