Unicode true
Target amd64-unicode
RequestExecutionLevel user
SetCompressor /SOLID zlib
CRCCheck force
SetDateSave off
AllowSkipFiles off
; The Linux build runs in a private staging directory. Capture the exact PE
; that WriteUninstaller will write for independent checks and the install test.
!uninstfinalize 'cp -- "%1" uninstaller.audit.exe' = 0

!include MUI2.nsh
!include FileFunc.nsh

!define PRODUCT "文档智能提取"
!define APP "${PRODUCT}.exe"
!define UNINSTALLER "卸载.exe"
!define ARP "Software\Microsoft\Windows\CurrentVersion\Uninstall\${PRODUCT}"
Name "${PRODUCT}"
Caption "${PRODUCT}"
UninstallCaption "${PRODUCT}"
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\${PRODUCT}"
InstallDirRegKey HKCU "${ARP}" "InstallLocation"

!define MUI_DIRECTORYPAGE_TEXT_TOP "请选择当前用户可以写入的程序目录。令牌、模型配置和业务库将保存在此目录。升级前请先关闭文档智能提取的启动窗口。"
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE CheckDestination
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP}"
!define MUI_FINISHPAGE_RUN_TEXT "启动文档智能提取"
!insertmacro MUI_PAGE_FINISH
!define MUI_UNCONFIRMPAGE_TEXT_TOP "请先关闭文档智能提取的启动窗口。卸载将删除程序和快捷方式，已有的令牌、模型配置、业务库和其他用户文件将保留在安装目录。"
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

; A second installer or uninstaller must not change the same shortcuts or files.
!macro InitMaintenance
  SetShellVarContext current
  SetRegView 64
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Local\A23.DocumentExtractor.Setup") p.r0 ?e'
  Pop $1
  StrCmp $0 0 busy
  StrCmp $1 183 busy ready
  busy:
    MessageBox MB_OK|MB_ICONSTOP "另一个安装或卸载程序正在运行，请关闭后重试。" /SD IDOK
    Abort
  ready:
!macroend
Function .onInit
  !insertmacro InitMaintenance
FunctionEnd
Function un.onInit
  !insertmacro InitMaintenance
FunctionEnd

; PathIsPrefixW compares whole path components, ignoring case. Check the full
; requested path and the final on-disk path of its nearest existing ancestor.
!macro BlockTree ROOT
  System::Call 'shlwapi::PathIsPrefixW(w "${ROOT}", w r0) i.r1'
  StrCmp $1 0 +2
    Goto protected
!macroend
Function CheckDestination
  System::Call 'kernel32::GetFullPathNameW(w "$INSTDIR", i ${NSIS_MAX_STRLEN}, w .r0, p 0) i.r1'
  ${If} $1 == 0
  ${OrIf} $1 >= ${NSIS_MAX_STRLEN}
    Goto invalid
  ${EndIf}
  StrCpy $INSTDIR $0
  StrCpy $3 0
  check_tree:
    !insertmacro BlockTree "$PROGRAMFILES64"
    !insertmacro BlockTree "$PROGRAMFILES32"
    !insertmacro BlockTree "C:\Program Files"
    !insertmacro BlockTree "C:\Program Files (x86)"
    !insertmacro BlockTree "$WINDIR"
    StrCmp $3 1 probe
  find_existing:
    System::Call 'kernel32::GetFileAttributesW(w r0) i.r1'
    StrCmp $1 -1 0 resolve
    ${GetParent} "$0" $1
    StrCmp $1 "" invalid
    ; GetParent returns C: for C:\child. Open the root, not C:'s working directory.
    StrCpy $2 $1 1 -1
    StrCmp $2 ":" 0 +2
      StrCpy $1 "$1\"
    StrCmp $1 $0 invalid
    StrCpy $0 $1
    Goto find_existing
  resolve:
    ; FILE_FLAG_BACKUP_SEMANTICS opens a directory, following junctions/8.3 names.
    System::Call 'kernel32::CreateFileW(w r0, i 0, i 7, p 0, i 3, i 0x02000000, p 0) p.r2'
    StrCmp $2 -1 invalid
    System::Call 'kernel32::GetFinalPathNameByHandleW(p r2, w .r0, i ${NSIS_MAX_STRLEN}, i 0) i.r1'
    System::Call 'kernel32::CloseHandle(p r2)'
    ${If} $1 == 0
    ${OrIf} $1 >= ${NSIS_MAX_STRLEN}
      Goto invalid
    ${EndIf}
    StrCpy $1 $0 8
    ${If} $1 == "\\?\UNC\"
      StrCpy $0 $0 "" 8
      StrCpy $0 "\\$0"
    ${Else}
      StrCpy $0 $0 "" 4 ; remove the Win32 extended path prefix
    ${EndIf}
    StrCpy $3 1
    Goto check_tree
  probe:
    ClearErrors
    CreateDirectory "$INSTDIR"
    IfErrors invalid
    GetTempFileName $0 "$INSTDIR"
    IfErrors invalid
    StrCmp $0 "" invalid
    FileOpen $1 "$0" w
    IfErrors probe_failed
    FileWriteByte $1 65
    FileClose $1
    IfErrors probe_failed
    Delete "$0"
    IfErrors invalid
    Return
  probe_failed:
    Delete "$0"
  invalid:
    MessageBox MB_OK|MB_ICONSTOP "无法写入所选目录，请选择当前用户具有写入权限的文件夹。$\r$\n$INSTDIR" /SD IDOK
    Abort
  protected:
    MessageBox MB_OK|MB_ICONSTOP "请选择当前用户可写的目录。程序不能安装在 Program Files、Program Files (x86) 或 Windows 系统目录中。" /SD IDOK
    Abort
