Unicode True
RequestExecutionLevel user
!include "MUI2.nsh"
!include "x64.nsh"
!include "WinVer.nsh"
!include "FileFunc.nsh"

!define APP "CS2-OBS-AutoClip"
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP}"
!define MUI_ICON "..\assets\autoclip.ico"
!define MUI_UNICON "..\assets\autoclip.ico"
Name "${APP} ${VERSION}"
OutFile "..\dist\${APP}-${VERSION}-windows-x64-Setup.exe"
InstallDir "$LOCALAPPDATA\Programs\${APP}"
VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "${APP}"
VIAddVersionKey "FileDescription" "${APP} Setup"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "LegalCopyright" "CS2-OBS-AutoClip contributors"
SetCompressor /SOLID lzma

!define MUI_WELCOMEPAGE_TEXT "此安装包仅为当前用户安装 AutoClip，已包含 Python。请先停止 AutoClip 服务并关闭窗口。升级保留配置和录像。$\r$\n$\r$\n请另行安装 OBS Studio 28+ 和 CS2。首次启动将检测本机环境，经你确认后安装 CS2 GSI。"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TITLE "AutoClip 安装完成"
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP}.exe"
!define MUI_FINISHPAGE_RUN_PARAMETERS "gui --setup"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

; Never force-terminate a daemon that may still be archiving replays.
!macro CheckNotRunning
  IfFileExists "$INSTDIR\${APP}.exe" 0 ready
  ClearErrors
  FileOpen $0 "$INSTDIR\${APP}.exe" a
  IfErrors locked
  FileClose $0
  Goto ready
locked:
  MessageBox MB_OK|MB_ICONSTOP "无法更新程序文件。请先在主窗口停止服务，关闭 AutoClip 后重试。" /SD IDOK
  SetErrorLevel 1
  Abort
ready:
!macroend

Function .onInit
  ${IfNot} ${RunningX64}
  ${OrIfNot} ${AtLeastWin10}
    MessageBox MB_OK|MB_ICONSTOP "需要 Windows 10 或更高版本（64 位）。" /SD IDOK
    SetErrorLevel 1
    Abort
  ${EndIf}
  !insertmacro CheckNotRunning
FunctionEnd

Section "AutoClip"
  SetOutPath "$INSTDIR"
  File /r "..\dist\${APP}\*.*"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  ; A private /D= installation can opt out of all user-wide integration.
  ${GetParameters} $0
  ${GetOptions} $0 "/NOINTEGRATION" $1
  IfErrors register
  Goto done
register:
  CreateShortcut "$SMPROGRAMS\${APP}.lnk" "$INSTDIR\${APP}.exe"
  CreateShortcut "$DESKTOP\${APP}.lnk" "$INSTDIR\${APP}.exe"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "${APP}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayIcon" "$INSTDIR\${APP}.exe"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1
done:
SectionEnd

Function un.onInit
  !insertmacro CheckNotRunning
FunctionEnd

Section "Uninstall"
  ; Only the registered installation owns shortcuts and the live GSI config.
  ReadRegStr $1 HKCU "${UNINSTALL_KEY}" "InstallLocation"
  StrCmp $1 "$INSTDIR" 0 files
  IfFileExists "$LOCALAPPDATA\${APP}\config.toml" 0 cleanup
  ClearErrors
  ExecWait '"$INSTDIR\${APP}.exe" uninstall-gsi --config "$LOCALAPPDATA\${APP}\config.toml"' $0
  IfErrors gsi_failed
  IntCmp $0 0 cleanup
gsi_failed:
  MessageBox MB_OK|MB_ICONSTOP "无法完成 CS2 GSI 清理。请检查本机配置和文件权限后重试。" /SD IDOK
  SetErrorLevel 1
  Abort
cleanup:
  Delete "$SMPROGRAMS\${APP}.lnk"
  Delete "$DESKTOP\${APP}.lnk"
  DeleteRegKey HKCU "${UNINSTALL_KEY}"
files:
  !include "..\build\runtime-uninstall.nsh"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
SectionEnd
