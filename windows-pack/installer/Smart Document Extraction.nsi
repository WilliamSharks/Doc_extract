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

!define PRODUCT "Smart Document Extraction"
!define APP "${PRODUCT}.exe"
!define UNINSTALLER "Uninstall.exe"
!define ARP "Software\Microsoft\Windows\CurrentVersion\Uninstall\${PRODUCT}"
Name "${PRODUCT}"
Caption "${PRODUCT} Setup"
UninstallCaption "Uninstall ${PRODUCT}"
OutFile "${OUTPUT}"
InstallDir "$LOCALAPPDATA\Programs\${PRODUCT}"
InstallDirRegKey HKCU "${ARP}" "InstallLocation"

!define MUI_DIRECTORYPAGE_TEXT_TOP "Choose a folder you can write to. Your access token, model settings, and database will be stored here. Before upgrading, close the ${PRODUCT} console window."
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE CheckDestination
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APP}"
!define MUI_FINISHPAGE_RUN_TEXT "Start ${PRODUCT}"
!insertmacro MUI_PAGE_FINISH
!define MUI_UNCONFIRMPAGE_TEXT_TOP "Close the ${PRODUCT} console window first. Uninstalling removes the app and shortcuts. Your access token, model settings, database, and other files will stay in the installation folder."
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

; A second installer or uninstaller must not change the same shortcuts or files.
!macro InitMaintenance
  SetShellVarContext current
  SetRegView 64
  System::Call 'kernel32::CreateMutexW(p 0, i 0, w "Local\A23.DocumentExtractor.Setup") p.r0 ?e'
  Pop $1
  StrCmp $0 0 busy
  StrCmp $1 183 busy ready
  busy:
    MessageBox MB_OK|MB_ICONSTOP "Another installer or uninstaller is running. Wait for it to finish and try again." /SD IDOK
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
    MessageBox MB_OK|MB_ICONSTOP "Cannot write to the selected folder. Choose a folder you can write to.$\r$\n$INSTDIR" /SD IDOK
    Abort
  protected:
    MessageBox MB_OK|MB_ICONSTOP "Choose a writable folder outside Program Files, Program Files (x86), and the Windows system folder." /SD IDOK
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
    MessageBox MB_OK|MB_ICONSTOP "Could not update the program files. Close the ${PRODUCT} console window, check that you can write to the folder, and try again." /SD IDOK
    Abort
  failed:
    MessageBox MB_OK|MB_ICONSTOP "Installation was incomplete. Check that you can write to the installation folder, close any windows using the program files, and run Setup again." /SD IDOK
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
    MessageBox MB_OK|MB_ICONINFORMATION "${PRODUCT} has been uninstalled. Your data and other files remain in this folder.$\r$\n$INSTDIR" /SD IDOK
    Goto done
  in_use:
    MessageBox MB_OK|MB_ICONSTOP "Close the ${PRODUCT} console window and run the uninstaller again." /SD IDOK
    Abort
  failed:
    MessageBox MB_OK|MB_ICONSTOP "Uninstall was incomplete. Close any windows using the program files, check your permissions, and try again. Your data remains in this folder.$\r$\n$INSTDIR" /SD IDOK
    Abort
  done:
SectionEnd