FunctionEnd

; Opening an existing executable for writing without truncating detects a live
; launcher/service before modifying the first product file.
!macro CheckClosed FILE
  ${If} ${FileExists} "$INSTDIR\${FILE}"
    System::Call 'kernel32::CreateFileW(w "$INSTDIR\${FILE}", i 0x40000000, i 0, p 0, i 3, i 0, p 0) p.r0'
    StrCmp $0 -1 in_use
    System::Call 'kernel32::CloseHandle(p r0)'
  ${EndIf}
!macroend

Section "${PRODUCT}"
  Call CheckDestination ; also applies to silent installs and command-line /D=
  !insertmacro CheckClosed "${APP}"
  !insertmacro CheckClosed "runtime\python.exe"
  SetOverwrite on
  ClearErrors
  !include "${LAYOUT}/install.nsh"
  SetOutPath "$INSTDIR" ; CreateShortcut uses $OUTDIR for the working directory
  WriteUninstaller "$INSTDIR\${UNINSTALLER}"
  IfErrors failed
  WriteRegStr HKCU "${ARP}" "UninstallString" '$\"$INSTDIR\${UNINSTALLER}$\"'
  WriteRegStr HKCU "${ARP}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${ARP}" "DisplayName" "${PRODUCT}"
  WriteRegStr HKCU "${ARP}" "DisplayIcon" '$\"$INSTDIR\${APP}$\",0'
  WriteRegDWORD HKCU "${ARP}" "NoModify" 1
  WriteRegDWORD HKCU "${ARP}" "NoRepair" 1
  IfErrors failed
  CreateShortcut "$DESKTOP\${PRODUCT}.lnk" "$INSTDIR\${APP}"
  CreateShortcut "$SMPROGRAMS\${PRODUCT}.lnk" "$INSTDIR\${APP}"
  IfErrors failed
  Goto done
  in_use:
    MessageBox MB_OK|MB_ICONSTOP "无法更新程序文件。请关闭文档智能提取的启动窗口，确认目录可写后重试。" /SD IDOK
    Abort
  failed:
    MessageBox MB_OK|MB_ICONSTOP "安装未完成。请确认安装目录可写并关闭正在使用程序文件的窗口，然后重新运行安装程序。" /SD IDOK
    Abort
  done:
SectionEnd

Section "Uninstall"
  !insertmacro CheckClosed "${APP}"
  !insertmacro CheckClosed "runtime\python.exe"
  SetOutPath "$TEMP"
  ClearErrors
  !include "${LAYOUT}/uninstall.nsh"
  ; Nonempty directories are expected when the user has added files.
  ClearErrors
  ReadRegStr $0 HKCU "${ARP}" "InstallLocation"
  StrCmp $0 "$INSTDIR" 0 remove_self
  Delete "$DESKTOP\${PRODUCT}.lnk"
  Delete "$SMPROGRAMS\${PRODUCT}.lnk"
  IfErrors failed
  DeleteRegKey HKCU "${ARP}"
  IfErrors failed
  remove_self:
    ClearErrors
    Delete "$INSTDIR\${UNINSTALLER}"
    IfErrors failed
    RMDir "$INSTDIR"
    IfErrors 0 done
    MessageBox MB_OK|MB_ICONINFORMATION "程序已卸载。已有用户数据和其他保留文件位于：$\r$\n$INSTDIR" /SD IDOK
    Goto done
  in_use:
    MessageBox MB_OK|MB_ICONSTOP "请先关闭文档智能提取的启动窗口，再重新卸载。" /SD IDOK
    Abort
  failed:
    MessageBox MB_OK|MB_ICONSTOP "卸载未完成。请关闭占用程序文件的窗口并检查权限后重试。用户数据仍保存在：$\r$\n$INSTDIR" /SD IDOK
    Abort
  done:
SectionEnd
